from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet

from tests.backend.governance.test_directory_projection import MemoryIdentityWriter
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
    AdministratorsWrite,
    ConnectionWrite,
    DirectoryError,
    DirectoryPrincipal,
    ExternalBindingWrite,
    GroupMapping,
    GroupMappingsWrite,
    OrganizationWrite,
    PersonCreate,
    PersonStatusWrite,
    SyncApplyWrite,
    SyncJobWrite,
    TeamsWrite,
    UnitWrite,
)
from turnstile_core.integrations.entra_directory import GraphDirectoryClient
from turnstile_core.persistence.auth_store import AuthStore
from turnstile_core.security import CredentialCipher
from turnstile_core.services.directory_connections import DirectoryConnectionService
from turnstile_core.services.directory_projection import DirectoryProjectionWorker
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
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "account-conflict")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, job)
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO directory_account_link(person_id,app_user_id,verified_by)
                   VALUES (%s,%s,'concurrent-review')""", (manual["id"], account["id"]),
            )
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


def test_skipped_bound_conflict_applies_source_disablement_and_revokes_access(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, department = setup_sync(service, owner)
    person = service.create_person(owner, PersonCreate(
        governance_user_id="example@example.com", display_name="Manual person",
        department_id=department,
    ))
    auth = AuthStore(directory_database)
    try:
        auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="microsoft-login@example.com", display_name="Microsoft employee",
        )
        binding = connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(), "skip-disabled-binding",
        )
        worker.run_once(worker_id="test")
        connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
            person_id=UUID(person["id"]), job_id=UUID(binding["id"]),
            expected_revision=person["revision"],
        ))
        person = next(row for row in service.people(owner).items if row["id"] == person["id"])
        account = auth.create_password_user(
            "linked-manager@example.com", "Linked manager", "manager-password-hash",
        )
        person = service.link_account(owner, UUID(person["id"]), AccountLinkWrite(
            expected_revision=person["revision"], app_user_id=account["id"],
        ))
        unit = next(row for row in service.units(owner, saved["organization_id"])
                    if row["id"] == department)
        service.set_menu_administrators(owner, "department", department, AdministratorsWrite(
            expected_revision=unit["revision"], account_ids=[account["id"]],
        ))
        principal = service.store.principal(account["id"], account["email"], "member")
        assert principal.menu_administrator_scopes
        assert person["governance_user_id"] in {row.id for row in service.store.catalog().users}
        with service.store.connection() as database:
            original_binding = database.execute(
                """SELECT person_id,source_fields,last_seen_at FROM directory_external_binding
                   WHERE connection_id=%s AND object_id=%s""", (saved["id"], USER),
            ).fetchone()
        graph.users[0]["accountEnabled"] = False
        other = connections.create(owner, ConnectionWrite(
            name="Other directory", organization_id=saved["organization_id"], tenant_id=TENANT,
            scope="all_users",
        ), None)
        connections.validate(owner, UUID(other["id"]))
        connections.update(owner, UUID(other["id"]), ConnectionWrite(
            name=other["name"], organization_id=saved["organization_id"], tenant_id=TENANT,
            scope="all_users", expected_revision=other["revision"], enabled=True,
        ))
        foreign = connections.create_job(owner, UUID(other["id"]), SyncJobWrite(), "skip-foreign")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, foreign)
        assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
        graph.users.append({
            **graph.users[0], "id": str(uuid4()), "mail": "new-employee@example.com",
            "accountEnabled": True,
        })
        for key, changed in (("disable", True), ("unchanged", False)):
            job = connections.create_job(
                owner, UUID(saved["id"]), SyncJobWrite(), f"skip-disabled-{key}",
            )
            preview = worker.run_once(worker_id="test")
            assert preview and preview["summary"]["skipped_conflicts"] == 1
            approve(connections, owner, service, job)
            applied = worker.run_once(worker_id="test")
            assert applied and applied["status"] == "succeeded"
            people = {row["governance_user_id"]: row for row in service.people(owner).items}
            assert people[person["governance_user_id"]]["source_disabled"]
            assert "new-employee@example.com" in people
            principal = service.store.principal(account["id"], account["email"], "member")
            assert principal.menu_administrator_scopes == ()
            assert not principal.department_ids
            assert person["governance_user_id"] not in {
                row.id for row in service.store.catalog().users
            }
            with service.store.connection() as database:
                assert database.execute(
                    """SELECT person_id,source_fields,last_seen_at FROM directory_external_binding
                       WHERE connection_id=%s AND object_id=%s""", (saved["id"], USER),
                ).fetchone() == original_binding
                audits = database.execute(
                    """SELECT entity_id,department_id,before_value,after_value
                       FROM directory_change_audit WHERE job_id=%s AND source='entra'
                         AND action<>'sync_succeeded'""",
                    (job["id"],),
                ).fetchall()
                if changed:
                    audits = [row for row in audits if row["entity_id"] == person["id"]]
                    assert len(audits) == 1
                    assert audits[0]["department_id"] == department
                    assert audits[0]["before_value"]["source_disabled"] is False
                    assert audits[0]["after_value"]["source_disabled"] is True
                else:
                    assert audits == []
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


def test_owner_login_does_not_block_sync_when_its_person_uses_another_account(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    graph.users.append({
        **graph.users[0], "id": str(uuid4()), "mail": "leaver@example.com",
    })
    auth = AuthStore(directory_database)
    try:
        login = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="console-owner@example.com", display_name="Console Owner",
        )
        promoted = auth.create_password_user(
            "console-owner@example.com", "Console Owner", "owner-password-hash", "owner",
        )
        assert promoted["id"] == login["id"]
        initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "owner-first")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, initial)
        worker.run_once(worker_id="test")
        person = next(row for row in service.people(owner).items if (
            row["governance_user_id"] == "example@example.com"
        ))
        linked_account = auth.create_password_user(
            "linked@example.com", "Linked account", "linked-password-hash",
        )
        service.link_account(owner, UUID(person["id"]), AccountLinkWrite(
            expected_revision=person["revision"], app_user_id=linked_account["id"],
        ))
        graph.users[1]["accountEnabled"] = False
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "owner-disable")
        preview = worker.run_once(worker_id="test")
        assert preview and preview["summary"]["conflicts"] == 0
        approve(connections, owner, service, job)
        applied = worker.run_once(worker_id="test")
        assert applied and applied["status"] == "succeeded"
        people = {row["governance_user_id"]: row for row in service.people(owner).items}
        assert people["leaver@example.com"]["source_disabled"]
        assert people["example@example.com"]["app_user_id"] == str(linked_account["id"])
        with service.store.connection() as database:
            assert database.execute(
                "SELECT app_user_id FROM app_user_external_identity WHERE object_id=%s", (USER,),
            ).fetchone() == {"app_user_id": login["id"]}
            assert database.execute(
                "SELECT role,password_hash FROM app_user WHERE id=%s", (login["id"],),
            ).fetchone() == {"role": "owner", "password_hash": "owner-password-hash"}
    finally:
        auth.close()


@pytest.mark.parametrize("account_role", ["member", "owner"])
def test_login_conflict_can_rebind_source_to_its_existing_account_person(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
    account_role: Literal["member", "owner"],
) -> None:
    service, owner = directory
    connections, worker, graph, saved, department = setup_sync(service, owner)
    graph.users.append({
        **graph.users[0], "id": str(uuid4()), "mail": "leaver@example.com",
    })
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "identity-first")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    original = next(row for row in service.people(owner).items if (
        row["governance_user_id"] == "example@example.com"
    ))
    manual = service.create_person(owner, PersonCreate(
        governance_user_id="manual@example.com", display_name="Manual",
        department_id=department,
    ))
    auth = AuthStore(directory_database)
    try:
        account = auth.create_password_user(
            "existing-console@example.com", "Existing console", "existing-hash", account_role,
        )
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""", (TENANT, USER, account["id"]),
            )
        original = service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
            expected_revision=original["revision"], status="inactive",
        ))
        manual = service.link_account(owner, UUID(manual["id"]), AccountLinkWrite(
            expected_revision=manual["revision"], app_user_id=account["id"],
        ))
        now = datetime.now(UTC)
        assert auth.create_session(
            account["id"], "a" * 64, "entra", now, now + timedelta(hours=1),
        )
        graph.users[1]["accountEnabled"] = False
        conflict = connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(), "identity-conflict",
        )
        preview = worker.run_once(worker_id="test")
        assert preview and preview["summary"]["conflicts"] == 1
        changes = connections.changes(owner, UUID(conflict["id"]), offset=0, limit=10)
        assert next(row for row in changes["items"] if row["object_id"] == str(USER))[
            "conflict_code"
        ] == "login_identity_conflict"
        assert preview["summary"]["blocking_conflicts"] == 0
        assert preview["summary"]["skipped_conflicts"] == 1
        with pytest.raises(DirectoryError) as wrong_person:
            connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
                person_id=UUID(original["id"]), job_id=UUID(conflict["id"]),
                expected_revision=original["revision"],
            ))
        assert wrong_person.value.code == "login_identity_conflict"
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO token_budget(period_start,scope_type,scope_id,parent_scope_id,
                     token_limit,updated_by)
                   SELECT month,'user',person,%s,100,'test'
                   FROM unnest(ARRAY[date_trunc('month',now())::date,
                     (date_trunc('month',now())+interval '1 month')::date]) month
                   CROSS JOIN unnest(ARRAY[%s,%s]) person""",
                (department, original["governance_user_id"], manual["governance_user_id"]),
            )
            budgets = database.execute(
                "SELECT * FROM token_budget ORDER BY period_start,scope_id",
            ).fetchall()
        connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
            person_id=UUID(manual["id"]), job_id=UUID(conflict["id"]),
            expected_revision=manual["revision"],
        ))
        fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "identity-fixed")
        preview = worker.run_once(worker_id="test")
        assert preview and preview["summary"]["conflicts"] == 0
        approve(connections, owner, service, fresh)
        applied = worker.run_once(worker_id="test")
        assert applied and applied["status"] == "succeeded"
        people = {row["governance_user_id"]: row for row in service.people(owner).items}
        assert people["leaver@example.com"]["source_disabled"]
        assert people["example@example.com"]["id"] == original["id"]
        assert people["manual@example.com"]["app_user_id"] == str(account["id"])
        assert auth.session_owner("a" * 64) is not None
        with service.store.connection() as database:
            assert database.execute(
                "SELECT * FROM token_budget ORDER BY period_start,scope_id",
            ).fetchall() == budgets
            assert database.execute(
                "SELECT app_user_id FROM app_user_external_identity WHERE object_id=%s", (USER,),
            ).fetchone() == {"app_user_id": account["id"]}
            assert database.execute(
                "SELECT person_id FROM directory_external_binding WHERE object_id=%s", (USER,),
            ).fetchone() == {"person_id": UUID(manual["id"])}
            assert database.execute(
                "SELECT role,password_hash,enabled FROM app_user WHERE id=%s", (account["id"],),
            ).fetchone() == {
                "role": account_role, "password_hash": "existing-hash", "enabled": True,
            }
            audit = database.execute(
                """SELECT department_id,before_value,after_value FROM directory_change_audit
                   WHERE action='external_identity_reassigned'""",
            ).fetchone()
            assert audit and audit["department_id"] is None
            assert audit["before_value"]["person_id"] == original["id"]
            assert audit["after_value"]["person_id"] == manual["id"]
        writer = MemoryIdentityWriter()
        projected = DirectoryProjectionWorker(service.store, writer).run_once(worker_id="test")
        assert projected and projected["status"] == "completed"
        assert next(row for row in writer.items if row.object_id == USER).governance_user_id == (
            manual["governance_user_id"]
        )
    finally:
        auth.close()


@pytest.mark.parametrize("source_disabled", [False, True])
def test_source_reassignment_requires_retirement_and_closes_only_source_teams(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
    source_disabled: bool,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, department = setup_sync(service, owner)
    team = service.create_unit(owner, saved["organization_id"], UnitWrite(
        kind="team", code="source-team", name="Source team", parent_unit_id=department,
    ))
    saved = connections.set_mappings(owner, UUID(saved["id"]), GroupMappingsWrite(
        expected_revision=saved["revision"],
        items=[GroupMapping(group_id=GROUP, unit_id=department),
               GroupMapping(group_id=uuid4(), unit_id=team["id"])],
    ))
    connections.validate(owner, UUID(saved["id"]))
    saved = connections.update(owner, UUID(saved["id"]), ConnectionWrite(
        name=saved["name"], organization_id=saved["organization_id"],
        tenant_id=TENANT, expected_revision=saved["revision"], enabled=True,
    ))
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "retire-initial")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    original = service.people(owner).items[0]
    canonical = service.create_person(owner, PersonCreate(
        governance_user_id="canonical@example.com", display_name="Canonical",
        department_id=department,
    ))
    auth = AuthStore(directory_database)
    try:
        old_account = auth.create_password_user("former-login@example.com", "Former", "old-hash")
        login = auth.create_password_user("source-login@example.com", "Source", "new-hash")
        original = service.link_account(owner, UUID(original["id"]), AccountLinkWrite(
            expected_revision=original["revision"], app_user_id=old_account["id"],
        ))
        manual_team = service.create_unit(owner, saved["organization_id"], UnitWrite(
            kind="team", code="manual-team", name="Manual team", parent_unit_id=department,
        ))
        original = service.set_teams(owner, UUID(original["id"]), TeamsWrite(
            expected_revision=original["revision"], team_ids=[manual_team["id"]],
        ))
        for unit in (next(row for row in service.units(owner, saved["organization_id"])
                          if row["id"] == department), team):
            service.set_menu_administrators(owner, unit["kind"], unit["id"], AdministratorsWrite(
                expected_revision=unit["revision"], account_ids=[old_account["id"]],
            ))
        if source_disabled:
            graph.users[0]["accountEnabled"] = False
            disabled = connections.create_job(
                owner, UUID(saved["id"]), SyncJobWrite(), "retire-disabled",
            )
            worker.run_once(worker_id="test")
            approve(connections, owner, service, disabled)
            worker.run_once(worker_id="test")
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""", (TENANT, USER, login["id"]),
            )
        original = next(row for row in service.people(owner).items if row["id"] == original["id"])
        original = service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
            expected_revision=original["revision"], status="inactive", disable_account=False,
        ))
        canonical = service.link_account(owner, UUID(canonical["id"]), AccountLinkWrite(
            expected_revision=canonical["revision"], app_user_id=login["id"],
        ))
        original = service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
            expected_revision=original["revision"], status="active",
        ))
        conflict = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "retire-check")
        worker.run_once(worker_id="test")
        current = next(row for row in service.people(owner).items if row["id"] == canonical["id"])
        version = service.store.state()["active_version"]
        with pytest.raises(DirectoryError) as denied:
            connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
                person_id=UUID(canonical["id"]), job_id=UUID(conflict["id"]),
                expected_revision=current["revision"],
            ))
        assert denied.value.code == "source_person_retirement_required"
        assert service.store.state()["active_version"] == version
        connections.cancel(owner, UUID(conflict["id"]))
        original = next(row for row in service.people(owner).items if row["id"] == original["id"])
        retired = service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
            expected_revision=original["revision"], status="inactive", disable_account=False,
        ))
        reviewed = connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(), "retire-reviewed",
        )
        worker.run_once(worker_id="test")
        connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
            person_id=UUID(canonical["id"]), job_id=UUID(reviewed["id"]),
            expected_revision=current["revision"],
        ))
        graph.users = []
        missing = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "retire-missing")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, missing,
                approve_missing=True, approve_mass_changes=True)
        assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
        old = next(row for row in service.people(owner).items if row["id"] == original["id"])
        assert old["status"] == retired["status"] and old["manual_disabled"]
        assert team["id"] not in old["source_team_ids"]
        assert old["manual_team_ids"] == [manual_team["id"]]
        principal = service.store.principal(old_account["id"], old_account["email"], "member")
        assert principal.menu_administrator_scopes == ()
        assert not principal.department_ids
        assert original["governance_user_id"] not in {
            row.id for row in service.store.catalog().users
        }
        with service.store.connection() as database:
            assert database.execute(
                """SELECT enabled,password_hash FROM app_user WHERE id=%s""",
                (old_account["id"],),
            ).fetchone() == {"enabled": True, "password_hash": "old-hash"}
            assert database.execute(
                """SELECT unit_id FROM directory_membership WHERE person_id=%s
                   AND membership_kind='primary_department' AND valid_to IS NULL""",
                (original["id"],),
            ).fetchone() == {"unit_id": department}
    finally:
        auth.close()


@pytest.mark.parametrize("kind", [
    "cross_org_member", "cross_org_owner", "active_identity", "previous_login",
])
def test_identity_conflicts_skip_only_the_object_while_creating_and_disabling_others(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str, kind: str,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, department = setup_sync(service, owner)
    profile = graph.users[0]
    leaver = {**profile, "id": str(uuid4()), "mail": "leaver@example.com"}
    graph.users = [leaver] if kind in {"cross_org_member", "previous_login"} else [profile, leaver]
    if kind == "active_identity":
        graph.users.append({**profile, "id": str(uuid4()), "mail": "other-object@example.com"})
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "skip-initial")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    auth = AuthStore(directory_database)
    try:
        login = auth.create_password_user(
            "conflicting-login@example.com", "Conflicting login", "test-hash",
            "owner" if kind in {"cross_org_owner", "active_identity"} else "member",
        )
        identity = uuid4() if kind == "previous_login" else USER
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""", (TENANT, identity, login["id"]),
            )
        if kind.startswith("cross_org"):
            organization = service.create_organization(
                owner, OrganizationWrite(code="other-org", name="Other organization"),
            )
            destination = service.create_unit(owner, organization["id"], UnitWrite(
                kind="department", code="other", name="Other department",
            ))["id"]
        else:
            destination = department
        if kind == "active_identity":
            canonical = next(row for row in service.people(owner).items if (
                row["governance_user_id"] == "other-object@example.com"
            ))
        else:
            canonical = service.create_person(owner, PersonCreate(
                governance_user_id=str(profile["mail"]) if kind == "previous_login"
                else "canonical@example.com", display_name="Canonical",
                department_id=destination,
            ))
        if kind in {"cross_org_member", "previous_login"}:
            canonical = service.link_account(owner, UUID(canonical["id"]), AccountLinkWrite(
                expected_revision=canonical["revision"], app_user_id=login["id"],
            ))
        else:
            # These conflicting links represent historical data from before the upgrade.
            with service.store.connection() as database:
                database.execute(
                    """INSERT INTO directory_account_link(person_id,app_user_id,verified_by)
                       VALUES (%s,%s,%s)""", (canonical["id"], login["id"], owner.email),
                )
        if kind == "previous_login":
            graph.users = [profile, leaver]
            rehire = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "skip-rehire")
            worker.run_once(worker_id="test")
            connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
                person_id=UUID(canonical["id"]), job_id=UUID(rehire["id"]),
                expected_revision=canonical["revision"], bind_login_identity=True,
            ))
            fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "skip-bound")
            worker.run_once(worker_id="test")
            approve(connections, owner, service, fresh)
            worker.run_once(worker_id="test")
            graph.users.append({**profile, "id": str(identity), "mail": "old-object@example.com"})
        else:
            graph.users = [profile, *[row for row in graph.users if row["id"] != str(USER)]]
        graph.users = [row for row in graph.users if row["id"] != leaver["id"]]
        graph.users.append({**profile, "id": str(uuid4()), "mail": "new-employee@example.com"})
        with service.store.connection() as database:
            identities = database.execute(
                "SELECT * FROM app_user_external_identity ORDER BY object_id",
            ).fetchall()
            bindings = database.execute(
                "SELECT object_id,person_id FROM directory_external_binding ORDER BY object_id",
            ).fetchall()
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "skip-conflict")
        preview = worker.run_once(worker_id="test")
        assert preview and preview["summary"]["conflicts"] >= 1
        assert preview["summary"]["blocking_conflicts"] == 0
        assert preview["summary"]["skipped_conflicts"] == preview["summary"]["conflicts"]
        approve(connections, owner, service, job, approve_missing=True, approve_mass_changes=True)
        applied = worker.run_once(worker_id="test")
        assert applied and applied["status"] == "succeeded"
        people = {row["governance_user_id"]: row for row in service.people(owner).items}
        assert people["leaver@example.com"]["source_disabled"]
        assert "new-employee@example.com" in people
        assert connections.changes(owner, UUID(job["id"]), offset=0, limit=20)["items"]
        with service.store.connection() as database:
            assert database.execute(
                "SELECT * FROM app_user_external_identity ORDER BY object_id",
            ).fetchall() == identities
            current = database.execute(
                "SELECT object_id,person_id FROM directory_external_binding ORDER BY object_id",
            ).fetchall()
            assert all(row in current for row in bindings)
    finally:
        auth.close()


@pytest.mark.parametrize("retire_previous", [False, True])
def test_link_account_rejects_an_identity_bound_to_a_different_person(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
    retire_previous: bool,
) -> None:
    service, owner = directory
    connections, worker, _, saved, department = setup_sync(service, owner)
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "link-guard")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    original = service.people(owner).items[0]
    other = service.create_person(owner, PersonCreate(
        governance_user_id="other@example.com", display_name="Other", department_id=department,
    ))
    auth = AuthStore(directory_database)
    try:
        account = auth.create_password_user("verified@example.com", "Verified", "hash")
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""", (TENANT, USER, account["id"]),
            )
        version = service.store.state()["active_version"]
        with pytest.raises(DirectoryError) as denied:
            service.link_account(owner, UUID(other["id"]), AccountLinkWrite(
                expected_revision=other["revision"], app_user_id=account["id"],
            ))
        assert denied.value.code == "account_identity_conflict"
        assert service.store.state()["active_version"] == version
        assert service.store.linked_person(account["id"]) is None
        if retire_previous:
            service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
                expected_revision=original["revision"], status="inactive",
            ))
        target = other if retire_previous else original
        linked = service.link_account(owner, UUID(target["id"]), AccountLinkWrite(
            expected_revision=target["revision"], app_user_id=account["id"],
        ))
        assert linked["app_user_id"] == str(account["id"])
    finally:
        auth.close()


@pytest.mark.parametrize("kind", ["unrelated_person", "foreign_connection"])
def test_source_reassignment_cannot_adopt_an_unlinked_account_or_cross_connections(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str, kind: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, department = setup_sync(service, owner)
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "deny-initial")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    original = service.people(owner).items[0]
    target = service.create_person(owner, PersonCreate(
        governance_user_id="colleague@example.com", display_name="Colleague",
        department_id=department,
    ))
    other_connection = connections.create(owner, ConnectionWrite(
        name="Other connection", organization_id=saved["organization_id"], tenant_id=TENANT,
    ), None)
    auth = AuthStore(directory_database)
    try:
        old = auth.create_password_user("old@example.com", "Old account", "old-hash")
        login = auth.create_password_user("source@example.com", "Source account", "login-hash")
        original = service.link_account(owner, UUID(original["id"]), AccountLinkWrite(
            expected_revision=original["revision"], app_user_id=old["id"],
        ))
        if kind == "foreign_connection":
            target = service.link_account(owner, UUID(target["id"]), AccountLinkWrite(
                expected_revision=target["revision"], app_user_id=login["id"],
            ))
        service.set_status(owner, UUID(original["id"]), PersonStatusWrite(
            expected_revision=original["revision"], status="inactive",
        ))
        with service.store.connection() as database:
            database.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""", (TENANT, USER, login["id"]),
            )
        job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "deny-reviewed")
        worker.run_once(worker_id="test")
        with service.store.connection() as database:
            if kind == "foreign_connection":
                # Exercise a stale reviewed ownership after another writer changed its connection.
                database.execute(
                    "UPDATE directory_external_binding SET connection_id=%s WHERE object_id=%s",
                    (other_connection["id"], USER),
                )
            before = database.execute(
                "SELECT * FROM directory_external_binding ORDER BY object_id",
            ).fetchall()
        version = service.store.state()["active_version"]
        with pytest.raises(DirectoryError) as denied:
            connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
                person_id=UUID(target["id"]), job_id=UUID(job["id"]),
                expected_revision=target["revision"],
            ))
        assert denied.value.code == (
            "identity_owned_by_another_connection" if kind == "foreign_connection"
            else "login_identity_conflict"
        )
        assert service.store.state()["active_version"] == version
        with service.store.connection() as database:
            assert database.execute(
                "SELECT * FROM directory_external_binding ORDER BY object_id",
            ).fetchall() == before
            assert database.execute(
                "SELECT app_user_id FROM app_user_external_identity WHERE object_id=%s", (USER,),
            ).fetchone() == {"app_user_id": login["id"]}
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
    unchanged = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "still-missing")
    repeated = worker.run_once(worker_id="test")
    assert repeated and repeated["summary"]["missing"] == 0
    assert not repeated["summary"]["mass_change"]
    approve(connections, owner, service, unchanged)
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]


@pytest.mark.parametrize("already_missing", [False, True])
def test_recreated_external_account_replaces_its_old_binding_with_audited_history(
    directory: tuple[DirectoryService, DirectoryPrincipal], already_missing: bool,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    first = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "before-rebind")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, first)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    profile = graph.users[0]
    if already_missing:
        graph.users = []
        missing = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "before-return")
        worker.run_once(worker_id="test")
        approve(
            connections, owner, service, missing, approve_missing=True, approve_mass_changes=True,
        )
        worker.run_once(worker_id="test")
        assert service.people(owner).items[0]["source_disabled"]
    replacement = uuid4()
    graph.users = [{**profile, "id": str(replacement)}]
    preview_job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "recreated")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["conflicts"] == 1
    current = service.people(owner).items[0]
    connections.bind_person(
        owner, UUID(saved["id"]), replacement,
        ExternalBindingWrite(
            person_id=UUID(person["id"]), job_id=UUID(preview_job["id"]),
            expected_revision=current["revision"],
        ),
    )
    fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "after-rebind")
    refreshed = worker.run_once(worker_id="test")
    assert refreshed and refreshed["summary"]["conflicts"] == 0
    assert refreshed["summary"]["missing"] == 0
    approve(connections, owner, service, fresh)
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
    returned = service.people(owner).items[0]
    assert returned["id"] == person["id"]
    assert not returned["source_disabled"]
    with service.store.connection() as database:
        bindings = database.execute(
            "SELECT object_id FROM directory_external_binding WHERE person_id=%s", (person["id"],),
        ).fetchall()
        audit = database.execute(
            "SELECT before_value FROM directory_change_audit "
            "WHERE entity_id=%s AND action='external_identity_bound'", (person["id"],),
        ).fetchone()
    assert bindings == [{"object_id": replacement}]
    assert audit and audit["before_value"]["bindings"][0]["object_id"] == str(USER)


@pytest.mark.parametrize("old_object_target", ["create", "bind"])
def test_rebinding_retires_old_login_identity_before_its_object_is_reassigned(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str, old_object_target: str,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, department = setup_sync(service, owner)
    auth = AuthStore(directory_database)
    try:
        account = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="old-login@example.com", display_name="Original",
        )
        initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "login-initial")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, initial)
        worker.run_once(worker_id="test")
        person = service.people(owner).items[0]
        placeholder = None
        if old_object_target == "bind":
            placeholder = service.create_person(owner, PersonCreate(
                governance_user_id="former@example.com", display_name="Placeholder",
                department_id=department,
            ))
        replacement = uuid4()
        original = graph.users[0]
        graph.users = [
            {**original, "mail": "former@example.com", "accountEnabled": False},
            {**original, "id": str(replacement)},
        ]
        preview = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "login-rehire")
        worker.run_once(worker_id="test")
        connections.bind_person(owner, UUID(saved["id"]), replacement, ExternalBindingWrite(
            person_id=UUID(person["id"]), job_id=UUID(preview["id"]),
            expected_revision=person["revision"], bind_login_identity=True,
        ))
        fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "login-fresh")
        worker.run_once(worker_id="test")
        if placeholder is not None:
            changes = connections.changes(owner, UUID(fresh["id"]), offset=0, limit=10)
            assert next(row for row in changes["items"] if row["object_id"] == str(USER))[
                "conflict_code"
            ] == "explicit_person_binding_required"
            connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
                person_id=UUID(placeholder["id"]), job_id=UUID(fresh["id"]),
                expected_revision=placeholder["revision"],
            ))
            fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "login-last")
            worker.run_once(worker_id="test")
        approve(connections, owner, service, fresh)
        applied = worker.run_once(worker_id="test")
        assert applied and applied["status"] == "succeeded"
        writer = MemoryIdentityWriter()
        projected = DirectoryProjectionWorker(service.store, writer).run_once(worker_id="test")
        assert projected and projected["status"] == "completed"
        assert service.store.state()["projected_version"] == service.store.state()["active_version"]
        identities = {row.object_id: row for row in writer.items}
        assert identities[USER].disabled
        assert identities[replacement].governance_user_id == person["governance_user_id"]
        assert not identities[replacement].disabled
        with service.store.connection() as database:
            assert database.execute(
                "SELECT object_id FROM app_user_external_identity WHERE app_user_id=%s",
                (account["id"],),
            ).fetchall() == [{"object_id": replacement}]
            audit = database.execute(
                """SELECT before_value FROM directory_change_audit
                   WHERE entity_id=%s AND action='external_identity_bound'""", (person["id"],),
            ).fetchone()
            assert audit and audit["before_value"]["login_identities"][0]["object_id"] == str(USER)
    finally:
        auth.close()


@pytest.mark.parametrize("account_state", ["safe", "linked", "password", "multiple", "owner"])
def test_rehire_can_explicitly_adopt_an_unlinked_single_identity_login(
    directory: tuple[DirectoryService, DirectoryPrincipal], directory_database: str,
    account_state: str,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, _ = setup_sync(service, owner)
    auth = AuthStore(directory_database)
    try:
        original = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="old-login@example.com", display_name="Original",
        )
        graph.users.append({
            **graph.users[0], "id": str(uuid4()), "mail": "leaver@example.com",
        })
        initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "jit-initial")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, initial)
        worker.run_once(worker_id="test")
        person = next(row for row in service.people(owner).items if (
            row["governance_user_id"] == "example@example.com"
        ))
        replacement = uuid4()
        graph.users = [
            {**graph.users[0], "id": str(replacement)},
            {**graph.users[1], "accountEnabled": False},
        ]
        early = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=replacement,
            email="new-upn@example.com", display_name="Returning",
        )
        now = datetime.now(UTC)
        assert auth.create_session(
            early["id"], "e" * 64, "entra", now, now + timedelta(hours=1),
        )
        if account_state == "linked":
            other = service.create_person(owner, PersonCreate(
                governance_user_id="login-owner@example.com", display_name="Other login owner",
                department_id=person["department_id"],
            ))
            service.link_account(owner, UUID(other["id"]), AccountLinkWrite(
                expected_revision=other["revision"], app_user_id=early["id"],
            ))
        with service.store.connection() as database:
            if account_state == "password":
                database.execute(
                    "UPDATE app_user SET password_hash='test-hash' WHERE id=%s", (early["id"],),
                )
            elif account_state == "owner":
                database.execute("UPDATE app_user SET role='owner' WHERE id=%s", (early["id"],))
            elif account_state == "multiple":
                database.execute(
                    """INSERT INTO app_user_external_identity(
                         cloud,tenant_id,object_id,app_user_id) VALUES ('public',%s,%s,%s)""",
                    (TENANT, uuid4(), early["id"]),
                )
        preview = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "jit-rehire")
        worker.run_once(worker_id="test")
        write = ExternalBindingWrite(
            person_id=UUID(person["id"]), job_id=UUID(preview["id"]),
            expected_revision=person["revision"],
        )
        # A plain source binding must not silently authorize an existing console identity.
        with pytest.raises(DirectoryError, match="Bind login identity") as denied:
            connections.bind_person(owner, UUID(saved["id"]), replacement, write)
        assert denied.value.code == "login_identity_conflict"
        if account_state != "safe":
            with pytest.raises(DirectoryError) as protected:
                connections.bind_person(
                    owner, UUID(saved["id"]), replacement,
                    write.model_copy(update={"bind_login_identity": True}),
                )
            assert protected.value.code == "login_identity_conflict"
            with service.store.connection() as database:
                assert database.execute(
                    "SELECT app_user_id FROM app_user_external_identity WHERE object_id=%s",
                    (replacement,),
                ).fetchone() == {"app_user_id": early["id"]}
                assert database.execute(
                    "SELECT object_id FROM directory_external_binding WHERE person_id=%s",
                    (person["id"],),
                ).fetchall() == [{"object_id": USER}]
            return
        connections.bind_person(
            owner, UUID(saved["id"]), replacement,
            write.model_copy(update={"bind_login_identity": True}),
        )
        assert auth.session_owner("e" * 64) is None
        fresh = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "jit-fresh")
        worker.run_once(worker_id="test")
        approve(connections, owner, service, fresh)
        applied = worker.run_once(worker_id="test")
        assert applied and applied["status"] == "succeeded"
        people = {row["governance_user_id"]: row for row in service.people(owner).items}
        assert people["leaver@example.com"]["source_disabled"]
        assert not people["example@example.com"]["source_disabled"]
        returned = auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=replacement,
            email="new-upn@example.com", display_name="Returning",
        )
        assert returned["id"] == original["id"]
        linked = service.store.linked_person(returned["id"])
        assert linked and str(linked["id"]) == person["id"]
        retired = auth.find_user_by_email("new-upn@example.com")
        assert retired and not retired["enabled"]
    finally:
        auth.close()


@pytest.mark.parametrize("scope", ["selected_groups", "all_users"])
@pytest.mark.parametrize("manual", [False, True])
def test_reviewed_department_conflict_preserves_budgets_and_allows_employee_disable(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    scope: Literal["selected_groups", "all_users"], manual: bool,
) -> None:
    service, owner = directory
    connections, worker, graph, saved, original_department = setup_sync(service, owner)
    graph.users[0]["department"] = "One"
    graph.users.append({
        **graph.users[0], "id": str(uuid4()), "mail": "other@example.com",
        "userPrincipalName": "other@example.com",
    })
    if scope == "all_users":
        saved = connections.update(
            owner, UUID(saved["id"]),
            ConnectionWrite(
                name=saved["name"], organization_id=saved["organization_id"], tenant_id=TENANT,
                scope=scope, expected_revision=saved["revision"], enabled=False,
            ),
        )
        connections.validate(owner, UUID(saved["id"]))
        saved = connections.update(
            owner, UUID(saved["id"]),
            ConnectionWrite(
                name=saved["name"], organization_id=saved["organization_id"], tenant_id=TENANT,
                scope=scope, expected_revision=saved["revision"], enabled=True,
            ),
        )
    manual_person = service.create_person(owner, PersonCreate(
        governance_user_id="example@example.com", display_name="Manual",
        department_id=original_department,
    )) if manual else None
    initial = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "before-move")
    worker.run_once(worker_id="test")
    if manual_person is not None:
        connections.bind_person(owner, UUID(saved["id"]), USER, ExternalBindingWrite(
            person_id=UUID(manual_person["id"]), job_id=UUID(initial["id"]),
            expected_revision=manual_person["revision"],
        ))
        initial = connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(), "before-move-bound",
        )
        worker.run_once(worker_id="test")
    approve(connections, owner, service, initial)
    worker.run_once(worker_id="test")
    before_people = {row["governance_user_id"]: row for row in service.people(owner).items}
    with service.store.connection() as database:
        database.execute(
            """INSERT INTO token_budget(period_start,scope_type,scope_id,parent_scope_id,
                 token_limit,updated_by) VALUES
               (date_trunc('month',now())::date,'user','example@example.com',%s,100,'test'),
               ((date_trunc('month',now())+interval '1 month')::date,
                 'user','example@example.com',%s,100,'test')""",
            (original_department, original_department),
        )
        budgets = database.execute("SELECT * FROM token_budget ORDER BY period_start").fetchall()
        memberships = database.execute(
            "SELECT * FROM directory_membership ORDER BY id",
        ).fetchall()
    target = next(unit for unit in service.units(owner, saved["organization_id"])
                  if unit["kind"] == "department" and unit["id"] != original_department)
    if scope == "all_users":
        graph.users[0]["department"] = target["name"]
        graph.users[1]["department"] = target["name"]
    else:
        saved = connections.set_mappings(
            owner, UUID(saved["id"]),
            GroupMappingsWrite(
                expected_revision=saved["revision"],
                items=[GroupMapping(group_id=GROUP, unit_id=target["id"])],
            ),
        )
        connections.validate(owner, UUID(saved["id"]))
        connections.update(
            owner, UUID(saved["id"]),
            ConnectionWrite(
                name=saved["name"], organization_id=saved["organization_id"], tenant_id=TENANT,
                expected_revision=saved["revision"], enabled=True,
            ),
        )
    graph.users[1]["accountEnabled"] = False
    changed = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "move-and-disable")
    preview = worker.run_once(worker_id="test")
    assert preview and preview["summary"]["conflicts"] == 2
    assert preview["summary"]["blocking_conflicts"] == 0
    changes = connections.changes(owner, UUID(changed["id"]), offset=0, limit=10)
    assert {row["conflict_code"] for row in changes["items"]} == {
        "department_change_requires_transfer",
    }
    approve(connections, owner, service, changed)
    assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
    people = {row["contact_email"]: row for row in service.people(owner).items}
    retained = people["example@example.com"]
    assert retained["department_id"] == original_department
    assert retained["id"] == before_people["example@example.com"]["id"]
    assert people["other@example.com"]["source_disabled"]
    with service.store.connection() as database:
        assert database.execute(
            "SELECT * FROM directory_membership ORDER BY id",
        ).fetchall() == memberships
        if manual:
            assert any(row["person_id"] == UUID(retained["id"]) and row["source_key"] == "manual"
                       for row in memberships)
        assert database.execute(
            "SELECT * FROM token_budget ORDER BY period_start",
        ).fetchall() == budgets
        assert database.execute(
            """SELECT action FROM directory_change_audit
               WHERE job_id=%s AND entity_type='person'""", (changed["id"],),
        ).fetchall() == [{"action": "sync_deferred"}] * 2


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
        changed_job = connections.create_job(
            owner, UUID(saved["id"]), SyncJobWrite(mode="delta"), "changed-department"
        )
        changed_preview = worker.run_once(worker_id="test")
        assert changed_preview is not None
        assert changed_preview["summary"]["conflicts"] == (
            2 if local_department_change == "duplicate" else 0
        )
        assert changed_preview["summary"]["create"] == (
            0 if local_department_change == "duplicate" else 1
        )
        assert service.units(owner, organization["id"]) == before_preview
        assert service.people(owner).items == people_before_preview
        if local_department_change == "rename":
            approve(connections, owner, service, changed_job)
            assert worker.run_once(worker_id="test")["status"] == "succeeded"  # type: ignore[index]
            assert service.units(owner, organization["id"]) == before_preview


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
    assert preview["summary"]["skipped_conflicts"] == 1
    assert preview["summary"]["blocking_conflicts"] == 0
    approve(connections, owner, service, job)
    applied = worker.run_once(worker_id="test")
    assert applied and applied["status"] == "succeeded"
    assert service.people(owner).total == 1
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
