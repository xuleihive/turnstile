from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet

from tests.backend.governance.test_directory_service import (
    directory as directory,
)
from tests.backend.governance.test_directory_service import hierarchy
from tests.backend.persistence.test_directory_migration import (
    directory_database as directory_database,
)
from tests.backend.persistence.test_directory_migration import (
    local_postgres as local_postgres,
)
from turnstile_core.domain.directory import (
    AccountLinkWrite,
    ConnectionWrite,
    DirectoryError,
    DirectoryPrincipal,
    GroupMapping,
    GroupMappingsWrite,
    OrganizationWrite,
    PersonCreate,
    PersonStatusWrite,
    SyncApplyWrite,
    SyncJobWrite,
    UnitWrite,
)
from turnstile_core.integrations.entra_directory import GraphDirectoryClient
from turnstile_core.persistence.auth_store import AuthStore
from turnstile_core.security import CredentialCipher
from turnstile_core.services.directory_connections import DirectoryConnectionService
from turnstile_core.services.directory_service import DirectoryService
from turnstile_core.services.directory_sync_worker import DirectorySyncWorker

TENANT = UUID("10000000-0000-4000-8000-000000000001")
GROUP = UUID("20000000-0000-4000-8000-000000000001")
USER = UUID("30000000-0000-4000-8000-000000000001")


class Graph:
    def __init__(self) -> None:
        self.users = [
            {
                "id": str(USER),
                "displayName": "Example",
                "mail": "example@example.com",
                "userPrincipalName": "example@example.com",
                "jobTitle": "Engineer",
                "accountEnabled": True,
                "userType": "Member",
            }
        ]
        self.error: DirectoryError | None = None
        self.checkpoints: list[str | None] = []

    def collection(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        del path, params
        yield from self.users

    def group(self, group_id: UUID) -> dict[str, Any]:
        return {"id": str(group_id), "visibility": "Private"}

    def user(self, object_id: UUID) -> dict[str, Any]:
        return next(user for user in self.users if user["id"] == str(object_id))

    def collection_page(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, str | None]:
        del params
        if self.error:
            raise self.error
        if "/delta" in path:
            self.checkpoints.append(path if "deltatoken" in path else None)
            return [], None, "https://graph.microsoft.com/v1.0/groups/delta?$deltatoken=private"
        if path == "users":
            return self.users, None, None
        return (
            [{"id": user["id"], "@odata.type": "#microsoft.graph.user"} for user in self.users],
            None,
            None,
        )

    def members(
        self,
        group_id: UUID,
        *,
        transitive: bool = False,
    ) -> Iterator[dict[str, Any]]:
        del group_id, transitive
        if self.error:
            raise self.error
        yield from self.users

    def delta(
        self,
        resource: str,
        *,
        checkpoint: str | None = None,
        params: Mapping[str, str] | None = None,
        heartbeat: Any = None,
    ) -> tuple[list[dict[str, Any]], str]:
        del params
        if heartbeat:
            heartbeat()
        self.checkpoints.append(checkpoint)
        return [], f"https://graph.microsoft.com/v1.0/{resource}/delta?$deltatoken=private"

    def close(self) -> None:
        pass


def setup_sync(
    service: DirectoryService,
    owner: DirectoryPrincipal,
) -> tuple[DirectoryConnectionService, DirectorySyncWorker, Graph, dict[str, Any], str]:
    organization, department, _ = hierarchy(service, owner)
    graph = Graph()
    factory = lambda _: cast(GraphDirectoryClient, graph)  # noqa: E731
    connections = DirectoryConnectionService(service, factory, sync_enabled=True)
    saved = connections.create(
        owner,
        ConnectionWrite(
            name="Example directory",
            organization_id=organization["id"],
            tenant_id=TENANT,
        ),
        None,
    )
    saved = connections.set_mappings(
        owner,
        UUID(saved["id"]),
        GroupMappingsWrite(
            expected_revision=saved["revision"],
            items=[GroupMapping(group_id=GROUP, unit_id=department["id"])],
        ),
    )
    connections.validate(owner, UUID(saved["id"]))
    saved = connections.update(
        owner,
        UUID(saved["id"]),
        ConnectionWrite(
            name=saved["name"],
            organization_id=organization["id"],
            tenant_id=TENANT,
            expected_revision=saved["revision"],
            enabled=True,
        ),
    )
    worker = DirectorySyncWorker(service.store, factory, CredentialCipher(Fernet.generate_key()))
    return connections, worker, graph, saved, department["id"]


def approve(
    connections: DirectoryConnectionService,
    owner: DirectoryPrincipal,
    service: DirectoryService,
    job: dict[str, Any],
    **approval: Any,
) -> None:
    connections.apply_job(
        owner,
        UUID(job["id"]),
        SyncApplyWrite(
            expected_directory_version=service.store.state()["active_version"],
            **approval,
        ),
    )


def test_sync_preview_apply_checkpoint_and_stable_identity(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "first")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["status"] == "awaiting_review"
    assert preview["summary"]["create"] == 1
    assert service.people(owner).total == 0
    with service.store.connection() as db:
        assert not db.execute("SELECT 1 FROM directory_sync_checkpoint").fetchone()
    approve(connections, owner, service, job)
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
    person = service.people(owner).items[0]
    assert person["menu_permission_group"] == "user"
    with service.store.connection() as db:
        assert db.execute("SELECT count(*) AS n FROM app_user").fetchone()["n"] == 1  # type: ignore[index]
        assert not db.execute("SELECT 1 FROM app_user_external_identity").fetchone()
        cipher = db.execute(
            "SELECT checkpoint_ciphertext FROM directory_sync_checkpoint"
        ).fetchone()
        assert cipher and b"private" not in cipher["checkpoint_ciphertext"]
        db.execute(
            """UPDATE directory_person SET menu_permission_group='team_admin',
                 menu_permission_groups=ARRAY['team_admin','department_admin'] WHERE id=%s""",
            (person["id"],),
        )
    graph.users[0]["mail"] = "renamed@example.com"
    graph.users[0]["displayName"] = "Renamed"
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "second")
    assert worker.run_once(worker_id="test")["summary"]["update"] == 1  # type: ignore[index]
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    edited = service.people(owner).items[0]
    assert edited["id"] == person["id"]
    assert edited["governance_user_id"] == "example@example.com"
    assert edited["contact_email"] == "renamed@example.com"
    assert edited["menu_permission_group"] == "department_admin"
    assert set(edited["menu_permission_groups"]) == {"team_admin", "department_admin"}
    assert graph.checkpoints[-1] and "private" in graph.checkpoints[-1]


def test_reviewed_sync_links_existing_verified_account_without_email_matching(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    auth = AuthStore(directory_database)
    try:
        user = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="existing-login@example.com", display_name="Verified employee",
        )
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "existing-account")
        worker.run_once(worker_id="test")
        assert service.store.linked_person(user["id"]) is None
        approve(connections, owner, service, job)
        worker.run_once(worker_id="test")
        person = service.people(owner).items[0]
        assert person["app_user_id"] == str(user["id"])
        assert person["account_email"] == "existing-login@example.com"
        assert person["governance_user_id"] == "example@example.com"
        assert person["menu_permission_groups"] == ["user"]
    finally:
        auth.close()


def test_account_link_conflict_rolls_back_the_whole_reviewed_sync(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, department = setup_sync(service, owner)
    auth = AuthStore(directory_database)
    try:
        account = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="earlier-login@example.com", display_name="Verified",
        )
        manual = service.create_person(owner, PersonCreate(
            governance_user_id="manual-person@example.com", display_name="Manual",
            department_id=department,
        ))
        service.link_account(owner, UUID(manual["id"]), AccountLinkWrite(
            app_user_id=account["id"], expected_revision=manual["revision"],
        ))
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "account-conflict")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, job)
        version = service.store.state()["active_version"]
        failed = worker.run_once(worker_id="test")
        assert failed is not None and failed["status"] == "failed"
        assert failed["error_code"] == "account_link_conflict"
        assert service.store.state()["active_version"] == version
        assert service.people(owner).total == 1
        assert str(service.store.linked_person(account["id"])["id"]) == manual["id"]  # type: ignore[index]
        with service.store.connection() as db:
            assert not db.execute("SELECT 1 FROM directory_external_binding").fetchone()
            assert not db.execute(
                "SELECT 1 FROM directory_change_audit WHERE action='account_auto_linked'",
            ).fetchone()
    finally:
        auth.close()


def test_unchanged_reviewed_person_is_linked_to_a_preexisting_verified_account(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    first = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "initial")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, first)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    auth = AuthStore(directory_database)
    try:
        account = auth.upsert_entra_user("existing-login@example.com", "Verified")
        with service.store.connection() as db:
            db.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""",
                (TENANT, USER, account["id"]),
            )
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "existing-ignored")
        preview = worker.run_once(worker_id="test")
        assert preview is not None and preview["summary"]["ignored"] == 1
        assert service.store.linked_person(account["id"]) is None
        approve(connections, owner, service, job)
        worker.run_once(worker_id="test")
        linked = service.people(owner).items[0]
        assert linked["id"] == person["id"]
        assert linked["app_user_id"] == str(account["id"])
        assert linked["governance_user_id"] == person["governance_user_id"]
        assert linked["menu_permission_groups"] == person["menu_permission_groups"]
    finally:
        auth.close()


def test_reviewed_sync_automatically_links_three_hundred_existing_employees(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    identities = [uuid4() for _ in range(300)]
    accounts = [uuid4() for _ in identities]
    graph.users = [{
        **graph.users[0], "id": str(identity), "displayName": f"Employee {index}",
        "mail": f"employee-{index}@example.com",
        "userPrincipalName": f"employee-{index}@example.com",
    } for index, identity in enumerate(identities)]
    with service.store.connection() as db, db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO app_user(id,email) VALUES (%s,%s)",
            [(account, f"login-{index}@example.com") for index, account in enumerate(accounts)],
        )
        cursor.executemany(
            """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
               VALUES ('public',%s,%s,%s)""",
            [(TENANT, identity, account)
             for identity, account in zip(identities, accounts, strict=True)],
        )
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "three-hundred")
    for index in range(10):
        preview = worker.run_once(worker_id=f"batch-{index}")
        assert preview is not None
        with service.store.connection() as db:
            assert not db.execute("SELECT 1 FROM directory_account_link").fetchone()
        if preview["status"] == "awaiting_review":
            break
    assert preview is not None and preview["status"] == "awaiting_review", preview
    assert preview is not None and preview["summary"]["create"] == 300
    with service.store.connection() as db:
        assert not db.execute("SELECT 1 FROM directory_account_link").fetchone()
    approve(connections, owner, service, job)
    version = service.store.state()["active_version"]
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
    assert service.store.state()["active_version"] == version + 1
    with service.store.connection() as db:
        assert db.execute(
            "SELECT count(*) AS n FROM directory_account_link",
        ).fetchone() == {"n": 300}
        assert db.execute(
            "SELECT count(*) AS n FROM directory_change_audit WHERE action='account_auto_linked'",
        ).fetchone() == {"n": 300}
        assert db.execute(
            "SELECT count(*) AS n FROM app_user WHERE role='member' AND enabled",
        ).fetchone() == {"n": 300}
        assert not db.execute("SELECT 1 FROM token_budget").fetchone()
        assert not db.execute("SELECT 1 FROM user_model_access").fetchone()


@pytest.mark.parametrize("department_count", [1, 2])
def test_explicit_department_mapping_keeps_cross_department_team_membership(
    directory: tuple[DirectoryService, DirectoryPrincipal], department_count: int,
) -> None:
    service, owner = directory
    connections, worker, _, saved, primary_department = setup_sync(service, owner)
    other = service.create_unit(owner, saved["organization_id"], UnitWrite(
        code="cross-team-host", name="Other department", kind="department",
    ))
    team = service.create_unit(owner, saved["organization_id"], UnitWrite(
        code="cross-team", name="Cross department team", kind="team", parent_unit_id=other["id"],
    ))
    mappings = [
        GroupMapping(group_id=GROUP, unit_id=primary_department),
        GroupMapping(group_id=UUID(int=3), unit_id=team["id"]),
    ]
    if department_count == 2:
        mappings.append(GroupMapping(group_id=UUID(int=2), unit_id=other["id"]))
    saved = connections.set_mappings(owner, UUID(saved["id"]), GroupMappingsWrite(
        expected_revision=saved["revision"], items=mappings,
    ))
    connections.validate(owner, UUID(saved["id"]))
    saved = connections.update(owner, UUID(saved["id"]), ConnectionWrite(
        name=saved["name"], organization_id=saved["organization_id"], tenant_id=TENANT,
        expected_revision=saved["revision"], enabled=True,
    ))
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "cross-department-team")
    preview = worker.run_once(worker_id="test")
    assert preview is not None and preview["status"] == "awaiting_review"
    assert service.people(owner).total == 0
    if department_count == 2:
        assert preview["summary"]["conflicts"] == 1
        changes = connections.changes(owner, UUID(job["id"]), offset=0, limit=50)
        assert changes["items"][0]["conflict_code"] == (
            "multiple_primary_departments"
        )
        return
    assert preview["summary"]["create"] == 1 and preview["summary"]["conflicts"] == 0
    approve(connections, owner, service, job)
    applied = worker.run_once(worker_id="test")
    assert applied is not None and applied["status"] == "succeeded"
    person = service.people(owner).items[0]
    assert person["department_id"] == primary_department
    assert person["team_ids"] == [team["id"]]


def test_missing_requires_explicit_approval_and_does_not_delete_history(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "first")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    original = service.people(owner).items[0]
    graph.users = []
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "missing")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["missing"] == 1
    with pytest.raises(DirectoryError, match="missing-member"):
        approve(connections, owner, service, job)
    with pytest.raises(DirectoryError, match="large membership"):
        approve(connections, owner, service, job, approve_missing=True)
    approve(connections, owner, service, job, approve_missing=True, approve_mass_changes=True)
    worker.run_once(worker_id="test")
    assert service.people(owner).total == 1
    assert service.people(owner).items[0]["source_disabled"]
    assert service.store.catalog().users == []
    assert (
        service.store.catalog(include_inactive=True).users[0].id == original["governance_user_id"]
    )


@pytest.mark.parametrize(
    ("department_names", "local_department_change", "empty_directory"),
    [
        (("Finance",), None, False),
        (("Finance", "Finance", "Engineering"), None, False),
        (("Finance", None, ""), None, False),
        (("One",), None, False),
        (("Finance",), "duplicate", False),
        (("Finance",), "rename", False),
        (("Finance", "Finance", "Engineering", None), None, True),
    ],
)
def test_all_users_sync_uses_entra_departments_without_a_manual_default(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    department_names: tuple[str | None, ...],
    local_department_change: str | None,
    empty_directory: bool,
) -> None:
    service, owner = directory
    if empty_directory:
        organization = service.create_organization(
            owner, OrganizationWrite(code="first-sync", name="First Entra sync"),
        )
    else:
        organization, _, _ = hierarchy(service, owner)
    original_units = service.units(owner, organization["id"])
    if empty_directory:
        assert original_units == []
    graph = Graph()
    profile = graph.users[0]
    graph.users = [
        {
            **profile,
            "id": str(UUID(int=USER.int + index)),
            "displayName": f"Member {index + 1}",
            "mail": f"member-{index + 1}@example.com",
            "userPrincipalName": f"member-{index + 1}@example.com",
            "department": department_name,
        }
        for index, department_name in enumerate(department_names)
    ]
    factory = lambda _: cast(GraphDirectoryClient, graph)  # noqa: E731
    connections = DirectoryConnectionService(service, factory, sync_enabled=True)
    saved = connections.create(
        owner,
        ConnectionWrite(
            name="Entra departments",
            organization_id=organization["id"],
            tenant_id=TENANT,
            scope="all_users",
        ),
        None,
    )
    connections.validate(owner, UUID(saved["id"]))
    saved = connections.update(
        owner,
        UUID(saved["id"]),
        ConnectionWrite(
            name=saved["name"],
            organization_id=organization["id"],
            tenant_id=TENANT,
            scope="all_users",
            expected_revision=saved["revision"],
            enabled=True,
        ),
    )
    worker = DirectorySyncWorker(service.store, factory, CredentialCipher(Fernet.generate_key()))
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "entra-departments")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["status"] == "awaiting_review"
    assert preview["summary"]["create"] == len(department_names)
    assert service.units(owner, organization["id"]) == original_units
    assert service.people(owner).total == 0
    changes = connections.changes(owner, UUID(job["id"]), offset=0, limit=10)
    assert {row["payload"].get("department_name") for row in changes["items"]} == {
        department_name or None for department_name in department_names
    }
    approve(connections, owner, service, job)
    applied = worker.run_once(worker_id="test")
    assert applied and applied["status"] == "succeeded"
    synced_units = service.units(owner, organization["id"])
    people = service.people(owner).items
    source_departments = {name for name in department_names if name}
    new_departments = source_departments - {unit["name"] for unit in original_units}
    assert len(synced_units) == len(original_units) + len(new_departments)
    for source_profile in graph.users:
        person = next(row for row in people if row["contact_email"] == source_profile["mail"])
        assert person["organization_id"] == organization["id"]
        if source_profile["department"]:
            department = next(
                unit for unit in synced_units if unit["id"] == person["department_id"]
            )
            assert department["name"] == source_profile["department"]
        else:
            assert person["department_id"] is None
            assert person["department_name"] is None
        assert person["display_name"] == source_profile["displayName"]
        assert person["externally_managed"]
    with service.store.connection() as database:
        audits = database.execute(
            """SELECT entity_id,job_id FROM directory_change_audit
               WHERE entity_type='unit' AND source='entra'"""
        ).fetchall()
    assert len(audits) == len(new_departments)
    assert all(str(row["job_id"]) == job["id"] for row in audits)
    noop = connections.create_job(
        owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "entra-departments-noop"
    )
    noop_preview = worker.run_once(worker_id="test")
    assert noop_preview and noop_preview["summary"]["ignored"] == len(department_names)
    approve(connections, owner, service, noop)
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
    assert service.units(owner, organization["id"]) == synced_units
    assert service.people(owner).items == people
    if local_department_change is not None:
        finance = next(unit for unit in synced_units if unit["name"] == "Finance")
        if local_department_change == "duplicate":
            service.create_unit(
                owner,
                organization["id"],
                UnitWrite(code="duplicate-finance", name="Finance", kind="department"),
            )
        else:
            service.update_unit(
                owner,
                finance["id"],
                UnitWrite(
                    code=finance["code"],
                    name="Renamed locally",
                    kind="department",
                    expected_revision=finance["revision"],
                ),
            )
        before_preview = service.units(owner, organization["id"])
        people_before_preview = service.people(owner).items
        graph.users.append({
            **graph.users[0],
            "id": str(UUID(int=USER.int + 10)),
            "mail": "new-member@example.com",
            "userPrincipalName": "new-member@example.com",
        })
        connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "changed-department"
        )
        changed_preview = worker.run_once(worker_id="test")
        assert changed_preview and changed_preview["summary"]["conflicts"] == 2
        assert changed_preview["summary"]["create"] == 0
        assert service.units(owner, organization["id"]) == before_preview
        assert service.people(owner).items == people_before_preview


@pytest.mark.parametrize(
    ("source_department", "expected_conflict"),
    [
        (123, "source_department_invalid"),
        ("Finance\nTeam", "source_department_invalid"),
        ("x" * 161, "source_department_invalid"),
    ],
)
def test_all_users_sync_does_not_invent_invalid_source_departments(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    source_department: str | int,
    expected_conflict: str,
) -> None:
    service, owner = directory
    _, worker, graph, saved, department_id = setup_sync(service, owner)
    profile = {**graph.users[0], "department": source_department}
    value = {"profile": profile, "unit_ids": [department_id]}
    with service.store.connection() as database:
        decision, conflict = worker._decision(
            database,
            {**saved, "scope": "all_users", "default_department_id": None},
            {},
            str(USER),
            value,
        )
    assert decision == "conflict"
    assert conflict == expected_conflict
    assert "department_id" not in value
    assert service.people(owner).total == 0


def test_failure_stale_preview_and_manual_disabled_are_fail_closed(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "first")
    graph.error = DirectoryError("graph_permission_denied", "Missing consent", 403)
    assert worker.run_once(worker_id="test")["status"] == "failed"  # type: ignore[index]
    assert service.people(owner).total == 0
    graph.error = None
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "second")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    service.set_status(
        owner,
        UUID(person["id"]),
        PersonStatusWrite(
            expected_revision=person["revision"],
            status="inactive",
        ),
    )
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "third")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    assert service.people(owner).items[0]["manual_disabled"]
    assert service.store.catalog().users == []
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "stale")
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    service.set_status(
        owner,
        UUID(person["id"]),
        PersonStatusWrite(
            expected_revision=person["revision"],
            status="active",
        ),
    )
    with pytest.raises(DirectoryError, match="new preview"):
        approve(connections, owner, service, job)
    connections.cancel(owner, UUID(job["id"]))


def test_email_collision_never_automatically_links_existing_person(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, _, saved, department = setup_sync(service, owner)
    service.create_person(
        owner,
        PersonCreate(
            display_name="Manual person",
            governance_user_id="example@example.com",
            department_id=department,
        ),
    )
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "collision")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["conflicts"] == 1
    changes = connections.changes(owner, UUID(job["id"]), offset=0, limit=10)
    assert changes["items"][0]["conflict_code"] == "explicit_person_binding_required"
    with pytest.raises(DirectoryError, match="conflicts"):
        approve(connections, owner, service, job)
    with service.store.connection() as db:
        assert not db.execute("SELECT 1 FROM directory_external_binding").fetchone()


def test_unvalidated_connection_remains_unvalidated_after_label_edit(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    organization, _, _ = hierarchy(service, owner)
    connections = DirectoryConnectionService(
        service,
        lambda _: cast(GraphDirectoryClient, Graph()),
        sync_enabled=True,
    )
    saved = connections.create(
        owner,
        ConnectionWrite(
            name="Original",
            organization_id=organization["id"],
            tenant_id=TENANT,
        ),
        None,
    )
    edited = connections.update(
        owner,
        UUID(saved["id"]),
        ConnectionWrite(
            name="Renamed",
            organization_id=organization["id"],
            tenant_id=TENANT,
            expected_revision=saved["revision"],
        ),
    )
    assert edited["validated_revision"] is None
    with pytest.raises(DirectoryError, match="Validate"):
        connections.update(
            owner,
            UUID(saved["id"]),
            ConnectionWrite(
                name="Renamed",
                organization_id=organization["id"],
                tenant_id=TENANT,
                expected_revision=edited["revision"],
                enabled=True,
            ),
        )


def test_expired_lease_reclaims_job_and_scheduler_deduplicates(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    _, worker, _, _, _ = setup_sync(service, owner)
    assert worker.enqueue_due() == 1
    assert worker.enqueue_due() == 0
    claim = worker._claim("first")
    assert claim and worker._claim("second") is None
    with service.store.connection() as db:
        db.execute(
            "UPDATE directory_sync_job SET lease_expires_at=now()-interval '1 minute' WHERE id=%s",
            (claim["id"],),
        )
    reclaimed = worker._claim("second")
    assert reclaimed and reclaimed["id"] == claim["id"]
    with pytest.raises(DirectoryError, match="lease"):
        worker._renew(claim["id"], "first")
    assert worker._read_segment(reclaimed, "second")
    worker._analyze_segment(reclaimed, "second")
    assert worker.run_once(worker_id=str(uuid4())) is None


def test_unchanged_sync_keeps_person_revision(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "first")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    original = service.people(owner).items[0]
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "noop")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["ignored"] == 1
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    assert service.people(owner).items[0]["revision"] == original["revision"]


def test_sync_approval_expiry_and_owner_revocation_do_not_apply_changes(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "expired")
    worker.run_once(worker_id="test")
    with service.store.connection() as connection:
        connection.execute(
            """UPDATE directory_sync_job SET preview_expires_at=now()-interval '1 minute'
               WHERE id=%s""",
            (UUID(job["id"]),),
        )
    with pytest.raises(DirectoryError, match="expired"):
        approve(connections, owner, service, job)
    connections.cancel(owner, UUID(job["id"]))
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "revoked")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    with service.store.connection() as connection:
        connection.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (owner.account_id,))
    result = worker.run_once(worker_id="test")
    assert (
        result and result["status"] == "failed" and result["error_code"] == "sync_approval_revoked"
    )
    assert service.people(owner).total == 0


def test_large_snapshot_read_and_analysis_resume_without_early_directory_mutation(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    graph.users = [
        {
            "id": str(UUID(int=1000 + index)),
            "displayName": f"Person {index}",
            "mail": f"person-{index}@example.com",
            "userPrincipalName": f"person-{index}@example.com",
            "accountEnabled": True,
            "userType": "Member",
            "jobTitle": "",
        }
        for index in range(240)
    ]
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "large")
    phases = []
    for index in range(10):
        result = worker.run_once(worker_id=f"worker-{index}")
        assert result is not None
        phases.append(result["status"])
        assert service.people(owner).total == 0
        public = connections.job(owner, UUID(job["id"]))
        assert "read_progress_ciphertext" not in public
        assert "checkpoint_ciphertext" not in public
        if result["status"] == "awaiting_review":
            break
    assert len(phases) > 2 and phases[-1] == "awaiting_review"
    assert result is not None
    assert result["summary"]["create"] == 240
    with service.store.connection() as connection:
        rows = connection.execute(
            "SELECT count(*) AS n FROM directory_sync_source WHERE job_id=%s",
            (UUID(job["id"]),),
        ).fetchone()
        assert rows and rows["n"] == 240
        assert not connection.execute("SELECT 1 FROM directory_sync_checkpoint").fetchone()
    approve(connections, owner, service, job)
    applied = worker.run_once(worker_id="applier")
    assert applied and applied["status"] == "succeeded", applied
    assert service.people(owner).total == 240


def test_apply_failure_rolls_back_people_audit_memberships_and_checkpoint(
    directory: tuple[DirectoryService, DirectoryPrincipal],
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "apply-failure")
    preview = worker.run_once(worker_id="reader")
    assert preview and preview["status"] == "awaiting_review"
    approve(connections, owner, service, job)
    with service.store.connection() as db:
        before = db.execute("SELECT count(*) AS n FROM directory_change_audit").fetchone()
        version = db.execute("SELECT active_version FROM directory_control_state").fetchone()
        db.execute(
            """CREATE FUNCTION reject_sync_audit() RETURNS trigger LANGUAGE plpgsql AS $$
               BEGIN
                 IF NEW.action='sync_create' THEN RAISE EXCEPTION 'injected audit failure'; END IF;
                 RETURN NEW;
               END $$;
               CREATE TRIGGER reject_sync_audit BEFORE INSERT ON directory_change_audit
                 FOR EACH ROW EXECUTE FUNCTION reject_sync_audit()"""
        )
    with pytest.raises(psycopg.errors.RaiseException, match="injected audit failure"):
        worker.run_once(worker_id="applier")
    with service.store.connection() as db:
        assert db.execute("SELECT count(*) AS n FROM directory_change_audit").fetchone() == before
        assert (
            db.execute("SELECT active_version FROM directory_control_state").fetchone() == version
        )
        for table in (
            "directory_person",
            "directory_membership",
            "directory_external_binding",
            "directory_sync_checkpoint",
        ):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
        failed = db.execute(
            "SELECT status,error_code FROM directory_sync_job WHERE id=%s",
            (UUID(job["id"]),),
        ).fetchone()
        assert failed and failed["status"] == "failed"
        assert failed["error_code"] == "sync_execution_failed"
