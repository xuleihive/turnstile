from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

import psycopg
from psycopg.types.json import Jsonb

from ..domain.client_gateway import ClientGatewayAccessKind
from .auth_store import AuthStore

_AUTHORIZATION_SELECT = (
    "SELECT b.*,g.user_id,g.installation_id,g.method,g.activated,g.revoked,"
    "g.expires_at,g.refresh_expires_at,g.selection,g.expected_generation,"
    "g.gateway_revision AS grant_revision,"
    "g.image_revision,g.image_expires_at,statement_timestamp() AS authorization_observed_at,"
    "i.generation AS installation_generation,i.active_grant,"
    "u.email,u.display_name,u.role,u.enabled,u.client_authorization_revision AS user_revision "
    "FROM client_gateway_binding b JOIN client_user_grant g ON g.id=b.grant_id "
    "JOIN app_user u ON u.id=g.user_id "
    "LEFT JOIN client_user_installation i ON i.user_id=g.user_id "
    "AND i.installation_id=g.installation_id "
)


class GatewayBindingError(ValueError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code


class GatewayPublicationUnavailable(RuntimeError):
    pass


class ClientGatewayStore(AuthStore):
    @contextmanager
    def gateway_publication_guard(self, target_api: str) -> Iterator[Callable[[], None]]:
        try:
            with self._connection() as connection, connection.transaction():
                row = connection.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS acquired",
                    ("client-jwt-publication:" + target_api.casefold(),),
                ).fetchone()
                if row is None or row["acquired"] is not True:
                    raise GatewayPublicationUnavailable("JWT-only API publisher is busy")

                def check_writer() -> None:
                    connection.execute("SELECT 1")

                yield check_writer
                check_writer()
        except psycopg.Error as error:
            raise GatewayPublicationUnavailable(
                "JWT-only API publication writer connection was lost",
            ) from error

    def gateway_authorization(self, grant_id: UUID) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                _AUTHORIZATION_SELECT + "WHERE b.grant_id=%s", (grant_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def gateway_authorizations(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                _AUTHORIZATION_SELECT + "ORDER BY b.gateway_profile_id,b.grant_id",
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_gateway_binding(
        self, worker_id: str, *, grant_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        with self._connection() as connection, connection.transaction():
            row = connection.execute(
                "SELECT b.*,g.user_id,g.gateway_revision AS claimed_grant_revision,"
                "u.client_authorization_revision AS claimed_user_revision "
                "FROM client_gateway_binding b JOIN client_user_grant g ON g.id=b.grant_id "
                "JOIN app_user u ON u.id=g.user_id "
                "LEFT JOIN client_user_installation i ON i.user_id=g.user_id "
                "AND i.installation_id=g.installation_id "
                "WHERE (b.status='pending' OR (b.status='provisioning' "
                "AND b.lease_expires_at<now())) "
                "AND (g.activated OR (b.credential_version=2 "
                "AND g.expected_generation=i.generation)) AND NOT g.revoked AND u.enabled "
                "AND g.expires_at>now() AND g.refresh_expires_at>now() "
                "AND g.selection->>'application_id'=b.application_id::text "
                "AND g.selection->>'subscription_id'=b.source_subscription_id::text "
                "AND g.selection->>'gateway_id'=b.gateway_profile_id::text "
                "AND (%s::uuid IS NULL OR b.grant_id=%s) "
                "ORDER BY b.updated_at,b.grant_id FOR UPDATE OF b SKIP LOCKED LIMIT 1",
                (grant_id, grant_id),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE client_gateway_binding SET status='provisioning',lease_owner=%s,"
                "lease_expires_at=now()+interval '2 minutes',updated_at=now() WHERE grant_id=%s",
                (worker_id, row["grant_id"]),
            )
        return {**dict(row), "status": "provisioning", "lease_owner": worker_id}

    def record_gateway_token_expiry(self, grant_id: UUID, expires_at: datetime) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE client_gateway_binding SET projection_refresh_until=GREATEST("
                "projection_refresh_until,%s),"
                "projection_refresh_revision=projection_refresh_revision+1 WHERE grant_id=%s "
                "AND status<>'revoked'",
                (expires_at, grant_id),
            )

    def complete_gateway_revocation(
        self, grant_id: UUID, grant_revision: int, user_revision: int,
        permission_revision: int, image_revision: int, refresh_revision: int,
    ) -> bool:
        with self._connection() as connection:
            changed: int = connection.execute(
                "UPDATE client_gateway_binding b SET projection_refresh_until=NULL,"
                "status='revoked',lease_owner=NULL,lease_expires_at=NULL,updated_at=now() "
                "FROM client_user_grant g,app_user u,directory_control_state d "
                "WHERE b.grant_id=%s AND g.id=b.grant_id AND u.id=g.user_id "
                "AND b.status='retiring' "
                "AND g.gateway_revision=%s AND u.client_authorization_revision=%s "
                "AND d.permission_revision=%s AND g.image_revision=%s "
                "AND b.projection_refresh_revision=%s",
                (grant_id, grant_revision, user_revision, permission_revision,
                 image_revision, refresh_revision),
            ).rowcount
        return changed == 1

    def begin_gateway_revocation(
        self, grant_id: UUID, grant_revision: int, user_revision: int,
        permission_revision: int, image_revision: int,
    ) -> bool:
        versions = (grant_id, grant_revision, user_revision, permission_revision, image_revision)
        with self._connection() as connection, connection.transaction():
            changed: int = connection.execute(
                "UPDATE client_gateway_binding b SET status='retiring',lease_owner=NULL,"
                "lease_expires_at=NULL,updated_at=now() "
                "FROM client_user_grant g,app_user u,directory_control_state d "
                "WHERE b.grant_id=%s AND b.status NOT IN ('retiring','revoked') "
                "AND g.id=b.grant_id AND u.id=g.user_id "
                "AND g.gateway_revision=%s AND u.client_authorization_revision=%s "
                "AND d.permission_revision=%s AND g.image_revision=%s",
                versions,
            ).rowcount
            if changed == 1:
                return True
            current = connection.execute(
                "SELECT b.grant_id FROM client_gateway_binding b "
                "JOIN client_user_grant g ON g.id=b.grant_id JOIN app_user u ON u.id=g.user_id "
                "CROSS JOIN directory_control_state d WHERE b.grant_id=%s AND b.status='retiring' "
                "AND g.gateway_revision=%s AND u.client_authorization_revision=%s "
                "AND d.permission_revision=%s AND g.image_revision=%s FOR UPDATE OF b",
                versions,
            ).fetchone()
        return current is not None

    def complete_gateway_binding(
        self, grant_id: UUID, worker_id: str, grant_revision: int, user_revision: int,
    ) -> bool:
        with self._connection() as connection:
            changed: int = connection.execute(
                "UPDATE client_gateway_binding b SET status=CASE WHEN g.activated THEN 'active' "
                "ELSE 'ready' END,lease_owner=NULL,"
                "lease_expires_at=NULL,last_error=NULL,updated_at=now() "
                "FROM client_user_grant g,app_user u "
                "WHERE b.grant_id=%s AND b.status='provisioning' AND b.lease_owner=%s "
                "AND b.lease_expires_at>now() AND g.id=b.grant_id AND u.id=g.user_id "
                "AND (g.activated OR (b.credential_version=2 "
                "AND EXISTS (SELECT 1 FROM client_user_installation i WHERE i.user_id=g.user_id "
                "AND i.installation_id=g.installation_id AND g.expected_generation=i.generation))) "
                "AND NOT g.revoked AND u.enabled AND g.expires_at>now() "
                "AND g.refresh_expires_at>now() AND g.gateway_revision=%s "
                "AND u.client_authorization_revision=%s "
                "AND g.selection->>'application_id'=b.application_id::text "
                "AND g.selection->>'subscription_id'=b.source_subscription_id::text "
                "AND g.selection->>'gateway_id'=b.gateway_profile_id::text",
                (grant_id, worker_id, grant_revision, user_revision),
            ).rowcount
        return changed == 1

    def fail_gateway_binding(self, grant_id: UUID, worker_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE client_gateway_binding SET status='failed',lease_owner=NULL,"
                "lease_expires_at=NULL,last_error='User gateway authorization is unavailable',"
                "updated_at=now() WHERE grant_id=%s AND status='provisioning' AND lease_owner=%s "
                "AND lease_expires_at>now()",
                (grant_id, worker_id),
            )

    def defer_gateway_binding(self, grant_id: UUID, worker_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE client_gateway_binding SET status='pending',lease_owner=NULL,"
                "lease_expires_at=NULL,last_error='Gateway authorization policy is pending',"
                "updated_at=now() WHERE grant_id=%s AND status='provisioning' AND lease_owner=%s "
                "AND lease_expires_at>now()",
                (grant_id, worker_id),
            )

    def gateway_binding(self, grant_id: UUID) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM client_gateway_binding WHERE grant_id=%s", (grant_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def ensure_gateway_binding(
        self, grant_id: UUID, primary_key_cipher: bytes | None, secondary_key_cipher: bytes | None,
        *, authorization_kind: ClientGatewayAccessKind = "application_owner",
        credential_version: int = 1,
        allow_unactivated: bool = False,
    ) -> dict[str, Any]:
        with self._connection() as connection, connection.transaction():
            grant = connection.execute(
                "SELECT g.* FROM client_user_grant g JOIN app_user u ON u.id=g.user_id "
                "LEFT JOIN client_user_installation i ON i.user_id=g.user_id "
                "AND i.installation_id=g.installation_id "
                "WHERE g.id=%s AND (g.activated OR (%s AND g.credential_version=2 "
                "AND g.expected_generation=i.generation)) AND NOT g.revoked AND u.enabled "
                "AND g.expires_at>now() AND g.refresh_expires_at>now() FOR UPDATE OF g",
                (grant_id, allow_unactivated),
            ).fetchone()
            if grant is None or not grant["selection"]:
                raise GatewayBindingError(401, "An active bound authorization is required")
            if grant["credential_version"] != credential_version:
                raise GatewayBindingError(409, "Reauthorize for the selected credential contract")
            selection = grant["selection"]
            expected = {
                "application_id": UUID(str(selection["application_id"])),
                "source_subscription_id": UUID(str(selection["subscription_id"])),
                "gateway_profile_id": UUID(str(selection["gateway_id"])),
                "authorization_kind": authorization_kind,
                "credential_version": credential_version,
            }
            current = connection.execute(
                "SELECT * FROM client_gateway_binding WHERE grant_id=%s FOR UPDATE", (grant_id,),
            ).fetchone()
            if current is not None:
                if any(current[key] != value for key, value in expected.items()):
                    raise GatewayBindingError(
                        409, "Gateway authorization was rebound; sign in again",
                    )
                return dict(current)
            current = connection.execute(
                "INSERT INTO client_gateway_binding(grant_id,application_id,source_subscription_id,"
                "subscription_id,gateway_profile_id,apim_subscription_id,primary_key_cipher,"
                "secondary_key_cipher,authorization_kind,credential_version) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (
                    grant_id, expected["application_id"], expected["source_subscription_id"],
                    uuid5(grant_id, "gateway-subscription"), expected["gateway_profile_id"],
                    "turnstile-user-" + grant_id.hex, primary_key_cipher, secondary_key_cipher,
                    authorization_kind,
                    credential_version,
                ),
            ).fetchone()
            assert current is not None
            return dict(current)

    def record_jwt_gateway(
        self, grant_id: UUID, worker_id: str, endpoint: str, program_digest: str,
        source_program_digest: str, signing_key_id: UUID,
        *, router_enabled: bool = False,
    ) -> None:
        with self._connection() as connection:
            changed = connection.execute(
                "UPDATE client_gateway_binding SET jwt_gateway_url=%s,jwt_program_digest=%s,"
                "jwt_source_program_digest=%s,jwt_signing_key_id=%s,jwt_router_enabled=%s "
                "WHERE grant_id=%s AND credential_version=2 AND status='provisioning' "
                "AND lease_owner=%s AND lease_expires_at>now()",
                (endpoint, program_digest, source_program_digest, signing_key_id, router_enabled,
                 grant_id, worker_id),
            ).rowcount
        if changed != 1:
            raise GatewayBindingError(409, "JWT-only publication lease was lost")

    def active_gateway_signing_key(self) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM client_gateway_signing_key WHERE active",
            ).fetchone()
        return dict(row) if row is not None else None

    def gateway_signing_key(
        self, key_id: UUID, private_key_cipher: bytes, public_key: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connection() as connection, connection.transaction():
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('client-gateway-signing-key',0))",
            )
            current = connection.execute(
                "SELECT * FROM client_gateway_signing_key WHERE active FOR UPDATE",
            ).fetchone()
            if current is None:
                current = connection.execute(
                    "INSERT INTO client_gateway_signing_key(id,private_key_cipher,public_key) "
                    "VALUES(%s,%s,%s) RETURNING *",
                    (key_id, private_key_cipher, Jsonb(public_key)),
                ).fetchone()
            assert current is not None
            return dict(current)