from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from backend.api import app, get_entra_verifier
from backend.http.dependencies import get_repository
from backend.http.model_platform import _bind_invocation_identity
from backend.http.service_dependencies import model_router_execution_service, runtime_service
from backend.http.session import get_auth_store
from backend.services.auth_service import (
    AuthError,
    EntraIdentity,
    SessionIdentity,
    hash_password,
    hash_session_token,
)
from tests.backend.governance.test_directory_service import directory as directory
from tests.backend.governance.test_directory_sync_worker import (
    GROUP,
    TENANT,
    USER,
    approve,
    setup_sync,
)
from tests.backend.persistence.test_directory_migration import (
    directory_database as directory_database,
)
from tests.backend.persistence.test_directory_migration import (
    local_postgres as local_postgres,
)
from tests.platform.api.api_support import _usage_record
from turnstile_core.config import Settings, get_settings
from turnstile_core.domain.directory import (
    AccountLinkWrite,
    AdministratorsWrite,
    ConnectionWrite,
    DirectoryPrincipal,
    GroupMapping,
    GroupMappingsWrite,
    OrganizationWrite,
    PersonCreate,
    PersonStatusWrite,
    SyncJobWrite,
    TeamsWrite,
    UnitWrite,
)
from turnstile_core.domain.runtime_models import (
    ChatMessage,
    InvocationMetadata,
    ModelInvocationRequest,
    ModelInvocationResponse,
)
from turnstile_core.persistence.auth_store import AuthStore
from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy, UsageFilters
from turnstile_core.services import directory_catalog
from turnstile_core.services.directory_catalog import directory_store
from turnstile_core.services.directory_service import DirectoryService

pytest_plugins = ("tests.platform.api.api_fixtures",)


@pytest.fixture
def entra_http(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    service, owner = directory
    connections, worker, graph, saved, department_id = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "http-sign-in")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    team = service.create_unit(owner, saved["organization_id"], UnitWrite(
        code="sign-in-team", name="Sign-in team", kind="team", parent_unit_id=department_id,
    ))
    service.set_teams(owner, UUID(person["id"]), TeamsWrite(
        expected_revision=person["revision"], team_ids=[team["id"]],
    ))
    peers = {}
    second = next(
        unit for unit in service.units(owner, saved["organization_id"])
        if unit["kind"] == "department" and unit["id"] != department_id
    )
    for label, department, teams in [
        ("department", department_id, []), ("team", department_id, [team["id"]]),
        ("other_department", second["id"], []),
    ]:
        peers[label] = service.create_person(owner, PersonCreate(
            governance_user_id=f"{label}@example.com", display_name=label,
            department_id=department, team_ids=teams,
        ))
    other_org = service.create_organization(owner, OrganizationWrite(code="other", name="Other"))
    other_dept = service.create_unit(owner, other_org["id"], UnitWrite(
        code="outside", name="Outside", kind="department",
    ))
    peers["other_organization"] = service.create_person(owner, PersonCreate(
        governance_user_id="outsider@example.com", display_name="Outside",
        department_id=other_dept["id"],
    ))
    settings = Settings(
        database_url=directory_database, directory_source="database",
        organization_management_enabled=True,
    )
    monkeypatch.setattr(directory_catalog, "get_settings", lambda: settings)
    auth = AuthStore(directory_database)
    repository = PostgreSqlOpsDbProxy(directory_database)
    now = datetime.now(UTC)
    assert owner.account_id is not None
    assert auth.create_session(
        owner.account_id, hash_session_token("entra-owner"), "entra",
        now, now + timedelta(hours=1),
    )

    class VerifiedEmployee:
        def verify(self, token: str) -> EntraIdentity:
            if token != "verified-employee":
                raise AuthError("Invalid identity token")
            return EntraIdentity(
                email="different-login@example.com", display_name="Verified employee",
                tenant_id=str(TENANT), object_id=str(USER),
            )

    client = TestClient(app)
    overrides: dict[Callable[..., Any], Callable[..., Any]] = {
        get_settings: lambda: settings, get_auth_store: lambda: auth,
        get_repository: lambda: repository, get_entra_verifier: VerifiedEmployee,
    }
    previous = app.dependency_overrides.copy()
    app.dependency_overrides.update(overrides)
    client.cookies.set(settings.session_cookie_name, "entra-owner")
    try:
        yield client, {
            "service": service, "owner": owner, "person": person, "peers": peers,
            "organization": saved["organization_id"], "department": department_id,
            "team": team["id"], "settings": settings,
            "connections": connections, "worker": worker, "graph": graph, "connection": saved,
        }
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        auth.close()
        repository.close()
        directory_store(directory_database).close()
        directory_store.cache_clear()


@pytest.mark.parametrize("role", ["user", "team", "department", "organization", "owner"])
def test_microsoft_auto_link_uses_existing_role_menus_and_exact_data_scope(
    entra_http: tuple[TestClient, dict[str, Any]], role: str,
) -> None:
    client, data = entra_http
    initial = client.get("/api/v1/organization-management/people").json()
    imported = next(person for person in initial["items"] if person["id"] == data["person"]["id"])
    assert imported["account_link_state"] == "awaiting_sign_in"
    login = client.post("/api/v1/auth/entra", json={"id_token": "verified-employee"})
    assert login.status_code == 200, login.text
    profile = login.json()
    assert profile["role"] == "member"
    assert profile["governance_user_id"] == "example@example.com"
    assert profile["menu_permissions"] == ["user-settings", "finops-invoke"]
    service, owner = data["service"], data["owner"]
    if role in {"team", "department", "organization"}:
        identity = data[role]
        scope = service.organizations(owner) if role == "organization" else service.units(
            owner, data["organization"],
        )
        row = next(item for item in scope if item["id"] == identity)
        service.set_menu_administrators(owner, role, identity, AdministratorsWrite(
            expected_revision=row["revision"], account_ids=[UUID(profile["id"])],
        ))
    elif role == "owner":
        client.cookies.clear()
        client.cookies.set(data["settings"].session_cookie_name, "entra-owner")
    current = client.get("/api/v1/auth/me")
    assert current.status_code == 200
    menus = current.json()["menu_permissions"]
    people = client.get("/api/v1/organization-management/people")
    if role == "user":
        assert menus == ["user-settings", "finops-invoke"]
        assert people.status_code == 403
    else:
        assert "organization-management" in menus
        assert people.status_code == 200, people.text
        expected = {data["person"]["id"], data["peers"]["team"]["id"]}
        if role in {"department", "organization", "owner"}:
            expected.add(data["peers"]["department"]["id"])
        if role in {"organization", "owner"}:
            expected.add(data["peers"]["other_department"]["id"])
        if role == "owner":
            expected.add(data["peers"]["other_organization"]["id"])
        assert {person["id"] for person in people.json()["items"]} == expected
        assert current.json()["role"] == ("owner" if role == "owner" else "member")
    if role != "owner":
        assert "permission-management" not in menus and "settings" not in menus
        assert client.get("/api/v1/permission-management").status_code == 403
        assert client.get("/api/v1/organization-management/accounts").status_code == 403
        assert client.get(
            f"/api/v1/organization-management/people/{data['peers']['other_organization']['id']}",
        ).status_code in {403, 404}


def test_invalid_token_does_not_create_an_account_or_association(
    entra_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = entra_http
    denied = client.post("/api/v1/auth/entra", json={"id_token": "invalid"})
    assert denied.status_code == 401
    with data["service"].store.connection() as db:
        assert not db.execute("SELECT 1 FROM directory_account_link").fetchone()
        assert not db.execute("SELECT 1 FROM app_user_external_identity").fetchone()
    page = client.get("/api/v1/organization-management/people")
    assert page.status_code == 200
    assert next(
        person for person in page.json()["items"] if person["id"] == data["person"]["id"]
    )["account_link_state"] == "awaiting_sign_in"


def test_revoked_scoped_role_immediately_removes_its_session_visibility(
    entra_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = entra_http
    login = client.post("/api/v1/auth/entra", json={"id_token": "verified-employee"})
    assert login.status_code == 200
    service, owner = data["service"], data["owner"]
    team = next(
        unit for unit in service.units(owner, data["organization"]) if unit["id"] == data["team"]
    )
    appointed = service.set_menu_administrators(owner, "team", team["id"], AdministratorsWrite(
        expected_revision=team["revision"], account_ids=[UUID(login.json()["id"])],
    ))
    authorized = client.get("/api/v1/auth/me").json()
    assert authorized["menu_permission_groups"] == ["team_admin"]
    assert client.get("/api/v1/organization-management/people").json()["total"] == 2
    service.set_menu_administrators(owner, "team", team["id"], AdministratorsWrite(
        expected_revision=appointed["revision"], account_ids=[],
    ))
    revoked = client.get("/api/v1/auth/me").json()
    assert revoked["menu_permissions"] == ["user-settings", "finops-invoke"]
    assert revoked["directory_scope_key"] != authorized["directory_scope_key"]
    assert revoked["directory_permission_revision"] > authorized["directory_permission_revision"]
    assert client.get("/api/v1/organization-management/people").status_code == 403


@pytest.mark.parametrize("mismatch", ["object", "tenant"])
def test_existing_verified_session_cannot_read_a_different_directory_identity_by_email(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    service, owner = directory
    settings = Settings(
        database_url=directory_database, directory_source="database",
        organization_management_enabled=True,
    )
    monkeypatch.setattr(directory_catalog, "get_settings", lambda: settings)
    auth = AuthStore(directory_database)
    repository = PostgreSqlOpsDbProxy(directory_database)
    tenant = uuid4() if mismatch == "tenant" else TENANT
    email = "same-email@example.com"

    class VerifiedAccount:
        def verify(self, token: str) -> EntraIdentity:
            assert token == "verified-existing-account"
            return EntraIdentity(
                email=email, display_name="Existing account",
                tenant_id=str(tenant), object_id=str(USER),
            )

    now = datetime.now(UTC)
    assert owner.account_id is not None
    assert auth.create_session(
        owner.account_id, hash_session_token("collision-owner"), "entra",
        now, now + timedelta(hours=1),
    )
    previous = app.dependency_overrides.copy()
    app.dependency_overrides.update({
        get_settings: lambda: settings, get_auth_store: lambda: auth,
        get_repository: lambda: repository, get_entra_verifier: VerifiedAccount,
    })
    client = TestClient(app)
    try:
        client.cookies.set(settings.session_cookie_name, "collision-owner")
        policy = client.get("/api/v1/permission-management").json()
        policy["groups"]["user"] += [
            "finops-overview", "finops-analytics", "finops-trends", "finops-requests",
        ]
        allowed = client.put("/api/v1/permission-management", json={
            "groups": policy["groups"], "expected_revision": policy["revision"],
        })
        assert allowed.status_code == 200, allowed.text
        first = client.post("/api/v1/auth/entra", json={"id_token": "verified-existing-account"})
        assert first.status_code == 200, first.text
        account_id = UUID(first.json()["id"])
        assert first.json()["governance_user_id"] is None
        connections, worker, graph, saved, _ = setup_sync(service, owner)
        graph.users[0].update({
            "id": str(uuid4()) if mismatch == "object" else str(USER),
            "mail": email, "userPrincipalName": email,
            "displayName": "Different directory employee",
        })
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "different-user")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, job)
        worker.run_once(worker_id="test")
        assert service.store.linked_person(account_id) is None
        for repeat in (False, True):
            if repeat:
                signed_in = client.post("/api/v1/auth/entra", json={
                    "id_token": "verified-existing-account",
                })
                assert signed_in.status_code == 200, signed_in.text
            assert client.get("/api/v1/auth/me").json()["governance_user_id"] is None
            catalog = client.get("/api/v1/enterprise/entities")
            queried = client.get("/api/v1/enterprise/query-entities", params={
                "from": (now - timedelta(days=1)).isoformat(),
                "to": (now + timedelta(days=1)).isoformat(),
            })
            assert catalog.status_code == queried.status_code == 200
            assert catalog.json()["users"] == queried.json()["users"] == []
            principal = service.store.principal(account_id, email, "member")
            assert principal.data_scope is not None and principal.data_scope.user_ids == ()
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        auth.close()
        repository.close()
        directory_store(directory_database).close()
        directory_store.cache_clear()


@pytest.fixture
def directory_http(
    directory_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    settings = Settings(
        database_url=directory_database,
        directory_source="database",
        organization_management_enabled=True,
    )
    monkeypatch.setattr(directory_catalog, "get_settings", lambda: settings)
    store = directory_store(directory_database)
    store.initialize_empty()
    accounts = AuthStore(directory_database)
    repository = PostgreSqlOpsDbProxy(directory_database)
    password = hash_password("long-test-directory-password")
    owner = accounts.create_password_user("owner@example.com", "Owner", password, "owner")
    member = accounts.create_password_user("member@example.com", "Member", password)
    now = datetime.now(UTC)
    for user, token in ((owner, "directory-owner"), (member, "directory-member")):
        assert accounts.create_session(
            user["id"],
            hash_session_token(token),
            "password",
            now,
            now + timedelta(hours=1),
            expected_password_hash=password,
        )
    service = DirectoryService(store)
    principal = DirectoryPrincipal(account_id=owner["id"], email=owner["email"], role="owner")
    organization = service.create_organization(
        principal,
        OrganizationWrite(code="example", name="Example"),
    )
    first = service.create_unit(
        principal,
        organization["id"],
        UnitWrite(code="first", name="First", kind="department"),
    )
    second = service.create_unit(
        principal,
        organization["id"],
        UnitWrite(code="second", name="Second", kind="department"),
    )
    person = service.create_person(
        principal,
        PersonCreate(
            governance_user_id=member["email"],
            display_name="Member",
            department_id=first["id"],
        ),
    )
    service.link_account(
        principal,
        UUID(person["id"]),
        AccountLinkWrite(
            expected_revision=person["revision"],
            app_user_id=member["id"],
        ),
    )
    service.set_administrators(
        principal,
        first["id"],
        AdministratorsWrite(
            expected_revision=first["revision"],
            account_ids=[member["id"]],
        ),
    )
    outsider = service.create_person(
        principal,
        PersonCreate(
            governance_user_id="other@example.com",
            display_name="Other",
            department_id=second["id"],
        ),
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_auth_store] = lambda: accounts
    app.dependency_overrides[get_repository] = lambda: repository
    client = TestClient(app)
    client.cookies.set(settings.session_cookie_name, "directory-owner")
    try:
        yield (
            client,
            {
                "organization": organization,
                "first": first,
                "second": second,
                "person": person,
                "outsider": outsider,
                "settings": settings,
            },
        )
    finally:
        client.close()
        app.dependency_overrides.clear()
        accounts.close()
        repository.close()
        store.close()
        directory_store.cache_clear()


def test_directory_api_authentication_and_department_scope(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    assert client.get("/api/v1/organization-management/capabilities").json()["can_read"]
    client.cookies.set("turnstile_session", "directory-member")
    page = client.get("/api/v1/organization-management/people").json()
    assert page["total"] == 1 and len(page["items"]) == 1
    outside = client.get(f"/api/v1/organization-management/people/{data['outsider']['id']}")
    assert outside.status_code == 404
    denied = client.patch(
        f"/api/v1/organization-management/people/{data['outsider']['id']}",
        json={"display_name": "Forbidden", "expected_revision": data["outsider"]["revision"]},
    )
    assert denied.status_code == 404
    assert (
        client.post(
            "/api/v1/organization-management/organizations",
            json={
                "code": "forbidden",
                "name": "Forbidden",
            },
        ).status_code
        == 403
    )
    catalog = client.get("/api/v1/enterprise/entities").json()
    assert {row["id"] for row in catalog["departments"]} == {data["first"]["id"]}
    assert client.get("/api/v1/organization-management/accounts").status_code == 403
    assert client.get("/api/v1/application-access/applications").status_code == 403
    assert client.get("/api/v1/copilot/status").status_code == 403
    assert (
        client.get("/api/v1/organization-management/accounts").headers["cache-control"]
        == "no-store"
    )
    client.cookies.clear()
    assert client.get("/api/v1/organization-management/people").status_code == 401


def test_deferred_department_audit_is_visible_only_to_the_current_department(
    entra_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = entra_http
    service, owner = data["service"], data["owner"]
    connections, worker, saved = data["connections"], data["worker"], data["connection"]
    auth = app.dependency_overrides[get_auth_store]()
    now = datetime.now(UTC)
    password = hash_password("local-deferred-audit-password")
    tokens = {}
    for label in ("department", "other_department"):
        person = data["peers"][label]
        account = auth.create_password_user(f"audit-{label}@example.com", label, password)
        service.link_account(owner, UUID(person["id"]), AccountLinkWrite(
            expected_revision=person["revision"], app_user_id=account["id"],
        ))
        department = next(unit for unit in service.units(owner, data["organization"]) if (
            unit["id"] == person["department_id"]
        ))
        service.set_administrators(owner, department["id"], AdministratorsWrite(
            expected_revision=department["revision"], account_ids=[account["id"]],
        ))
        tokens[label] = f"audit-{label}-session"
        assert auth.create_session(
            account["id"], hash_session_token(tokens[label]), "password",
            now, now + timedelta(hours=1), expected_password_hash=password,
        )
    proposed_department = data["peers"]["other_department"]["department_id"]
    saved = connections.set_mappings(owner, UUID(saved["id"]), GroupMappingsWrite(
        expected_revision=saved["revision"],
        items=[GroupMapping(group_id=GROUP, unit_id=proposed_department)],
    ))
    connections.validate(owner, UUID(saved["id"]))
    saved = connections.update(owner, UUID(saved["id"]), ConnectionWrite(
        name=saved["name"], organization_id=data["organization"],
        tenant_id=TENANT, expected_revision=saved["revision"], enabled=True,
    ))
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "deferred-audit")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["deferred_conflicts"] == 1
    approve(connections, owner, service, job)
    applied = worker.run_once(worker_id="test")
    assert applied and applied["status"] == "succeeded"
    person = next(row for row in service.people(owner).items if row["id"] == data["person"]["id"])
    assert person["department_id"] == data["department"]
    client.cookies.clear()
    client.cookies.set(data["settings"].session_cookie_name, tokens["other_department"])
    person_url = f"/api/v1/organization-management/people/{person['id']}"
    assert client.get(person_url).status_code == 404
    outside_audit = client.get("/api/v1/organization-management/audit")
    assert outside_audit.status_code == 200
    assert person["governance_user_id"] not in outside_audit.text
    assert not any(row["entity_id"] == person["id"] for row in outside_audit.json())
    client.cookies.set(data["settings"].session_cookie_name, tokens["department"])
    assert client.get(person_url).status_code == 200
    current_audit = client.get("/api/v1/organization-management/audit")
    assert current_audit.status_code == 200
    deferred = [row for row in current_audit.json() if (
        row["entity_id"] == person["id"] and row["action"] == "sync_deferred"
    )]
    assert len(deferred) == 1
    assert deferred[0]["department_id"] == data["department"]
    assert deferred[0]["after_value"]["person"]["governance_user_id"] == (
        person["governance_user_id"]
    )


def test_menu_group_profile_and_password_login_do_not_change_data_authorization(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    person_url = f"/api/v1/organization-management/people/{data['person']['id']}"
    client.cookies.set("turnstile_session", "directory-member")
    before = client.get("/api/v1/auth/me").json()
    assert before["menu_permission_group"] == "department_admin"
    assert "organization-management" in before["menu_permissions"]
    client.cookies.set("turnstile_session", "directory-owner")
    person = client.get(person_url).json()
    response = client.patch(
        person_url,
        json={
            "display_name": person["display_name"],
            "expected_revision": person["revision"],
            "menu_permission_groups": ["organization_admin", "team_admin"],
        },
    )
    assert response.status_code == 200, response.text
    client.cookies.set("turnstile_session", "directory-member")
    after = client.get("/api/v1/auth/me").json()
    assert after["menu_permission_group"] == "department_admin"
    assert set(after["menu_permission_groups"]) == {
        "organization_admin", "team_admin", "department_admin"
    }
    assert "settings" not in after["menu_permissions"]
    assert after["role"] == before["role"] == "member"
    assert after["directory_scope_key"] == before["directory_scope_key"]
    assert after["directory_permission_revision"] > before["directory_permission_revision"]
    assert client.get("/api/v1/application-access/applications").status_code == 403
    assert client.get("/api/v1/copilot/status").status_code == 403
    assert client.get("/api/v1/organization-management/accounts").status_code == 403
    assert client.get("/api/v1/organization-management/people").json()["total"] == 1
    denied = client.patch(
        person_url,
        json={
            "display_name": person["display_name"],
            "expected_revision": response.json()["revision"],
            "menu_permission_group": "department_admin",
        },
    )
    assert denied.status_code == 403
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "member@example.com", "password": "long-test-directory-password"},
    )
    assert login.status_code == 200, login.text
    assert login.json()["menu_permissions"] == after["menu_permissions"]
    assert login.json()["menu_permission_groups"] == after["menu_permission_groups"]


def test_revoked_department_admin_does_not_recover_legacy_global_read(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    client.cookies.set("turnstile_session", "directory-member")
    prior = client.get("/api/v1/auth/me").json()
    client.cookies.set("turnstile_session", "directory-owner")
    units = client.get(
        f"/api/v1/organization-management/organizations/{data['organization']['id']}/units",
    ).json()
    department = next(unit for unit in units if unit["id"] == data["first"]["id"])
    response = client.put(
        f"/api/v1/organization-management/departments/{department['id']}/administrators",
        json={"expected_revision": department["revision"], "account_ids": []},
    )
    assert response.status_code == 200, response.text
    client.cookies.set("turnstile_session", "directory-member")
    profile = client.get("/api/v1/auth/me").json()
    assert profile["directory_permission_revision"] > prior["directory_permission_revision"]
    assert profile["directory_scope_key"] != prior["directory_scope_key"]
    assert client.get("/api/v1/organization-management/capabilities").status_code == 403
    assert client.get("/api/v1/organization-management/people").status_code == 403
    own_catalog = client.get("/api/v1/enterprise/entities").json()
    assert [row["id"] for row in own_catalog["users"]] == [data["person"]["governance_user_id"]]
    assert client.get("/api/v1/application-access/applications").status_code == 403


def test_scoped_admin_endpoints_update_labels_and_do_not_alias_team_or_create_owner(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    root = "/api/v1/organization-management"
    person = client.get(f"{root}/people/{data['person']['id']}").json()
    account_id = person["app_user_id"]
    team = client.post(
        f"{root}/organizations/{data['organization']['id']}/units",
        json={
            "name": "Team", "code": "team", "kind": "team",
            "parent_unit_id": data["first"]["id"],
        },
    ).json()
    assert client.get(f"{root}/menu-administrators/team/{team['id']}").json() == []
    result = client.put(
        f"{root}/people/{person['id']}/teams",
        json={"team_ids": [team["id"]], "expected_revision": person["revision"]},
    )
    assert result.status_code == 200
    for kind, scope in (("organization", data["organization"]), ("team", team)):
        response = client.put(
            f"{root}/menu-administrators/{kind}/{scope['id']}",
            json={"account_ids": [account_id], "expected_revision": scope["revision"]},
        )
        assert response.status_code == 200, response.text
    person = client.get(f"{root}/people/{person['id']}").json()
    assert set(person["menu_permission_groups"]) == {
        "organization_admin", "department_admin", "team_admin",
    }
    scoped = client.get(f"{root}/people", params={"team_id": team["id"]}).json()["items"][0]
    assert scoped["scope_menu_permission_groups"] == ["team_admin"]
    assert scoped["scope_menu_administrator_scopes"][0]["scope_id"] == team["id"]
    client.cookies.set("turnstile_session", "directory-member")
    profile = client.get("/api/v1/auth/me").json()
    assert set(profile["menu_permission_groups"]) == set(person["menu_permission_groups"])
    assert profile["role"] == "member"
    assert {
        (item["scope_kind"], item["scope_id"]) for item in profile["menu_administrator_scopes"]
    } == {
        ("organization", data["organization"]["id"]),
        ("department", data["first"]["id"]), ("team", team["id"]),
    }
    assert client.get(f"{root}/accounts").status_code == 403
    assert client.get(
        f"{root}/menu-administrators/organization/{data['organization']['id']}"
    ).status_code == 403


def test_invocation_requires_account_binding_and_explicit_delegation(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    from fastapi import HTTPException

    client, data = directory_http
    profile = client.get("/api/v1/auth/me").json()
    service = DirectoryService(directory_store(data["settings"].database_url))
    principal = DirectoryPrincipal(
        account_id=UUID(profile["id"]),
        email=profile["email"],
        role="owner",
    )
    service.create_person(
        principal,
        PersonCreate(
            display_name="Same email, not bound",
            governance_user_id=profile["email"],
            department_id=data["first"]["id"],
        ),
    )
    identity = SessionIdentity(
        id=profile["id"],
        email=profile["email"],
        name="Owner",
        role="owner",
        method="password",
        session_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    metadata = {
        field: "unattributed"
        for field in (
            "organization_id",
            "organization",
            "department_id",
            "department",
            "project_id",
            "project",
            "agent_id",
            "agent",
            "user_id",
            "user",
            "workflow",
            "model_id",
            "model",
            "runtime",
            "request_source",
            "run_id",
        )
    }
    metadata["user_id"] = profile["email"]
    request = ModelInvocationRequest(
        runtime_id=uuid4(),
        model_id=uuid4(),
        messages=[ChatMessage(role="user", content="test")],
        metadata=InvocationMetadata.model_validate(metadata),
    )
    repository = app.dependency_overrides[get_repository]()
    with pytest.raises(HTTPException) as missing:
        _bind_invocation_identity(request, identity, repository, data["settings"])
    assert missing.value.status_code == 409
    delegated = request.model_copy(
        update={
            "metadata": request.metadata.model_copy(
                update={
                    "user_id": data["outsider"]["governance_user_id"],
                }
            )
        }
    )
    with pytest.raises(HTTPException) as denied:
        _bind_invocation_identity(delegated, identity, repository, data["settings"])
    assert denied.value.status_code == 403


def test_personal_directory_scope_allows_self_budget_and_invocation_only(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    from fastapi import HTTPException

    client, data = directory_http
    owner_profile = client.get("/api/v1/auth/me").json()
    store = directory_store(data["settings"].database_url)
    service = DirectoryService(store)
    owner = DirectoryPrincipal(
        account_id=UUID(owner_profile["id"]), email=owner_profile["email"], role="owner",
    )
    first = next(unit for unit in service.units(owner, data["organization"]["id"])
                 if unit["id"] == data["first"]["id"])
    service.set_administrators(
        owner, first["id"],
        AdministratorsWrite(expected_revision=first["revision"], account_ids=[]),
    )
    client.cookies.set("turnstile_session", "directory-member")
    profile = client.get("/api/v1/auth/me").json()
    principal = store.principal(UUID(profile["id"]), profile["email"], "member")
    assert principal.data_scope is not None
    assert principal.data_scope.department_ids == ()
    assert principal.data_scope.user_ids == (profile["governance_user_id"],)
    budget = client.get("/api/v1/budgets", params={
        "period": datetime.now(UTC).strftime("%Y-%m"), "include_users": True,
    })
    assert budget.status_code == 200
    visible_users = {
        item["scope_id"] for item in budget.json()["items"] if item["scope_type"] == "user"
    }
    assert visible_users == {
        profile["governance_user_id"],
    }
    identity = SessionIdentity(
        id=profile["id"], email=profile["email"], name=profile["name"], role="member",
        method="password", session_expires_at=datetime.now(UTC) + timedelta(hours=1),
        directory_department_ids=principal.department_ids, data_scope=principal.data_scope,
        governance_user_id=profile["governance_user_id"], directory_person_active=True,
    )
    metadata: dict[str, Any] = {name: "unattributed" for name in (
        "organization_id", "organization", "department_id", "department", "project_id",
        "project", "agent_id", "agent", "user_id", "user", "workflow", "model_id", "model",
        "runtime", "request_source", "run_id",
    )}
    metadata.update(user_id=identity.effective_user_id, turn_index=1)
    request = ModelInvocationRequest(
        runtime_id=uuid4(), model_id=uuid4(),
        messages=[ChatMessage(role="user", content="test")],
        metadata=InvocationMetadata.model_validate(metadata),
        router_context={
            "_router_authorized_id": str(uuid4()), "subscription_key_authenticated": True,
            "task_type": "code",
        },
    )
    repository = app.dependency_overrides[get_repository]()
    bound = _bind_invocation_identity(request, identity, repository, data["settings"])
    assert bound.metadata.user_id == profile["governance_user_id"]
    assert bound.metadata.department_id == data["first"]["id"]
    assert bound.metadata.organization_id == data["organization"]["id"]
    assert bound.metadata.project_id == "unattributed"
    assert bound.router_context == {"task_type": "code"}
    with pytest.raises(HTTPException) as denied:
        _bind_invocation_identity(
            request.model_copy(update={"metadata": request.metadata.model_copy(
                update={"user_id": data["outsider"]["governance_user_id"]},
            )}), identity, repository, data["settings"],
        )
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as wrong_project:
        _bind_invocation_identity(
            request.model_copy(update={"metadata": request.metadata.model_copy(
                update={"project_id": "outside-project"},
            )}), identity, repository, data["settings"],
        )
    assert wrong_project.value.status_code == 422
    client.cookies.set("turnstile_session", "directory-owner")
    policy = client.get("/api/v1/permission-management").json()
    policy["groups"]["user"] = ["user-settings"]
    saved = client.put("/api/v1/permission-management", json={
        "groups": policy["groups"], "expected_revision": policy["revision"],
    })
    assert saved.status_code == 200
    client.cookies.set("turnstile_session", "directory-member")
    assert client.get("/api/v1/budgets", params={
        "period": datetime.now(UTC).strftime("%Y-%m"),
    }).status_code == 403


def test_database_invocation_cannot_forge_an_assigned_router_to_bypass_model_policy(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    from backend.services.runtime_service import ModelRuntimeService
    from tests.platform.api.test_model_router_api import valid_definition
    from turnstile_core.persistence.in_memory import InMemoryRepository

    client, data = directory_http
    owner = client.get("/api/v1/auth/me").json()
    repository = InMemoryRepository()
    repository.gateways[0]["base_url"] = "https://gateway.example.test/llm"
    models = [model for model in repository.models if model["enabled"]]
    allowed, denied = models[:2]
    person = data["person"]["governance_user_id"]
    router = repository.create_model_router(UUID(owner["id"]), owner["email"], {
        "name": "Assigned router with protected conditions", "description": "",
        "definition": valid_definition(denied["id"]), "updated_by": owner["email"],
    })
    assert router is not None
    assert repository.publish_model_router(router["id"], UUID(owner["id"]), owner["email"])
    repository.user_model_router_access[person] = {router["id"]}
    repository.user_model_policies[person] = {
        "user_id": person, "model_ids": [allowed["id"]],
        "updated_at": datetime.now(UTC), "updated_by": owner["email"],
    }
    metadata = {field: "unattributed" for field in (
        "organization_id", "organization", "department_id", "department", "project_id", "project",
        "agent_id", "agent", "user_id", "user", "workflow", "model_id", "model", "runtime",
        "request_source", "run_id",
    )}
    metadata["user_id"] = person
    request = ModelInvocationRequest(
        runtime_id=denied["runtime_id"], model_id=denied["id"],
        messages=[ChatMessage(role="user", content="Must follow the assigned Router")],
        metadata=InvocationMetadata.model_validate(metadata),
        router_context={
            "_router_authorized_id": str(router["id"]), "subscription_key_authenticated": True,
        },
    )
    runtime = ModelRuntimeService(repository, data["settings"])
    assert runtime._verified_router_authorization(
        request, {"model_id": denied["id"]},
    ) == str(router["id"])
    app.dependency_overrides[get_repository] = lambda: repository
    client.cookies.set("turnstile_session", "directory-member")
    response = client.post(
        "/api/v1/model-gateway/invoke", json=request.model_dump(mode="json"),
    )
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "model_not_assigned"


def test_budget_directory_reads_do_not_require_the_organization_management_menu(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    policy = client.get("/api/v1/permission-management").json()
    policy["groups"]["department_admin"].remove("organization-management")
    saved = client.put("/api/v1/permission-management", json={
        "groups": policy["groups"], "expected_revision": policy["revision"],
    })
    assert saved.status_code == 200
    client.cookies.set("turnstile_session", "directory-member")
    capabilities = client.get("/api/v1/organization-management/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["can_read"]
    organizations = client.get("/api/v1/organization-management/organizations")
    assert organizations.status_code == 200
    units = client.get(
        f"/api/v1/organization-management/organizations/{data['organization']['id']}/units",
    )
    assert units.status_code == 200
    assert data["first"]["id"] in {row["id"] for row in units.json()}
    assert data["second"]["id"] not in {row["id"] for row in units.json()}
    assert client.get("/api/v1/organization-management/people").status_code == 200
    assert client.get("/api/v1/organization-management/audit").status_code == 403
    assert client.get("/api/v1/organization-management/connections").status_code == 403


@pytest.mark.parametrize("path", [
    "/api/v1/model-gateway/chat/completions",
    "/api/v1/model-gateway/v1/chat/completions",
    "/v1/chat/completions",
    "/chat/completions",
])
@pytest.mark.parametrize("restriction", ["archived", "source_disabled", "menu_revoked", None])
def test_database_chat_uses_current_person_and_invocation_entitlements(
    directory_http: tuple[TestClient, dict[str, Any]], path: str, restriction: str | None,
) -> None:
    client, data = directory_http
    owner_profile = client.get("/api/v1/auth/me").json()
    store = directory_store(data["settings"].database_url)
    service = DirectoryService(store)
    owner = DirectoryPrincipal(
        account_id=UUID(owner_profile["id"]), email=owner_profile["email"], role="owner",
    )
    if restriction == "archived":
        person = next(row for row in service.people(owner).items if (
            row["id"] == data["person"]["id"]
        ))
        service.set_status(owner, UUID(person["id"]), PersonStatusWrite(
            expected_revision=person["revision"], status="archived", disable_account=False,
        ))
    elif restriction == "source_disabled":
        with store.connection() as connection:
            connection_id, tenant_id = uuid4(), uuid4()
            connection.execute(
                """INSERT INTO directory_connection(id,name,organization_id,tenant_id,updated_by)
                   VALUES (%s,'Disabled source',%s,%s,%s)""",
                (connection_id, data["organization"]["id"], tenant_id, owner.email),
            )
            connection.execute(
                """INSERT INTO directory_external_binding(
                     connection_id,cloud,tenant_id,object_type,object_id,person_id,source_disabled)
                   VALUES (%s,'public',%s,'user',%s,%s,true)""",
                (connection_id, tenant_id, uuid4(), data["person"]["id"]),
            )
    elif restriction == "menu_revoked":
        policy = client.get("/api/v1/permission-management").json()
        for menus in policy["groups"].values():
            if "finops-invoke" in menus:
                menus.remove("finops-invoke")
        saved = client.put("/api/v1/permission-management", json={
            "groups": policy["groups"], "expected_revision": policy["revision"],
        })
        assert saved.status_code == 200
    runtime = Mock()
    runtime.invoke.return_value = ModelInvocationResponse(
        request_id="local-chat", content="ok", provider="test", runtime="test",
        model="local-model", gateway="test", latency_ms=0, usage=None,
    )
    router = Mock()
    router.resolve_invocation_target.side_effect = lambda request: request.model_copy(
        update={"model_id": uuid4()},
    )
    app.dependency_overrides[runtime_service] = lambda: runtime
    app.dependency_overrides[model_router_execution_service] = lambda: router
    client.cookies.set("turnstile_session", "directory-member")
    response = client.post(path, json={
        "model": "local-model", "messages": [{"role": "user", "content": "hello"}],
        "router_context": {
            "_router_authorized_id": str(uuid4()), "subscription_key_authenticated": True,
            "task_type": "local-test",
        },
    }, headers={
        "x-user-id": data["outsider"]["governance_user_id"],
        "x-department-id": data["second"]["id"],
    })
    if restriction is not None:
        expected_status = 403 if restriction == "menu_revoked" else 409
        assert response.status_code == expected_status, response.text
        runtime.invoke.assert_not_called()
        router.resolve_invocation_target.assert_not_called()
    else:
        assert response.status_code == 200, response.text
        invocation = runtime.invoke.call_args.args[0]
        assert invocation.metadata.user_id == data["person"]["governance_user_id"]
        assert invocation.metadata.department_id == data["first"]["id"]
        assert invocation.metadata.organization_id == data["organization"]["id"]
        assert invocation.metadata.project_id == invocation.metadata.agent_id == "unattributed"
        assert invocation.router_context == {"task_type": "local-test"}
        for header in ("x-project-id", "x-agent-id"):
            runtime.reset_mock()
            invalid = client.post(path, json={
                "model": "local-model", "messages": [{"role": "user", "content": "hello"}],
            }, headers={header: "outside-directory"})
            assert invalid.status_code == 422, invalid.text
            runtime.invoke.assert_not_called()


def test_historical_query_catalog_retains_unknown_ids_and_original_scope(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, _ = directory_http
    repository = app.dependency_overrides[get_repository]()
    now = datetime.now(UTC)
    record = _usage_record(str(uuid4()), "test-runtime", 10).model_copy(
        update={
            "ts": now,
            "organization_id": "retired-organization",
            "organization": "Retired Organization",
            "department_id": "unknown-department",
            "department": "Original Department",
            "user_id": "user-legacy-opaque",
            "user": "Historical Person",
        }
    )
    repository.write_token_usage(record)
    window = {
        "from": (now - timedelta(hours=1)).isoformat(),
        "to": (now + timedelta(hours=1)).isoformat(),
    }
    response = client.get("/api/v1/enterprise/query-entities", params=window)
    assert response.status_code == 200, response.text
    people = response.json()["users"]
    historical = next(row for row in people if row["id"] == "user-legacy-opaque")
    assert historical["parent_id"] == "unknown-department"
    assert historical["name"] == "Historical Person"
    assert not client.get("/api/v1/enterprise/entities").json()["invocation_testers"]
    client.cookies.set("turnstile_session", "directory-member")
    restricted = client.get("/api/v1/enterprise/query-entities", params=window)
    assert restricted.status_code == 200
    assert all(row["id"] != record.user_id for row in restricted.json()["users"])
    assert all(row["id"] != record.department_id for row in restricted.json()["departments"])


def test_http_create_retries_and_validation_do_not_echo_private_input(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    body = {
        "display_name": "Created",
        "email": "created@example.com",
        "password": "new-directory-password",
        "organization_id": data["organization"]["id"],
        "department_id": data["first"]["id"],
    }
    first = client.post(
        "/api/v1/organization-management/people",
        json=body,
        headers={"Idempotency-Key": "create-person"},
    )
    retry = client.post(
        "/api/v1/organization-management/people",
        json=body,
        headers={"Idempotency-Key": "create-person"},
    )
    assert first.status_code == retry.status_code == 201
    assert first.json() == retry.json()
    marker = "private-input-must-not-appear"
    bad = client.post(
        "/api/v1/organization-management/people",
        json={
            **body,
            "email": marker,
        },
    )
    assert bad.status_code == 422 and marker not in bad.text
    assert bad.headers["cache-control"] == "no-store"
    oversized = client.post(
        "/api/v1/organization-management/organizations",
        content=(chunk for chunk in (b'{"name":"', b"x" * (256 * 1024), b'"}')),
        headers={"Content-Type": "application/json"},
    )
    assert oversized.status_code == 413
    assert oversized.headers["cache-control"] == "no-store"


def test_new_member_requires_primary_department_and_owner_and_retired_routes_are_absent(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    root = "/api/v1/organization-management"
    body = {
        "display_name": "New member", "email": "new-login@example.com",
        "password": "new-member-test-password", "organization_id": data["organization"]["id"],
    }
    assert client.post(f"{root}/people", json=body).status_code == 422
    body["department_id"] = data["first"]["id"]
    client.cookies.set("turnstile_session", "directory-member")
    assert client.post(f"{root}/people", json=body).status_code == 403
    client.cookies.set("turnstile_session", "directory-owner")
    response = client.post(f"{root}/people", json=body)
    assert response.status_code == 201, response.text
    assert "password" not in response.text
    assert response.json()["department_id"] == data["first"]["id"]
    for path in ("transfers", "identity-conflicts"):
        assert client.get(f"{root}/{path}").status_code == 404
    assert client.post(
        f"{root}/people/{data['person']['id']}/transfer-preview", json={}
    ).status_code in (404, 405)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": body["email"], "password": body["password"]},
    )
    assert login.status_code == 200
    assert login.json()["role"] == "member"
    assert login.json()["menu_permission_groups"] == ["user"]


def test_budget_scope_does_not_disclose_other_department_allocations(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    period = datetime.now(UTC).strftime("%Y-%m")
    for kind, scope_id, limit in (
        ("organization", data["organization"]["id"], 100_000),
        ("department", data["first"]["id"], 10_000),
        ("department", data["second"]["id"], 90_000),
    ):
        response = client.put(
            f"/api/v1/budgets/{kind}/{scope_id}",
            params={"period": period},
            json={"token_limit": limit},
        )
        assert response.status_code == 200, response.text
    client.cookies.set("turnstile_session", "directory-member")
    response = client.get("/api/v1/budgets", params={"period": period})
    assert response.status_code == 200
    payload = response.json()
    assert payload["coverage"] == "department"
    organizations = [row for row in payload["items"] if row["scope_type"] == "organization"]
    assert organizations[0]["token_limit"] == 10_000
    assert all(row["scope_id"] != data["second"]["id"] for row in payload["items"])
    assert (
        client.get(
            "/api/v1/budgets/users",
            params={
                "period": period,
                "department_id": data["second"]["id"],
            },
        ).status_code
        == 404
    )


def test_renamed_department_keeps_ranking_snapshots_and_stable_trend_identity(
    directory_http: tuple[TestClient, dict[str, Any]],
) -> None:
    client, data = directory_http
    repository = app.dependency_overrides[get_repository]()
    now = datetime.now(UTC).replace(hour=12, minute=30, second=0, microsecond=0)
    for index, name in enumerate(("Before Rename", "After Rename")):
        record = _usage_record(str(uuid4()), "test-runtime", 10).model_copy(
            update={
                "ts": now + timedelta(minutes=index),
                "department_id": data["first"]["id"],
                "department": name,
                "organization_id": data["organization"]["id"],
                "organization": "Example",
                "user_id": "member@example.com",
                "user": name,
            }
        )
        repository.write_token_usage(record)
    window = {
        "from": (now - timedelta(hours=1)).isoformat(),
        "to": (now + timedelta(hours=1)).isoformat(),
    }
    response = client.get(
        "/api/v1/observability/distribution",
        params={
            **window,
            "dimension": "department",
            "split_by": "user",
        },
    )
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert len(rows) == 2 and sum(row["total_tokens"] for row in rows) == 20
    assert {row["name"] for row in rows} == {"Before Rename", "After Rename"}
    assert all(row["id"] == data["first"]["id"] for row in rows)
    assert all(len(row["breakdown"]) == 1 for row in rows)
    assert all(row["breakdown"][0]["total_tokens"] == row["total_tokens"] for row in rows)
    assert all(row["breakdown"][0]["name"] == row["name"] for row in rows)
    trend = repository.trends(
        now - timedelta(hours=1),
        now + timedelta(hours=1),
        "hour",
        "department",
        "UTC",
        UsageFilters(),
    )
    assert len(trend["points"]) == 1
    assert trend["points"][0]["label"] == "After Rename"
    assert trend["points"][0]["totals"]["total_tokens"] == 20


@pytest.mark.parametrize("interval", ["hour", "day", "week"])
@pytest.mark.parametrize("timezone", ["UTC", "Asia/Shanghai"])
def test_ungrouped_trends_support_overview_governance_and_scoped_queries(
    directory_http: tuple[TestClient, dict[str, Any]],
    interval: str,
    timezone: str,
) -> None:
    client, data = directory_http
    repository = app.dependency_overrides[get_repository]()
    now = datetime(2026, 10, 10, 12, 30, tzinfo=UTC)
    for index, (department, tokens, domain) in enumerate(
        (
            (data["first"], 10, "apim"),
            (data["second"], 20, "apim"),
            (data["first"], 1000, "github_copilot"),
        )
    ):
        repository.write_token_usage(
            _usage_record(str(uuid4()), "test-runtime", tokens).model_copy(
                update={
                    "ts": now + timedelta(minutes=index),
                    "organization_id": data["organization"]["id"],
                    "organization": "Example",
                    "department_id": department["id"],
                    "department": department["name"],
                    "usage_domain": domain,
                }
            )
        )
    params = {
        "from": (now - timedelta(hours=1)).isoformat(),
        "to": (now + timedelta(hours=1)).isoformat(),
        "group_by": "none",
        "interval": interval,
        "timezone": timezone,
    }
    response = client.get("/api/v1/observability/trends", params=params)
    assert response.status_code == 200, response.text
    points = response.json()["points"]
    assert len(points) == 1
    assert points[0]["key"] == points[0]["label"] == "all"
    assert points[0]["totals"]["total_tokens"] == 30
    assert points[0]["totals"]["calls"] == 2
    client.cookies.set("turnstile_session", "directory-member")
    scoped = client.get("/api/v1/observability/trends", params=params)
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["points"][0]["totals"]["total_tokens"] == 10
    outside = client.get(
        "/api/v1/observability/trends",
        params={**params, "department_id": data["second"]["id"]},
    )
    assert outside.status_code == 200, outside.text
    assert outside.json()["points"] == []
