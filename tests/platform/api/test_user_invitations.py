from __future__ import annotations

import secrets
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend import migrate as migration_runner
from backend.api import app
from backend.http.invitations import invitation_service
from backend.http.session import get_auth_store
from backend.services.auth_service import hash_session_token
from tests.backend.governance.test_directory_service import (
    directory as directory,
)
from tests.backend.governance.test_directory_service import (
    hierarchy,
)
from tests.backend.persistence.test_directory_migration import (
    directory_database as directory_database,
)
from tests.backend.persistence.test_directory_migration import (
    local_postgres as local_postgres,
)
from tests.backend.persistence.test_user_settings_migration import (
    historical_data,
    ledger,
    seed_history,
)
from tests.backend.runtime.test_account_mail import mail_settings
from tests.platform.api.test_directory_api import entra_http as entra_http
from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.config import Settings, get_settings
from turnstile_core.domain.directory import (
    AccountLinkWrite,
    AdministratorsWrite,
    DirectoryError,
    DirectoryPrincipal,
    PersonCreate,
)
from turnstile_core.domain.user_invitations import (
    AccountLocale,
    InvitationSendWrite,
    RegistrationWrite,
)
from turnstile_core.persistence.auth_store import AuthStore
from turnstile_core.services import directory_catalog
from turnstile_core.services.account_mail import AccountMailer
from turnstile_core.services.directory_catalog import directory_store
from turnstile_core.services.directory_service import DirectoryService
from turnstile_core.services.passwords import hash_password, verify_password
from turnstile_core.services.user_invitations import UserInvitationService


class CapturedMail(AccountMailer):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.invitations: list[tuple[str, str]] = []
        self.codes: list[tuple[str, str]] = []
        self.fail = False

    def send_invitation(self, email: str, token: str, locale: AccountLocale) -> None:
        if self.fail:
            raise DirectoryError("invitation_email_failed", "Test mail delivery failed", 503)
        self.invitations.append((email, token))

    def send_code(self, email: str, code: str, locale: AccountLocale) -> None:
        if self.fail:
            raise DirectoryError("invitation_email_failed", "Test mail delivery failed", 503)
        self.codes.append((email, code))


@pytest.fixture
def invited_app(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    service, owner = directory
    _, department, _ = hierarchy(service, owner)
    person = service.create_person(owner, PersonCreate(
        governance_user_id="ledger-identity@example.com", display_name="Invited employee",
        contact_email="employee@example.com", department_id=department["id"],
    ))
    with service.store.connection() as connection:
        connection.execute(
            """INSERT INTO token_budget(
                 period_start,scope_type,scope_id,parent_scope_id,token_limit,updated_by)
               VALUES ('2026-12-01','user',%s,%s,500000,'invitation-test')""",
            (person["governance_user_id"], department["id"]),
        )
        connection.execute(
            "INSERT INTO user_model_policy(user_id,updated_by) VALUES (%s,'invitation-test')",
            (person["governance_user_id"],),
        )
    settings = mail_settings(database_url=directory_database, smtp_security="none")
    mail = CapturedMail(settings)
    invitations = UserInvitationService(service, settings, mail)
    auth = AuthStore(directory_database)
    now = datetime.now(UTC)
    assert owner.account_id is not None
    assert auth.create_session(
        owner.account_id, hash_session_token("invitation-owner"), "entra",
        now, now + timedelta(hours=1),
    )
    monkeypatch.setattr(directory_catalog, "get_settings", lambda: settings)
    previous = app.dependency_overrides.copy()
    app.dependency_overrides.update({
        get_settings: lambda: settings,
        get_auth_store: lambda: auth,
        invitation_service: lambda: invitations,
    })
    client = TestClient(app)
    client.cookies.set(settings.session_cookie_name, "invitation-owner")
    try:
        yield client, {
            "directory": service, "owner": owner, "person": person,
            "settings": settings, "mail": mail, "service": invitations, "auth": auth,
        }
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        auth.close()
        directory_store(directory_database).close()
        directory_store.cache_clear()


def invite(client: TestClient, data: dict[str, Any]) -> str:
    response = client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [data["person"]["id"]], "locale": "zh-CN",
    })
    assert response.status_code == 200
    assert response.json()[0]["status"] == "sent"
    return str(data["mail"].invitations[-1][1])


def registration_body(client: TestClient, data: dict[str, Any], token: str) -> dict[str, str]:
    client.cookies.clear()
    email = data["person"]["contact_email"]
    response = client.post("/api/v1/auth/registration/code", json={
        "token": token, "email": email, "locale": "zh-CN",
    })
    assert response.status_code == 200
    password = secrets.token_urlsafe(18)
    return {
        "token": token, "email": email, "code": data["mail"].codes[-1][1],
        "password": password, "confirm_password": password,
    }


def test_invited_registration_keeps_existing_identity_budgets_and_permissions(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    service = data["directory"]
    token = invite(client, data)
    pending = service.people(data["owner"]).items[0]
    assert pending["registration_status"] == "pending"
    assert pending["app_user_id"] is None
    assert pending["invitation_mail_status"] == "sent"
    with service.store.connection() as connection:
        budgets = connection.execute("SELECT * FROM token_budget").fetchall()
        policy = connection.execute("SELECT * FROM user_model_policy").fetchall()
        memberships = connection.execute("SELECT * FROM directory_membership").fetchall()
        stored = connection.execute("SELECT * FROM directory_user_invitation").fetchone()
    assert stored["token_sha256"] != token
    body = registration_body(client, data, token)
    response = client.post("/api/v1/auth/registration", json=body)
    assert response.status_code == 200
    assert response.json() == {"registered": True}
    with service.store.connection() as connection:
        assert connection.execute("SELECT * FROM token_budget").fetchall() == budgets
        assert connection.execute("SELECT * FROM user_model_policy").fetchall() == policy
        assert connection.execute("SELECT * FROM directory_membership").fetchall() == memberships
        assert connection.execute("SELECT count(*) AS n FROM directory_person").fetchone()["n"] == 1
        consumed = connection.execute("SELECT * FROM directory_user_invitation").fetchone()
    assert consumed["consumed_at"] is not None and consumed["code_digest"] is None
    linked = service.people(data["owner"]).items[0]
    assert linked["id"] == data["person"]["id"]
    assert linked["governance_user_id"] == "ledger-identity@example.com"
    assert linked["registration_status"] == "registered"
    account = data["auth"].find_user_by_email(body["email"])
    assert account["role"] == "member"
    assert verify_password(body["password"], account["password_hash"])
    assert data["auth"].session_owner(hash_session_token("invitation-owner"))["role"] == "owner"
    login = client.post("/api/v1/auth/login", json={
        "email": body["email"], "password": body["password"],
    })
    assert login.status_code == 200
    assert login.json()["governance_user_id"] == "ledger-identity@example.com"
    assert login.json()["menu_permission_groups"] == ["user"]
    assert client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [data["person"]["id"]],
    }).status_code == 403


def test_invalid_proof_and_validation_errors_reveal_no_registration_credentials(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    token = invite(client, data)
    client.cookies.clear()
    assert client.post("/api/v1/auth/registration/code", json={
        "token": secrets.token_urlsafe(32), "email": data["person"]["contact_email"],
    }).status_code == 400
    assert client.post("/api/v1/auth/registration/code", json={
        "token": token, "email": "outsider@example.com",
    }).status_code == 400
    body = registration_body(client, data, token)
    response = client.post("/api/v1/auth/registration", json={**body, "password": "short"})
    assert response.status_code == 422
    assert token not in response.text
    assert body["code"] not in response.text
    assert body["confirm_password"] not in response.text
    assert not data["mail"].codes[:-1]


def test_wrong_code_attempts_commit_and_lock_after_five_failures(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    token = invite(client, data)
    body = registration_body(client, data, token)
    wrong = f"{(int(body['code']) + 1) % 1_000_000:06d}"
    for _ in range(5):
        assert client.post("/api/v1/auth/registration", json={
            **body, "code": wrong,
        }).status_code == 400
    assert client.post("/api/v1/auth/registration", json=body).status_code == 400
    with data["directory"].store.connection() as connection:
        stored = connection.execute("SELECT * FROM directory_user_invitation").fetchone()
        assert stored["code_attempts"] == 5
        assert stored["consumed_at"] is None
    assert data["auth"].find_user_by_email(body["email"]) is None


def test_code_resend_enforces_cooldown_and_invalidates_previous_digits(
    invited_app: tuple[TestClient, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, data = invited_app
    token = invite(client, data)
    monkeypatch.setattr(secrets, "randbelow", lambda upper: 123456)
    body = registration_body(client, data, token)
    request = {"token": token, "email": body["email"]}
    assert client.post("/api/v1/auth/registration/code", json=request).status_code == 429
    with data["directory"].store.connection() as connection:
        connection.execute(
            "UPDATE directory_user_invitation SET code_issued_at=now()-interval '61 seconds'",
        )
    assert client.post("/api/v1/auth/registration/code", json=request).status_code == 200
    assert data["mail"].codes[-1][1] != body["code"]
    assert client.post("/api/v1/auth/registration", json=body).status_code == 400
    body["code"] = data["mail"].codes[-1][1]
    assert client.post("/api/v1/auth/registration", json=body).status_code == 200


def test_expired_code_and_repeated_registration_cannot_create_accounts(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    token = invite(client, data)
    body = registration_body(client, data, token)
    with data["directory"].store.connection() as connection:
        connection.execute(
            "UPDATE directory_user_invitation SET code_expires_at=now()-interval '1 second'",
        )
    assert client.post("/api/v1/auth/registration", json=body).status_code == 400
    assert data["auth"].find_user_by_email(body["email"]) is None
    with data["directory"].store.connection() as connection:
        connection.execute(
            "UPDATE directory_user_invitation SET code_expires_at=now()+interval '10 minutes'",
        )
    assert client.post("/api/v1/auth/registration", json=body).status_code == 200
    assert client.post("/api/v1/auth/registration", json=body).status_code == 400


def test_concurrent_redemption_creates_exactly_one_account_and_link(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    token = invite(client, data)
    body = registration_body(client, data, token)

    def redeem(_: int) -> bool:
        try:
            data["service"].register(RegistrationWrite.model_validate(body))
            return True
        except DirectoryError:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(redeem, range(2))) == [False, True]
    with data["directory"].store.connection() as connection:
        assert connection.execute(
            "SELECT count(*) AS n FROM app_user WHERE email=%s", (body["email"],),
        ).fetchone()["n"] == 1
        assert connection.execute(
            "SELECT count(*) AS n FROM directory_account_link",
        ).fetchone()["n"] == 1


def test_failed_mail_and_existing_accounts_are_not_reported_as_sent(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    data["mail"].fail = True
    failed = client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [data["person"]["id"]],
    })
    assert failed.json()[0]["status"] == "failed"
    with data["directory"].store.connection() as connection:
        invitation = connection.execute("SELECT * FROM directory_user_invitation").fetchone()
        assert invitation["mail_status"] == "failed" and invitation["sent_at"] is None
        connection.execute(
            "UPDATE directory_user_invitation SET invited_at=now()-interval '61 seconds'",
        )
        connection.execute(
            "INSERT INTO app_user(email,password_hash,role,enabled) VALUES (%s,%s,'owner',false)",
            (data["person"]["contact_email"], hash_password("existing-test-password")),
        )
    data["mail"].fail = False
    results = data["service"].send(data["owner"], InvitationSendWrite(
        person_ids=[UUID(data["person"]["id"])],
    ))
    assert results[0].status == "failed"
    account = data["auth"].find_user_by_email(data["person"]["contact_email"])
    assert account["role"] == "owner" and not account["enabled"]
    assert verify_password("existing-test-password", account["password_hash"])
    assert not data["mail"].invitations


def test_failed_invitation_can_be_manually_retried_without_bypassing_sent_cooldown(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    data["mail"].fail = True
    request = {"person_ids": [data["person"]["id"]]}
    failed = client.post("/api/v1/organization-management/invitations", json=request)
    assert failed.json()[0]["status"] == "failed"
    data["mail"].fail = False
    retried = client.post("/api/v1/organization-management/invitations", json=request)
    assert retried.json()[0]["status"] == "sent"
    assert len(data["mail"].invitations) == 1
    cooldown = client.post("/api/v1/organization-management/invitations", json=request)
    assert cooldown.json()[0]["status"] == "failed"
    assert "60" in cooldown.json()[0]["detail"]
    assert len(data["mail"].invitations) == 1


def test_anonymous_and_delegated_administrators_cannot_send_invitations(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    service, owner, auth = data["directory"], data["owner"], data["auth"]
    request = {"person_ids": [data["person"]["id"]]}
    client.cookies.clear()
    anonymous = client.post("/api/v1/organization-management/invitations", json=request)
    assert anonymous.status_code == 401
    assert client.get("/api/v1/organization-management/capabilities").status_code == 401
    email, password = "delegated-admin@example.com", secrets.token_urlsafe(24)
    account = auth.create_password_user(email, "Department administrator", hash_password(password))
    person = service.create_person(owner, PersonCreate(
        governance_user_id=email, display_name="Department administrator",
        department_id=data["person"]["department_id"],
    ))
    service.link_account(owner, UUID(person["id"]), AccountLinkWrite(
        expected_revision=person["revision"], app_user_id=account["id"],
    ))
    department = next(unit for unit in service.units(owner, data["person"]["organization_id"])
                      if unit["id"] == person["department_id"])
    department = service.set_administrators(owner, department["id"], AdministratorsWrite(
        expected_revision=department["revision"], account_ids=[account["id"]],
    ))
    service.set_menu_administrators(
        owner, "department", department["id"], AdministratorsWrite(
            expected_revision=department["revision"], account_ids=[account["id"]],
        ),
    )
    login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    assert "organization-management" in login.json()["menu_permissions"]
    capabilities = client.get("/api/v1/organization-management/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["can_read"] is True
    assert capabilities.json()["can_invite_people"] is False
    assert client.get("/api/v1/organization-management/people").status_code == 200
    denied = client.post("/api/v1/organization-management/invitations", json=request)
    assert denied.status_code == 403
    assert denied.json()["code"] == "owner_required"
    assert not data["mail"].invitations


def test_synced_entra_employee_cannot_be_password_invited_and_keeps_microsoft_login(
    entra_http: tuple[TestClient, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, data = entra_http
    settings = mail_settings(database_url=data["settings"].database_url)
    mail = CapturedMail(settings)
    invitations = UserInvitationService(data["service"], settings, mail)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[invitation_service] = lambda: invitations
    monkeypatch.setattr(directory_catalog, "get_settings", lambda: settings)
    person = next(row for row in client.get(
        "/api/v1/organization-management/people",
    ).json()["items"] if row["id"] == data["person"]["id"])
    assert person["externally_managed"]
    assert person["account_link_state"] == "awaiting_sign_in"
    denied = client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [person["id"]],
    })
    assert denied.status_code == 200
    assert denied.json()[0]["status"] == "failed"
    assert "Microsoft" in denied.json()[0]["detail"]
    assert not mail.invitations
    with data["service"].store.connection() as connection:
        assert connection.execute(
            "SELECT count(*) AS n FROM directory_user_invitation",
        ).fetchone()["n"] == 0
    login = client.post("/api/v1/auth/entra", json={"id_token": "verified-employee"})
    assert login.status_code == 200
    assert login.json()["method"] == "entra"
    assert login.json()["governance_user_id"] == person["governance_user_id"]


def test_batch_partial_failure_and_resend_invalidate_the_old_invitation(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    service, owner = data["directory"], data["owner"]
    peer = service.create_person(owner, PersonCreate(
        governance_user_id="archived@example.com", display_name="Archived employee",
        department_id=data["person"]["department_id"],
    ))
    with service.store.connection() as connection:
        connection.execute(
            "UPDATE directory_person SET status='archived' WHERE id=%s", (UUID(peer["id"]),),
        )
    response = client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [data["person"]["id"], peer["id"]],
    })
    assert response.status_code == 200
    assert [item["status"] for item in response.json()] == ["sent", "failed"]
    assert len(data["mail"].invitations) == 1
    original = data["mail"].invitations[0][1]
    with service.store.connection() as connection:
        connection.execute(
            "UPDATE directory_user_invitation SET invited_at=now()-interval '61 seconds'",
        )
    replacement = invite(client, data)
    assert replacement != original
    client.cookies.clear()
    assert client.post("/api/v1/auth/registration/code", json={
        "token": original, "email": data["person"]["contact_email"],
    }).status_code == 400
    assert client.post("/api/v1/auth/registration/code", json={
        "token": replacement, "email": data["person"]["contact_email"],
    }).status_code == 200


@pytest.mark.parametrize("change", ["email_changed", "disabled", "archived", None])
def test_stale_invitation_does_not_reserve_an_ineligible_persons_email(
    invited_app: tuple[TestClient, dict[str, Any]], change: str | None,
) -> None:
    client, data = invited_app
    original = invite(client, data)
    service, owner, person = data["directory"], data["owner"], data["person"]
    with service.store.connection() as connection:
        if change == "email_changed":
            connection.execute(
                "UPDATE directory_person SET contact_email='corrected@example.com' WHERE id=%s",
                (UUID(person["id"]),),
            )
        elif change == "disabled":
            connection.execute(
                "UPDATE directory_person SET manual_disabled=true WHERE id=%s",
                (UUID(person["id"]),),
            )
        elif change == "archived":
            connection.execute(
                "UPDATE directory_person SET status='archived' WHERE id=%s",
                (UUID(person["id"]),),
            )
    replacement = service.create_person(owner, PersonCreate(
        governance_user_id="replacement@example.com", display_name="Replacement employee",
        contact_email=person["contact_email"], department_id=person["department_id"],
    ))
    response = client.post("/api/v1/organization-management/invitations", json={
        "person_ids": [replacement["id"]],
    })
    assert response.status_code == 200
    assert response.json()[0]["status"] == ("failed" if change is None else "sent")
    client.cookies.clear()
    assert client.post("/api/v1/auth/registration/code", json={
        "token": original, "email": person["contact_email"],
    }).status_code == (200 if change is None else 400)
    if change is not None:
        assert client.post("/api/v1/auth/registration/code", json={
            "token": data["mail"].invitations[-1][1], "email": person["contact_email"],
        }).status_code == 200


@pytest.mark.parametrize("change", ["disabled", "email_changed"])
def test_registration_rechecks_the_invited_person_before_creating_an_account(
    invited_app: tuple[TestClient, dict[str, Any]], change: str,
) -> None:
    client, data = invited_app
    body = registration_body(client, data, invite(client, data))
    with data["directory"].store.connection() as connection:
        if change == "disabled":
            connection.execute(
                "UPDATE directory_person SET manual_disabled=true WHERE id=%s",
                (UUID(data["person"]["id"]),),
            )
        else:
            connection.execute(
                "UPDATE directory_person SET contact_email='changed@example.com' WHERE id=%s",
                (UUID(data["person"]["id"]),),
            )
    assert client.post("/api/v1/auth/registration", json=body).status_code == (
        409 if change == "disabled" else 400
    )
    assert data["auth"].find_user_by_email(body["email"]) is None


def test_registration_code_hourly_limit_is_shared_by_successive_requests(
    invited_app: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = invited_app
    token = invite(client, data)
    body = registration_body(client, data, token)
    request = {"token": token, "email": body["email"]}
    for _ in range(4):
        with data["directory"].store.connection() as connection:
            connection.execute(
                "UPDATE directory_user_invitation SET code_issued_at=now()-interval '61 seconds'",
            )
        assert client.post("/api/v1/auth/registration/code", json=request).status_code == 200
    with data["directory"].store.connection() as connection:
        connection.execute(
            "UPDATE directory_user_invitation SET code_issued_at=now()-interval '61 seconds'",
        )
    assert client.post("/api/v1/auth/registration/code", json=request).status_code == 429
    assert len(data["mail"].codes) == 5


def test_forward_invitation_migration_preserves_existing_history(
    local_postgres: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = "052_user_invitations.up.sql"
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for path in migration_runner.migration_files(REPOSITORY_ROOT / "migrations"):
        if path.name != target:
            shutil.copy2(path, migrations / path.name)
    settings = Settings(database_url=local_postgres, migrations_dir=migrations)
    monkeypatch.setattr(migration_runner, "get_settings", lambda: settings)
    migration_runner.migrate()
    seed_history(local_postgres)
    before, old_ledger = historical_data(local_postgres), ledger(local_postgres)
    shutil.copy2(REPOSITORY_ROOT / "migrations" / target, migrations / target)
    assert migration_runner.migrate() == ["052_user_invitations"]
    assert historical_data(local_postgres) == before
    assert ledger(local_postgres)[:-1] == old_ledger
    assert migration_runner.migrate() == []
