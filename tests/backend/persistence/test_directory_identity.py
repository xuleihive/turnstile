from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.backend.governance.test_directory_service import directory as directory
from tests.backend.governance.test_directory_sync_worker import USER, approve, setup_sync
from tests.backend.persistence.test_directory_migration import (
    directory_database as directory_database,
)
from tests.backend.persistence.test_directory_migration import local_postgres as local_postgres
from tests.backend.persistence.test_user_settings_migration import (
    historical_data,
    ledger,
    seed_history,
)
from turnstile_core.domain.directory import (
    AccountLinkWrite,
    DirectoryError,
    DirectoryPrincipal,
    SyncJobWrite,
)
from turnstile_core.persistence.auth_store import AuthStore, ExternalIdentityConflict
from turnstile_core.services.directory_service import DirectoryService

TENANT = UUID("10000000-0000-4000-8000-000000000001")


def test_verified_object_login_does_not_adopt_owner_or_password_by_email(
    directory_database: str,
) -> None:
    store = AuthStore(directory_database)
    try:
        owner = store.create_password_user("owner@example.com", "Owner", "existing-hash", "owner")
        with pytest.raises(ExternalIdentityConflict):
            store.resolve_entra_identity(
                cloud="public",
                tenant_id=TENANT,
                object_id=uuid4(),
                email="owner@example.com",
                display_name="External",
            )
        assert store.find_user_by_email("owner@example.com") == owner
        oid = uuid4()
        with store._connection() as db:
            db.execute(
                """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                   VALUES ('public',%s,%s,%s)""",
                (TENANT, oid, owner["id"]),
            )
        bound = store.resolve_entra_identity(
            cloud="public",
            tenant_id=TENANT,
            object_id=oid,
            email="renamed@example.com",
            display_name="Verified",
        )
        assert bound["id"] == owner["id"]
        assert bound["role"] == "owner" and bound["password_hash"] == "existing-hash"
        assert bound["email"] == "owner@example.com"
        assert bound["display_name"] == owner["display_name"]
        with pytest.raises(ExternalIdentityConflict):
            store.resolve_entra_identity(
                cloud="public",
                tenant_id=uuid4(),
                object_id=oid,
                email="owner@example.com",
                display_name="Another tenant",
            )
    finally:
        store.close()


def test_concurrent_first_login_creates_one_member_and_preserves_disabled_state(
    directory_database: str,
) -> None:
    store = AuthStore(directory_database)
    oid = uuid4()

    def login() -> dict[str, Any]:
        return store.resolve_entra_identity(
            cloud="public",
            tenant_id=TENANT,
            object_id=oid,
            email="member@example.com",
            display_name="Member",
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            users = list(executor.map(lambda _: login(), range(2)))
        assert users[0]["id"] == users[1]["id"]
        assert users[0]["role"] == "member" and users[0]["password_hash"] is None
        with store._connection() as db:
            db.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (users[0]["id"],))
        assert login()["enabled"] is False
    finally:
        store.close()


def test_first_microsoft_login_automatically_links_the_reviewed_directory_person(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, department_id = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "auto-link")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    assert person["account_link_state"] == "awaiting_sign_in"
    seed_history(directory_database)
    preserved = historical_data(directory_database)
    checksums = ledger(directory_database)
    state = service.store.state()
    store = AuthStore(directory_database)
    try:
        user = store.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="changed-login@example.com", display_name="Verified employee",
        )
        linked = service.store.linked_person(user["id"])
        assert linked is not None and str(linked["id"]) == person["id"]
        assert service.people(owner).items[0]["account_link_state"] == "linked"
        principal = service.store.principal(user["id"], user["email"], user["role"])
        assert principal.menu_permission_groups == ("user",) and not principal.owner
        assert principal.data_scope is not None
        assert principal.data_scope.user_ids == ("example@example.com",)
        assert principal.data_scope.visible_department_ids == (department_id,)
        assert service.store.state()["active_version"] == state["active_version"] + 1
        store.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email=user["email"], display_name="Verified employee",
        )
        assert service.store.state()["active_version"] == state["active_version"] + 1
        with service.store.connection() as db:
            assert db.execute(
                "SELECT count(*) AS n FROM directory_change_audit "
                "WHERE action='account_auto_linked'"
            ).fetchone() == {"n": 1}
            assert not db.execute("SELECT 1 FROM user_model_access").fetchone()
        after = historical_data(directory_database)
        after["app_user"] = [row for row in after["app_user"] if row[0] != user["id"]]
        assert after == preserved
        assert ledger(directory_database) == checksums
    finally:
        store.close()


@pytest.mark.parametrize("mismatch", ["tenant", "cloud", "object"])
def test_same_email_does_not_link_a_different_verified_identity(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    mismatch: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "different-identity")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    state = service.store.state()
    auth = AuthStore(directory_database)
    try:
        with pytest.raises(ExternalIdentityConflict):
            auth.resolve_entra_identity(
                cloud="china" if mismatch == "cloud" else "public",
                tenant_id=uuid4() if mismatch == "tenant" else TENANT,
                object_id=uuid4() if mismatch == "object" else USER,
                email="example@example.com", display_name="Different identity",
            )
        assert auth.find_user_by_email("example@example.com") is None
        assert service.store.state()["active_version"] == state["active_version"]
        assert service.people(owner).items[0]["account_link_state"] == "awaiting_sign_in"
    finally:
        auth.close()


def test_concurrent_first_login_to_synced_person_links_and_audits_once(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "concurrent-association")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    version = service.store.state()["active_version"]
    auth = AuthStore(directory_database)

    def login() -> dict[str, Any]:
        return auth.resolve_entra_identity(
            cloud="public", tenant_id=TENANT, object_id=USER,
            email="concurrent@example.com", display_name="Concurrent",
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            users = list(executor.map(lambda _: login(), range(2)))
        assert users[0]["id"] == users[1]["id"]
        assert service.store.state()["active_version"] == version + 1
        with service.store.connection() as db:
            assert db.execute(
                "SELECT count(*) AS n FROM directory_account_link",
            ).fetchone() == {"n": 1}
            assert db.execute(
                "SELECT count(*) AS n FROM directory_change_audit "
                "WHERE action='account_auto_linked'",
            ).fetchone() == {"n": 1}
    finally:
        auth.close()


def test_automatic_link_conflict_preserves_manual_account_and_rolls_back_jit(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "manual-conflict")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    auth = AuthStore(directory_database)
    try:
        manual = auth.create_password_user("manual@example.com", "Manual", "existing-hash")
        service.link_account(
            owner, UUID(person["id"]),
            AccountLinkWrite(app_user_id=manual["id"], expected_revision=person["revision"]),
        )
        before = service.store.state()
        with pytest.raises(DirectoryError, match="administrator review"):
            auth.resolve_entra_identity(
                cloud="public", tenant_id=TENANT, object_id=USER,
                email="verified@example.com", display_name="Verified",
            )
        assert auth.find_user_by_email("verified@example.com") is None
        assert service.people(owner).items[0]["app_user_id"] == str(manual["id"])
        assert service.store.state()["active_version"] == before["active_version"]
        with service.store.connection() as db:
            assert not db.execute("SELECT 1 FROM app_user_external_identity").fetchone()
            assert not db.execute(
                "SELECT 1 FROM directory_change_audit WHERE action='account_auto_linked'"
            ).fetchone()
    finally:
        auth.close()


@pytest.mark.parametrize("disabled", ["person", "manual", "source", "organization"])
def test_inactive_directory_identity_cannot_become_a_linked_login_account(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    disabled: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "inactive")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    person = service.people(owner).items[0]
    with service.store.connection() as db:
        if disabled == "person":
            db.execute("UPDATE directory_person SET status='archived' WHERE id=%s", (person["id"],))
        elif disabled == "manual":
            db.execute(
                "UPDATE directory_person SET manual_disabled=TRUE WHERE id=%s", (person["id"],),
            )
        elif disabled == "source":
            db.execute("UPDATE directory_external_binding SET source_disabled=TRUE")
        else:
            db.execute(
                "UPDATE directory_organization SET status='archived' WHERE id=%s",
                (saved["organization_id"],),
            )
    auth = AuthStore(directory_database)
    try:
        with pytest.raises(DirectoryError) as denied:
            auth.resolve_entra_identity(
                cloud="public", tenant_id=TENANT, object_id=USER,
                email="inactive@example.com", display_name="Inactive",
            )
        assert denied.value.status == 403
        assert auth.find_user_by_email("inactive@example.com") is None
        assert service.people(owner).items[0]["account_link_state"] == "unlinked"
    finally:
        auth.close()


@pytest.mark.parametrize("verified", [False, True])
def test_unlinked_verified_accounts_have_no_email_based_directory_scope(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
    verified: bool,
) -> None:
    service, _ = directory
    auth = AuthStore(directory_database)
    try:
        account = (
            auth.resolve_entra_identity(
                cloud="public", tenant_id=TENANT, object_id=uuid4(),
                email="unlinked@example.com", display_name="Unlinked",
            )
            if verified else auth.create_password_user(
                "unlinked@example.com", "Password", "existing-hash",
            )
        )
        principal = service.store.principal(account["id"], account["email"], "member")
        assert principal.data_scope is not None
        assert principal.data_scope.user_ids == (() if verified else ("unlinked@example.com",))
    finally:
        auth.close()


def test_account_state_detects_stable_email_collision_after_contact_edit(
    directory: tuple[DirectoryService, DirectoryPrincipal],
    directory_database: str,
) -> None:
    service, owner = directory
    connections, worker, _, saved, _ = setup_sync(service, owner)
    job = connections.create_job(owner, UUID(saved["id"]), SyncJobWrite(), "state-collision")
    worker.run_once(worker_id="test")
    approve(connections, owner, service, job)
    worker.run_once(worker_id="test")
    auth = AuthStore(directory_database)
    try:
        auth.create_password_user("example@example.com", "Existing", "existing-hash")
        with service.store.connection() as db:
            db.execute("UPDATE directory_person SET contact_email='contact@example.com'")
        assert service.people(owner).items[0]["account_link_state"] == "unlinked"
        with pytest.raises(ExternalIdentityConflict):
            auth.resolve_entra_identity(
                cloud="public", tenant_id=TENANT, object_id=USER,
                email="example@example.com", display_name="Verified",
            )
    finally:
        auth.close()
