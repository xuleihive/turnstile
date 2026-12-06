from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from psycopg import errors

from ..config import Settings
from ..domain.directory import DirectoryError, DirectoryPrincipal, normalized_email
from ..domain.user_invitations import (
    InvitationSendResult,
    InvitationSendWrite,
    RegistrationCodeWrite,
    RegistrationWrite,
)
from ..persistence.directory_store import DirectoryConnection
from .account_mail import AccountMailer
from .directory_service import DirectoryService
from .passwords import hash_password

logger = logging.getLogger(__name__)


class UserInvitationService:
    def __init__(
        self, directory: DirectoryService, settings: Settings, mailer: AccountMailer,
    ) -> None:
        if not settings.auth_invitations_enabled or settings.auth_email_code_secret is None:
            raise DirectoryError("invitations_unavailable", "注册邀请尚未启用。", 503)
        self.directory = directory
        self.store = directory.store
        self.mailer = mailer
        self.secret = settings.auth_email_code_secret.get_secret_value().encode()

    def _lock_directory(self, connection: DirectoryConnection) -> None:
        state = connection.execute(
            "SELECT * FROM directory_control_state FOR UPDATE",
        ).fetchone()
        if (
            not state or state["source"] != "database"
            or state["phase"] not in {"active", "fresh_empty_ready"}
        ):
            raise DirectoryError("directory_not_ready", "Directory authority is not ready", 503)

    def _eligible_person(
        self, connection: DirectoryConnection, person_id: UUID,
    ) -> tuple[dict[str, Any], str]:
        person = self.directory._person(connection, person_id)
        self.directory._active(person)
        if person["manual_disabled"] or person["source_disabled"]:
            raise DirectoryError("person_disabled", "该人员已被停用，无法注册。")
        if person["externally_managed"]:
            raise DirectoryError(
                "microsoft_sign_in_required",
                "该人员由 Microsoft Entra ID 管理，请使用 Microsoft 登录。",
            )
        if person["app_user_id"] is not None:
            raise DirectoryError("account_exists", "该人员已有登录账号，无需再次注册。")
        if not person["organization_id"] or not person["department_id"]:
            raise DirectoryError("department_required", "请先为该人员配置有效的归属部门。")
        self.directory._active(self.directory._entity(
            connection, "organization", person["organization_id"],
        ))
        self.directory._active(self.directory._entity(
            connection, "unit", person["department_id"],
        ))
        try:
            email = normalized_email(person["contact_email"] or person["governance_user_id"])
        except ValueError as error:
            raise DirectoryError("invalid_email", "请先配置有效的员工邮箱。", 422) from error
        if len(email) > 255:
            raise DirectoryError("invalid_email", "员工邮箱不能超过 255 个字符。", 422)
        if connection.execute(
            "SELECT 1 FROM app_user WHERE lower(email)=%s", (email,),
        ).fetchone():
            raise DirectoryError("account_exists", "该邮箱已有登录账号，请由管理员关联现有账号。")
        return person, email

    def send(
        self, principal: DirectoryPrincipal, write: InvitationSendWrite,
    ) -> list[InvitationSendResult]:
        principal.require_owner()
        self.store.require_ready()
        results = []
        for person_id in write.person_ids:
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            email = None
            try:
                invitation, email = self._prepare_invitation(principal, person_id, digest)
                try:
                    self.mailer.send_invitation(email, token, write.locale)
                except DirectoryError:
                    self._record_send(invitation, digest, "failed")
                    raise
                self._record_send(invitation, digest, "sent")
                results.append(InvitationSendResult(
                    person_id=person_id, email=email, status="sent",
                ))
            except DirectoryError as error:
                logger.info("Employee invitation was not completed: %s", error.code)
                results.append(InvitationSendResult(
                    person_id=person_id, email=email, status="failed", detail=str(error),
                ))
        return results

    def _prepare_invitation(
        self, principal: DirectoryPrincipal, person_id: UUID, digest: str,
    ) -> tuple[UUID, str]:
        try:
            with self.store.connection() as connection, connection.transaction():
                self._lock_directory(connection)
                person, email = self._eligible_person(connection, person_id)
                existing = connection.execute(
                    """SELECT invited_at,mail_status FROM directory_user_invitation
                       WHERE person_id=%s FOR UPDATE""",
                    (person_id,),
                ).fetchone()
                now = datetime.now(UTC)
                if (
                    existing and existing["mail_status"] != "failed"
                    and now - existing["invited_at"] < timedelta(seconds=60)
                ):
                    raise DirectoryError(
                        "invitation_rate_limited", "请间隔 60 秒后再发送邀请。", 429,
                    )
                previous = connection.execute(
                    """SELECT id,person_id FROM directory_user_invitation
                       WHERE email=%s AND person_id<>%s AND consumed_at IS NULL FOR UPDATE""",
                    (email, person_id),
                ).fetchone()
                if previous:
                    try:
                        _, previous_email = self._eligible_person(connection, previous["person_id"])
                    except DirectoryError as error:
                        if error.code not in {
                            "scope_inactive", "person_disabled", "microsoft_sign_in_required",
                            "account_exists", "department_required", "invalid_email",
                        }:
                            raise
                    else:
                        if previous_email == email:
                            raise DirectoryError(
                                "invitation_conflict",
                                "该邮箱已关联其他人员的邀请，请由管理员核对。",
                            )
                    connection.execute(
                        "DELETE FROM directory_user_invitation WHERE id=%s AND consumed_at IS NULL",
                        (previous["id"],),
                    )
                invitation = connection.execute(
                    """INSERT INTO directory_user_invitation(
                         person_id,email,token_sha256,invited_by,invited_by_label,
                         invited_at,expires_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT(person_id) DO UPDATE SET email=EXCLUDED.email,
                         token_sha256=EXCLUDED.token_sha256,invited_by=EXCLUDED.invited_by,
                         invited_by_label=EXCLUDED.invited_by_label,
                         invited_at=EXCLUDED.invited_at,expires_at=EXCLUDED.expires_at,
                         mail_status='pending',sent_at=NULL,code_nonce=NULL,code_digest=NULL,
                         code_issued_at=NULL,code_expires_at=NULL,code_attempts=0,consumed_at=NULL
                       RETURNING id""",
                    (
                        person_id, email, digest, principal.account_id, principal.email,
                        now, now + timedelta(days=7),
                    ),
                ).fetchone()
                assert invitation is not None
                self.directory._audit(
                    connection, principal, "person", str(person_id), "registration_invited",
                    after={"email": email}, organization_id=person["organization_id"],
                    department_id=person["department_id"],
                )
                return invitation["id"], email
        except errors.UniqueViolation as error:
            raise DirectoryError(
                "invitation_conflict", "该邮箱已关联其他人员的邀请，请由管理员核对。",
            ) from error

    def _record_send(self, invitation_id: UUID, digest: str, status: str) -> None:
        with self.store.connection() as connection:
            connection.execute(
                """UPDATE directory_user_invitation SET mail_status=%s,
                     sent_at=CASE WHEN %s='sent' THEN now() ELSE NULL END
                   WHERE id=%s AND token_sha256=%s""",
                (status, status, invitation_id, digest),
            )

    def _proof(
        self, connection: DirectoryConnection, token: str, email: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        invitation = connection.execute(
            """SELECT * FROM directory_user_invitation
               WHERE token_sha256=%s AND expires_at>now() AND consumed_at IS NULL FOR UPDATE""",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
        if not invitation or invitation["email"] != email:
            raise DirectoryError(
                "invalid_invitation", "邀请已失效，请从最新邀请邮件重新打开或联系管理员。", 400,
            )
        person, current_email = self._eligible_person(connection, invitation["person_id"])
        if current_email != email:
            raise DirectoryError(
                "invalid_invitation", "员工邮箱已变更，请联系管理员重新发送邀请。", 400,
            )
        return dict(invitation), person

    def _code_digest(self, invitation: dict[str, Any], nonce: UUID, code: str) -> str:
        value = f"{invitation['id']}:{nonce}:{invitation['email']}:{code}"
        return hmac.new(self.secret, value.encode(), hashlib.sha256).hexdigest()

    def request_code(self, write: RegistrationCodeWrite) -> None:
        self.store.require_ready()
        with self.store.connection() as connection, connection.transaction():
            self._lock_directory(connection)
            invitation, _ = self._proof(connection, write.token.get_secret_value(), write.email)
            now = datetime.now(UTC)
            if (
                invitation["code_issued_at"] is not None
                and now - invitation["code_issued_at"] < timedelta(seconds=60)
            ):
                raise DirectoryError(
                    "registration_rate_limited", "请间隔 60 秒后再获取验证码。", 429,
                )
            window = invitation["code_window_at"]
            count = invitation["code_request_count"]
            if window is None or now - window >= timedelta(hours=1):
                window, count = now, 0
            if count >= 5:
                raise DirectoryError(
                    "registration_rate_limited", "验证码请求过于频繁，请稍后再试。", 429,
                )
            nonce = uuid4()
            code = f"{secrets.randbelow(1_000_000):06d}"
            if invitation["code_nonce"] is not None and hmac.compare_digest(
                self._code_digest(invitation, invitation["code_nonce"], code),
                invitation["code_digest"],
            ):
                code = f"{(int(code) + 1) % 1_000_000:06d}"
            connection.execute(
                """UPDATE directory_user_invitation SET code_nonce=%s,code_digest=%s,
                     code_issued_at=%s,code_expires_at=%s,code_attempts=0,
                     code_window_at=%s,code_request_count=%s WHERE id=%s""",
                (
                    nonce, self._code_digest(invitation, nonce, code), now,
                    now + timedelta(minutes=10), window, count + 1, invitation["id"],
                ),
            )
        self.mailer.send_code(write.email, code, write.locale)

    def register(self, write: RegistrationWrite) -> None:
        self.store.require_ready()
        invalid_code = False
        with self.store.connection() as connection, connection.transaction():
            self._lock_directory(connection)
            invitation, person = self._proof(
                connection, write.token.get_secret_value(), write.email,
            )
            if (
                invitation["code_nonce"] is None
                or invitation["code_expires_at"] <= datetime.now(UTC)
                or invitation["code_attempts"] >= 5
            ):
                raise DirectoryError("invalid_code", "验证码无效或已过期，请重新获取。", 400)
            digest = self._code_digest(
                invitation, invitation["code_nonce"], write.code.get_secret_value(),
            )
            if not hmac.compare_digest(digest, invitation["code_digest"]):
                connection.execute(
                    """UPDATE directory_user_invitation SET code_attempts=code_attempts+1
                       WHERE id=%s""", (invitation["id"],),
                )
                invalid_code = True
            else:
                account = connection.execute(
                    """INSERT INTO app_user(email,display_name,password_hash,role)
                       VALUES (%s,%s,%s,'member') ON CONFLICT(email) DO NOTHING RETURNING id""",
                    (write.email, person["display_name"], hash_password(
                        write.password.get_secret_value(),
                    )),
                ).fetchone()
                if account is None:
                    raise DirectoryError("account_exists", "该邮箱已有登录账号，请直接登录。")
                connection.execute(
                    """INSERT INTO directory_account_link(person_id,app_user_id,verified_by)
                       VALUES (%s,%s,%s)""",
                    (
                        person["id"], account["id"],
                        f"email invitation: {invitation['invited_by_label']}",
                    ),
                )
                self.directory._update(
                    connection, "directory_person", person["id"], {"updated_by": write.email},
                )
                connection.execute(
                    """UPDATE directory_user_invitation SET consumed_at=now(),
                         code_digest=NULL,code_nonce=NULL,code_expires_at=NULL WHERE id=%s""",
                    (invitation["id"],),
                )
                self.directory._audit(
                    connection,
                    DirectoryPrincipal(account_id=account["id"], email=write.email),
                    "person", str(person["id"]), "account_registered",
                    after={"app_user_id": str(account["id"])},
                    organization_id=person["organization_id"],
                    department_id=person["department_id"], source="email_registration",
                )
                state = connection.execute(
                    """UPDATE directory_control_state SET active_version=active_version+1,
                         permission_revision=permission_revision+1,updated_at=now()
                       RETURNING active_version""",
                ).fetchone()
                assert state is not None
                connection.execute(
                    "INSERT INTO directory_outbox(entity_id,directory_version) VALUES (%s,%s)",
                    (str(person["id"]), state["active_version"]),
                )
        # A rejected attempt must commit its counter before the HTTP error is raised.
        if invalid_code:
            raise DirectoryError("invalid_code", "验证码无效或已过期，请重新获取。", 400)
