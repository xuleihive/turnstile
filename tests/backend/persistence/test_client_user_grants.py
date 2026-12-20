from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import HTTPException
from pglast import parse_sql  # type: ignore[import-untyped]
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from backend.services.client_user_store import ClientUserStore, digest
from turnstile_core.persistence.client_gateway_store import (
    GatewayBindingError,
    GatewayPublicationUnavailable,
)
from turnstile_core.persistence.repository_applications import PostgreSqlApplicationRepositoryMixin


def test_gateway_revision_migration_only_adds_monotonic_authorization_versions() -> None:
    root = Path(__file__).resolve().parents[3]
    source = (root / "migrations/048_client_gateway_authorization.up.sql").read_text()
    statements = parse_sql(source)
    assert len(statements) == 6
    assert "ADD COLUMN client_authorization_revision BIGINT NOT NULL DEFAULT 1" in source
    assert "ADD COLUMN gateway_revision BIGINT NOT NULL DEFAULT 1" in source
    assert "IS DISTINCT FROM ROW(OLD.enabled, OLD.role)" in source
    assert "NEW.gateway_revision := OLD.gateway_revision + 1" in source
    assert "NEW.client_authorization_revision := OLD.client_authorization_revision + 1" in source
    assert "DELETE " not in source.upper()
    assert "DROP " not in source.upper()
    assert "token_usage" not in source


@pytest.fixture(scope="module")
def desktop_postgres() -> Iterator[ClientUserStore]:
    configured = os.environ.get("TURNSTILE_TEST_PG_DSN")
    if configured:
        host = conninfo_to_dict(configured).get("host")
        if not isinstance(host, str) or not host.startswith("/"):
            raise RuntimeError("Desktop grant regression requires a local Unix-socket database")
        schema = "client_grants_" + uuid4().hex
        with psycopg.connect(configured, autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        scoped = make_conninfo(configured, options=f"-c search_path={schema}")
        store = None
        try:
            with psycopg.connect(scoped, autocommit=True) as connection:
                connection.execute(
                    "CREATE TABLE app_user (id UUID PRIMARY KEY,email TEXT NOT NULL,"
                    "display_name TEXT,role TEXT NOT NULL,enabled BOOLEAN NOT NULL DEFAULT TRUE)"
                )
                root = Path(__file__).resolve().parents[3]
                for migration in (
                    "045_client_user_authorization.up.sql",
                    "048_client_gateway_authorization.up.sql",
                    "049_client_gateway_credentials.up.sql",
                    "050_client_gateway_image_authorization.up.sql",
                    "056_client_jwt_only.up.sql",
                ):
                    connection.execute((root / "migrations" / migration).read_text())
            store = ClientUserStore(scoped, pool_min_size=0, pool_max_size=2)
            yield store
        finally:
            if store:
                store.close()
            with psycopg.connect(configured, autocommit=True) as connection:
                connection.execute(
                    sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
                )
        return
    initdb, postgres = shutil.which("initdb"), shutil.which("postgres")
    if not initdb or not postgres:
        pytest.skip("Local PostgreSQL is required for desktop grant transactions")
    with TemporaryDirectory(prefix="ts-client-grants-") as temporary:
        folder = Path(temporary)
        data, sockets = folder / "data", folder / "socket"
        sockets.mkdir(mode=0o700)
        subprocess.run(
            [
                initdb,
                "-D",
                str(data),
                "-U",
                "client_test",
                "--encoding=UTF8",
                "--no-locale",
                "--auth-local=trust",
                "--auth-host=reject",
            ],
            check=True,
            capture_output=True,
        )
        ready = Event()
        server = subprocess.Popen(
            [postgres, "-D", str(data), "-h", "", "-k", str(sockets), "-F"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        def output() -> None:
            assert server.stdout
            for line in server.stdout:
                if "database system is ready" in line:
                    ready.set()

        reader = Thread(target=output, daemon=True)
        reader.start()
        store = None
        try:
            assert ready.wait(15)
            dsn = make_conninfo(host=str(sockets), dbname="postgres", user="client_test")
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute(
                    "CREATE TABLE app_user (id UUID PRIMARY KEY,email TEXT NOT NULL,"
                    "display_name TEXT,role TEXT NOT NULL,enabled BOOLEAN NOT NULL DEFAULT TRUE)"
                )
                root = Path(__file__).resolve().parents[3]
                c.execute((root / "migrations/045_client_user_authorization.up.sql").read_text())
                c.execute((root / "migrations/048_client_gateway_authorization.up.sql").read_text())
                c.execute((root / "migrations/049_client_gateway_credentials.up.sql").read_text())
                c.execute((root / "migrations" / "050_client_gateway_image_authorization.up.sql")
                          .read_text())
                c.execute((root / "migrations/056_client_jwt_only.up.sql").read_text())
            store = ClientUserStore(dsn, pool_min_size=0, pool_max_size=2)
            yield store
        finally:
            if store:
                store.close()
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=15)
            reader.join(timeout=5)


def prepared(
    store: ClientUserStore, *, installation: str | None = None, user: str | None = None,
    selection: dict[str, str] | None = None,
    credential_version: int = 1,
) -> tuple[str, str, str]:
    uid = user or str(uuid4())
    install = installation or str(uuid4())
    device, code = str(uuid4()), str(uuid4())
    with store._connection() as c:
        c.execute(
            "INSERT INTO app_user(id,email,role) VALUES(%s,%s,'owner') ON CONFLICT DO NOTHING",
            (uid, uid + "@example.com"),
        )
    store.create_device(
        uid,
        uuid4() if not installation else __import__("uuid").UUID(install),
        "import",
        device,
        code,
        credential_version=credential_version,
    )
    row = store.device(code, uid)
    store.decide(
        code,
        uid,
        True,
        selection if selection is not None else {
            "application_id": "app", "subscription_id": "sub", "gateway_id": "g",
        },
        "password",
        datetime.now(UTC),
    )
    gid = uuid4()
    access, refresh = "a" + str(uuid4()), "r" + str(uuid4())
    assert store.issue(row["id"], access, refresh, b"encrypted-result", gid)
    return access, refresh, uid


def test_device_is_user_bound_and_only_approved_once(desktop_postgres: ClientUserStore) -> None:
    store = desktop_postgres
    uid = str(uuid4())
    with store._connection() as c:
        c.execute(
            "INSERT INTO app_user(id,email,role) VALUES(%s,'bound@example.com','member')", (uid,)
        )
    store.create_device(uid, uuid4(), "login", "secret-device", "ABCD-EFGH")
    with pytest.raises(HTTPException) as denied:
        store.device("ABCD-EFGH", str(uuid4()))
    assert denied.value.status_code == 404
    assert store.poll("secret-device")["state"] == "pending"
    with pytest.raises(HTTPException, match="slow_down"):
        store.poll("secret-device")
    store.decide("ABCD-EFGH", uid, True, None, "password", datetime.now(UTC))
    with pytest.raises(HTTPException):
        store.decide("ABCD-EFGH", uid, True, None, "password", datetime.now(UTC))
    with store._connection() as c:
        raw = c.execute(
            "SELECT * FROM client_device_authorization WHERE user_id=%s", (uid,)
        ).fetchone()
        assert raw["device_digest"] == digest("secret-device")
        assert "secret-device" not in json.dumps(raw, default=str)


def test_jwt_only_activation_atomically_replaces_the_same_installation_without_new_app_identity(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    installation = str(uuid4())
    selection = {name: str(uuid4()) for name in ("application_id", "subscription_id", "gateway_id")}
    access, old_refresh, uid = prepared(store, installation=installation, selection=selection)
    old = store.grant(access)
    store.activate(old["id"])
    old_binding = store.ensure_gateway_binding(old["id"], b"primary", b"secondary")
    device, code = str(uuid4()), str(uuid4())
    store.create_device(uid, UUID(installation), "reauth", device, code, credential_version=2)
    row = store.device(code, uid)
    store.decide(code, uid, True, selection, "password", datetime.now(UTC))
    new_id = uuid4()
    assert store.issue(row["id"], "tsca_new", "tscr_new", b"result", new_id)
    with pytest.raises(HTTPException):
        store.installation_state(new_id)
    with pytest.raises(HTTPException, match="Prepare and verify"):
        store.activate(new_id)
    staged = store.ensure_gateway_binding(
        new_id, None, None, credential_version=2, allow_unactivated=True,
    )
    assert staged["status"] == "pending"
    assert store.installation_state(old["id"])["generation"] == 1
    with store._connection() as connection:
        connection.execute(
            "UPDATE client_gateway_binding SET status='ready',jwt_gateway_url=%s,"
            "jwt_program_digest=%s,jwt_source_program_digest=%s,jwt_signing_key_id=%s "
            "WHERE grant_id=%s",
            ("https://gateway.example/api-users", "a" * 64, "b" * 64, uuid4(), new_id),
        )
    activated = store.activate(new_id)
    assert activated["credential_version"] == 2
    state = store.installation_state(new_id)
    assert state["grant_id"] == str(new_id) and state["generation"] == 2
    with pytest.raises(HTTPException):
        store.grant(access)
    with pytest.raises(HTTPException):
        store.rotate(old_refresh, str(uuid4()), "unused", "unused", b"unused")
    binding = store.ensure_gateway_binding(new_id, None, None, credential_version=2)
    assert binding["application_id"] == old_binding["application_id"]
    assert binding["source_subscription_id"] == old_binding["source_subscription_id"]
    assert binding["primary_key_cipher"] is None and binding["secondary_key_cipher"] is None
    with pytest.raises(GatewayBindingError, match="credential contract"):
        store.ensure_gateway_binding(new_id, b"key", b"key")
    current = store.gateway_authorization(new_id)
    assert current is not None and current["active_grant"] == new_id
    assert current["installation_generation"] == 2
    assert state["retired_grant_ids"] == [str(old["id"])]
    with pytest.raises(HTTPException, match="JWT-only-compatible"):
        store.create_device(uid, UUID(installation), "reauth", "old-client", "old-code")
    store.revoke(new_id)


def test_gateway_revision_tracks_activation_and_revocation_without_changing_credentials(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    access, unused_refresh, unused_user = prepared(store)
    initial = store.grant(access)
    assert initial["gateway_revision"] == 1 and initial["user_revision"] == 1
    activated = store.activate(initial["id"])
    assert activated["gateway_revision"] == 2
    assert store.activate(initial["id"])["gateway_revision"] == 2
    store.revoke(initial["id"])
    with store._connection() as connection:
        current = connection.execute(
            "SELECT * FROM client_user_grant WHERE id=%s", (initial["id"],),
        ).fetchone()
    assert current is not None
    assert current["gateway_revision"] == 3 and current["revoked"] is True
    for field in ("access_digest", "refresh_digest", "created_at", "user_id", "installation_id"):
        assert current[field] == initial[field]
    with pytest.raises(HTTPException) as denied:
        store.grant(access)
    assert denied.value.status_code == 401


def test_gateway_signing_key_creation_keeps_one_durable_encrypted_key(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    key_id = uuid4()
    public = {"kid": str(key_id), "kty": "RSA", "n": "public-modulus", "e": "AQAB"}
    first = store.gateway_signing_key(key_id, b"encrypted-private-key", public)
    second = store.gateway_signing_key(uuid4(), b"ignored-private-key", {"kid": "ignored"})
    assert first["id"] == second["id"] == key_id
    assert bytes(second["private_key_cipher"]) == b"encrypted-private-key"
    assert second["public_key"] == public
    with store._connection() as connection:
        count = connection.execute(
            "SELECT count(*) AS total FROM client_gateway_signing_key WHERE active",
        ).fetchone()
    assert count is not None and count["total"] == 1


def test_gateway_binding_is_per_grant_idempotent_and_preserves_the_original_application(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, unused_user = prepared(store, selection=selection)
    grant = store.grant(access)
    with pytest.raises(GatewayBindingError) as pending:
        store.ensure_gateway_binding(grant["id"], b"first-primary", b"first-secondary")
    assert pending.value.status_code == 401
    assert store.gateway_binding(grant["id"]) is None
    store.activate(grant["id"])
    first = store.ensure_gateway_binding(grant["id"], b"first-primary", b"first-secondary")
    repeated = store.ensure_gateway_binding(grant["id"], b"ignored-primary", b"ignored-secondary")
    assert repeated["subscription_id"] == first["subscription_id"]
    assert str(repeated["application_id"]) == selection["application_id"]
    assert str(repeated["source_subscription_id"]) == selection["subscription_id"]
    assert repeated["apim_subscription_id"] == "turnstile-user-" + grant["id"].hex
    assert repeated["status"] == "pending"
    assert bytes(repeated["primary_key_cipher"]) == b"first-primary"
    store.revoke(grant["id"])
    with pytest.raises(GatewayBindingError) as revoked:
        store.ensure_gateway_binding(grant["id"], b"ignored", b"ignored")
    assert revoked.value.status_code == 401


def test_gateway_binding_rejects_rebinding_an_existing_session(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, unused_user = prepared(store, selection=selection)
    grant = store.grant(access)
    store.activate(grant["id"])
    created = store.ensure_gateway_binding(grant["id"], b"primary", b"secondary")
    selection["application_id"] = str(uuid4())
    with store._connection() as connection:
        connection.execute(
            "UPDATE client_user_grant SET selection=%s::jsonb WHERE id=%s",
            (json.dumps(selection), grant["id"]),
        )
    with pytest.raises(GatewayBindingError) as denied:
        store.ensure_gateway_binding(grant["id"], b"ignored", b"ignored")
    assert denied.value.status_code == 409
    retained = store.gateway_binding(grant["id"])
    assert retained is not None and retained["application_id"] == created["application_id"]


def test_gateway_binding_worker_lease_excludes_other_workers_and_requires_fresh_authorization(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, unused_user = prepared(store, selection=selection)
    grant = store.grant(access)
    store.activate(grant["id"])
    store.ensure_gateway_binding(grant["id"], b"primary", b"secondary")
    claimed = store.claim_gateway_binding("worker-one")
    assert claimed is not None and claimed["grant_id"] == grant["id"]
    assert store.claim_gateway_binding("worker-two") is None
    assert store.complete_gateway_binding(
        grant["id"], "worker-two", claimed["claimed_grant_revision"],
        claimed["claimed_user_revision"],
    ) is False
    store.revoke(grant["id"])
    assert store.complete_gateway_binding(
        grant["id"], "worker-one", claimed["claimed_grant_revision"],
        claimed["claimed_user_revision"],
    ) is False
    retained = store.gateway_binding(grant["id"])
    assert retained is not None and retained["status"] == "provisioning"


def test_gateway_publication_guard_serializes_only_the_same_api_and_releases_on_failure(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    target = "/subscriptions/unit/service/unit/apis/" + uuid4().hex
    with (
        pytest.raises(RuntimeError, match="publication interrupted"),
        store.gateway_publication_guard(target) as check_writer,
    ):
        check_writer()
        with (
            pytest.raises(GatewayPublicationUnavailable, match="busy"),
            store.gateway_publication_guard(target.upper()),
        ):
            pytest.fail("A different grant must not acquire the same API writer")
        with store.gateway_publication_guard(target + "-other") as other_writer:
            other_writer()
        raise RuntimeError("publication interrupted")
    with store.gateway_publication_guard(target) as retry_writer:
        retry_writer()


def test_gateway_binding_worker_completes_only_its_live_lease(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, unused_user = prepared(store, selection=selection)
    grant = store.grant(access)
    store.activate(grant["id"])
    store.ensure_gateway_binding(grant["id"], b"primary", b"secondary")
    claimed = store.claim_gateway_binding("worker-active")
    assert claimed is not None and claimed["grant_id"] == grant["id"]
    assert store.complete_gateway_binding(
        grant["id"], "worker-active", claimed["claimed_grant_revision"],
        claimed["claimed_user_revision"],
    ) is True
    current = store.gateway_binding(grant["id"])
    assert current is not None and current["status"] == "active"
    assert current["lease_owner"] is None and current["lease_expires_at"] is None


def test_gateway_projection_snapshot_includes_revoked_grants_and_latest_account_version(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, user_id = prepared(store, selection=selection)
    grant = store.grant(access)
    store.activate(grant["id"])
    store.ensure_gateway_binding(grant["id"], b"primary", b"secondary")
    initial = store.gateway_authorization(grant["id"])
    assert initial is not None and initial["activated"] is True
    assert initial["enabled"] is True and initial["revoked"] is False
    store.revoke(grant["id"])
    with store._connection() as connection:
        connection.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (user_id,))
    current = store.gateway_authorization(grant["id"])
    assert current is not None and current["revoked"] is True and current["enabled"] is False
    assert current["grant_revision"] > initial["grant_revision"]
    assert current["user_revision"] > initial["user_revision"]
    projected = next(
        row for row in store.gateway_authorizations() if row["grant_id"] == grant["id"]
    )
    assert projected.pop("authorization_observed_at") >= current.pop("authorization_observed_at")
    assert projected == current


def test_gateway_native_key_alias_keeps_original_foreign_keys_for_late_usage(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    selection = {key: str(uuid4()) for key in (
        "application_id", "subscription_id", "gateway_id",
    )}
    access, unused_refresh, unused_user = prepared(store, selection=selection)
    grant = store.grant(access)
    store.activate(grant["id"])
    binding = store.ensure_gateway_binding(grant["id"], b"primary", b"secondary")
    with store._connection() as connection:
        connection.execute(
            "CREATE TABLE gateway_application(id UUID PRIMARY KEY,gateway_profile_id UUID,"
            "display_name TEXT,application_type TEXT,status TEXT)"
        )
        connection.execute(
            "CREATE TABLE gateway_application_subscription(id UUID PRIMARY KEY,"
            "application_id UUID REFERENCES gateway_application(id),gateway_profile_id UUID,"
            "apim_subscription_id TEXT,state TEXT,scope_exists BOOLEAN)"
        )
        connection.execute(
            "INSERT INTO gateway_application "
            "VALUES(%s,%s,'Original Application','service','active')",
            (selection["application_id"], selection["gateway_id"]),
        )
        connection.execute(
            "INSERT INTO gateway_application_subscription "
            "VALUES(%s,%s,%s,'original-source','active',TRUE)",
            (selection["subscription_id"], selection["application_id"], selection["gateway_id"]),
        )

    class ApplicationRepository(PostgreSqlApplicationRepositoryMixin):
        def _connection(self) -> Any:
            return store._connection()

    repository = ApplicationRepository()
    target_id = UUID(selection["gateway_id"])
    before = repository.gateway_application_attribution_map(target_id)
    alias = next(
        row for row in before if row["apim_subscription_id"] == binding["apim_subscription_id"]
    )
    assert str(alias["application_id"]) == selection["application_id"]
    assert str(alias["application_subscription_id"]) == selection["subscription_id"]
    store.revoke(grant["id"])
    assert repository.gateway_application_attribution_map(target_id) == before
    assert repository.gateway_application_attribution_map(uuid4()) == []


def test_image_capability_revocation_advances_only_its_own_authorization_version(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    access, unused_refresh, unused_user = prepared(store)
    store.activate(store.grant(access)["id"])
    initial = store.grant(access)
    store.image_key(initial["id"], "image-capability")
    image = store.grant("image-capability", image=True)
    assert image["image_revision"] == initial["image_revision"] + 1
    assert image["gateway_revision"] == initial["gateway_revision"]
    store.remove_image_key(initial["id"])
    current = store.grant(access)
    assert current["image_revision"] == image["image_revision"] + 1
    assert current["gateway_revision"] == initial["gateway_revision"]
    with pytest.raises(HTTPException):
        store.grant("image-capability", image=True)


def test_gateway_revision_tracks_account_changes_but_not_display_updates(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    access, unused_refresh, user_id = prepared(store)
    initial = store.grant(access)
    store.activate(initial["id"])
    with store._connection() as connection:
        connection.execute("UPDATE app_user SET display_name='Renamed' WHERE id=%s", (user_id,))
    assert store.grant(access)["user_revision"] == 1
    with store._connection() as connection:
        connection.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (user_id,))
    with pytest.raises(HTTPException):
        store.grant(access)
    with store._connection() as connection:
        connection.execute("UPDATE app_user SET enabled=TRUE WHERE id=%s", (user_id,))
    assert store.grant(access)["user_revision"] == 3
    with store._connection() as connection:
        connection.execute("UPDATE app_user SET role='member' WHERE id=%s", (user_id,))
    current = store.grant(access)
    assert current["user_revision"] == 4 and current["role"] == "member"
    assert current["gateway_revision"] == 2
    assert current["access_digest"] == initial["access_digest"]


def test_gateway_revision_tracks_refresh_once_and_rejects_replayed_refresh(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    access, refresh, unused_user = prepared(store)
    initial = store.grant(access)
    store.activate(initial["id"])
    next_access, next_refresh = "next-access-" + str(uuid4()), "next-refresh-" + str(uuid4())
    assert store.rotate(
        refresh, "gateway-refresh", next_access, next_refresh, b"result",
    ) == b"result"
    current = store.grant(next_access)
    assert current["gateway_revision"] == 3
    assert store.rotate(refresh, "gateway-refresh", "ignored", "ignored", b"ignored") == b"result"
    assert store.grant(next_access)["gateway_revision"] == 3
    assert store.rotate(refresh, "different-request", "ignored", "ignored", b"ignored") is None
    with store._connection() as connection:
        row = connection.execute(
            "SELECT gateway_revision,revoked FROM client_user_grant WHERE id=%s", (initial["id"],),
        ).fetchone()
    assert row is not None and row["gateway_revision"] == 4 and row["revoked"] is True


def test_reauthentication_requires_a_new_platform_session(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    uid = str(uuid4())
    with store._connection() as c:
        c.execute(
            "INSERT INTO app_user(id,email,role) VALUES(%s,'reauth@example.com','owner')", (uid,)
        )
    store.create_device(uid, uuid4(), "reauth", "reauth-device", "REAL-2222")
    with pytest.raises(HTTPException):
        store.decide(
            "REAL-2222", uid, True, None, "password", datetime.now(UTC) - timedelta(days=1)
        )
    store.decide("REAL-2222", uid, True, None, "password", datetime.now(UTC))


def test_issued_client_authorization_has_exact_access_refresh_and_absolute_deadlines(
    desktop_postgres: ClientUserStore,
) -> None:
    access, _, _ = prepared(desktop_postgres)
    grant = desktop_postgres.grant(access)
    assert grant["access_expires_at"] - grant["created_at"] == timedelta(minutes=15)
    assert grant["refresh_expires_at"] - grant["created_at"] == timedelta(days=7)
    assert grant["expires_at"] - grant["created_at"] == timedelta(days=30)


@pytest.mark.parametrize("remaining_days", [2, 30])
def test_refresh_slides_seven_days_but_never_extends_absolute_authorization(
    desktop_postgres: ClientUserStore, remaining_days: int,
) -> None:
    store = desktop_postgres
    access, refresh, _ = prepared(store)
    grant = store.grant(access)
    absolute_deadline = datetime.now(UTC) + timedelta(days=remaining_days)
    with store._connection() as connection:
        connection.execute(
            "UPDATE client_user_grant SET expires_at=%s,"
            "refresh_expires_at=now()+interval '1 hour' WHERE id=%s",
            (absolute_deadline, grant["id"]),
        )
    next_access, next_refresh = "access-" + str(uuid4()), "refresh-" + str(uuid4())
    store.rotate(refresh, str(uuid4()), next_access, next_refresh, b"result")
    updated = store.grant(next_access)
    renewed_at = updated["access_expires_at"] - timedelta(minutes=15)
    assert updated["expires_at"] == absolute_deadline
    assert updated["refresh_expires_at"] == min(
        absolute_deadline, renewed_at + timedelta(days=7),
    )
    assert updated["id"] == grant["id"]


@pytest.mark.parametrize("expiry_field", ["refresh_expires_at", "expires_at"])
def test_expired_refresh_or_absolute_authorization_cannot_issue_new_tokens(
    desktop_postgres: ClientUserStore, expiry_field: str,
) -> None:
    store = desktop_postgres
    access, refresh, _ = prepared(store)
    grant = store.grant(access)
    with store._connection() as connection:
        connection.execute(
            sql.SQL("UPDATE client_user_grant SET {}=now()-interval '1 second' WHERE id=%s")
            .format(sql.Identifier(expiry_field)), (grant["id"],),
        )
        before = connection.execute(
            "SELECT * FROM client_user_grant WHERE id=%s", (grant["id"],),
        ).fetchone()
    with pytest.raises(HTTPException) as failure:
        store.rotate(refresh, str(uuid4()), "not-issued-access", "not-issued-refresh", b"result")
    assert failure.value.status_code == 400 and failure.value.detail == "invalid_grant"
    with store._connection() as connection:
        after = connection.execute(
            "SELECT * FROM client_user_grant WHERE id=%s", (grant["id"],),
        ).fetchone()
    assert after == before


def test_expired_access_can_refresh_without_reauth_when_refresh_and_grant_are_valid(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    access, refresh, _ = prepared(store)
    grant = store.grant(access)
    with store._connection() as connection:
        connection.execute(
            "UPDATE client_user_grant SET access_expires_at=now()-interval '1 second' WHERE id=%s",
            (grant["id"],),
        )
    with pytest.raises(HTTPException):
        store.grant(access)
    next_access, next_refresh = "access-" + str(uuid4()), "refresh-" + str(uuid4())
    store.rotate(refresh, str(uuid4()), next_access, next_refresh, b"result")
    assert store.grant(next_access)["id"] == grant["id"]


@pytest.mark.parametrize("denial", ["revoked", "disabled"])
def test_revoke_and_account_disable_also_reject_refresh(
    desktop_postgres: ClientUserStore, denial: str,
) -> None:
    store = desktop_postgres
    access, refresh, user_id = prepared(store)
    grant = store.grant(access)
    if denial == "revoked":
        store.revoke(grant["id"])
    else:
        with store._connection() as connection:
            connection.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (user_id,))
    with pytest.raises(HTTPException):
        store.grant(access)
    with pytest.raises(HTTPException) as failure:
        store.rotate(refresh, str(uuid4()), "not-issued-access", "not-issued-refresh", b"result")
    assert failure.value.status_code == 400 and failure.value.detail == "invalid_grant"


def test_refresh_is_idempotent_and_replay_revokes(desktop_postgres: ClientUserStore) -> None:
    store = desktop_postgres
    access, refresh, _ = prepared(store)
    row = store.grant(access)
    result = store.rotate(refresh, "request-1", "next-access", "next-refresh", b"result")
    assert result == b"result"
    assert store.rotate(refresh, "request-1", "ignored", "ignored", b"ignored") == b"result"
    with pytest.raises(HTTPException):
        store.grant(access)
    assert store.grant("next-access")["id"] == row["id"]
    assert store.rotate(refresh, "another-request", "a2", "r2", b"other") is None
    with pytest.raises(HTTPException):
        store.grant("next-access")


def test_activation_conflicts_and_other_installations_survive(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    installation = str(uuid4())
    first, _, uid = prepared(store, installation=installation)
    second, _, _ = prepared(store, installation=installation, user=uid)
    other, _, _ = prepared(store, user=uid)
    first_row = store.grant(first)
    assert store.activate(first_row["id"])["activated"]
    assert store.activate(first_row["id"])["activated"]
    with pytest.raises(HTTPException):
        store.grant(second)
    assert store.grant(other)["user_id"] == __import__("uuid").UUID(uid)


def test_disabled_user_and_image_only_capability(desktop_postgres: ClientUserStore) -> None:
    store = desktop_postgres
    access, _, uid = prepared(store)
    row = store.activate(store.grant(access)["id"])
    store.image_key(row["id"], "image-only")
    assert store.grant("image-only", image=True)["id"] == row["id"]
    with pytest.raises(HTTPException):
        store.grant("image-only")
    with store._connection() as c:
        c.execute("UPDATE app_user SET enabled=FALSE WHERE id=%s", (uid,))
    with pytest.raises(HTTPException):
        store.grant(access)
    with pytest.raises(HTTPException):
        store.grant("image-only", image=True)
