"""Validate the combined histories in an owned PostgreSQL, never the deployed database."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from backend import migrate as runner
from backend.services.runtime_service import ModelRuntimeService
from tests.backend.persistence.test_user_settings_migration import (
    ledger,
    seed_history,
)
from tests.backend.persistence.test_user_settings_migration import (
    local_postgres as local_postgres,
)
from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.config import Settings
from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy

MIGRATIONS = REPOSITORY_ROOT / "migrations"
CLIENT_EXTENSIONS = {
    "045_client_user_authorization.up.sql", "046_plugin_download_permissions.up.sql",
}
POST_MERGE_EXTENSIONS = {
    "047_entra_profile_departments.up.sql",
    "048_client_gateway_authorization.up.sql", "049_client_gateway_credentials.up.sql",
    "050_client_gateway_image_authorization.up.sql",
    "051_directory_publisher_work.up.sql",
}
FORK_EXTENSIONS = {
    "035_assistant_api_format.up.sql", "036_models_dev_pricing.up.sql",
    "037_user_settings_profile.up.sql", "038_organization_directory.up.sql",
    "039_menu_permission_groups.up.sql", "040_multiple_menu_permission_groups.up.sql",
    "041_scoped_menu_administrators.up.sql", "042_organization_members.up.sql",
    "043_department_memberships.up.sql", "044_permission_management.up.sql",
    "045_client_user_authorization.up.sql", "046_plugin_download_permissions.up.sql",
}
BUSINESS_TABLES = (
    "app_user", "user_session", "token_usage", "token_budget",
    "directory_organization", "directory_person", "directory_account_link",
    "managed_model", "managed_model_price",
)


def snapshot(info: str) -> dict[str, list[dict[str, Any]]]:
    with psycopg.connect(info) as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        ).fetchall()}
        return {
            table: [row[0] for row in connection.execute(
                sql.SQL("SELECT to_jsonb(record) FROM {} record").format(sql.Identifier(table))
            ).fetchall()]
            for table in BUSINESS_TABLES
            if table in tables
        }


@pytest.mark.parametrize("installation", ["fresh", "fork", "legacy-fork", "upstream", "pr34"])
def test_combined_migrations_preserve_fork_history_and_are_repeatable(
    local_postgres: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installation: str,
) -> None:
    directory = tmp_path / "migrations"
    directory.mkdir()
    settings = Settings(database_url=local_postgres, migrations_dir=directory, production=False)
    monkeypatch.setattr(runner, "get_settings", lambda: settings)
    before: dict[str, list[dict[str, Any]]] = {}
    old_ledger: dict[str, tuple[Any, ...]] = {}
    if installation != "fresh":
        for path in runner.migration_files(MIGRATIONS):
            if installation == "upstream":
                included = path.name not in FORK_EXTENSIONS | POST_MERGE_EXTENSIONS
            elif installation == "pr34":
                included = path.name not in CLIENT_EXTENSIONS | POST_MERGE_EXTENSIONS
            else:
                included = path.name < "009_" or path.name in FORK_EXTENSIONS
                if installation == "legacy-fork" and path.name in CLIENT_EXTENSIONS:
                    included = False
            if included:
                shutil.copy2(path, directory / path.name)
        assert len(runner.migrate()) == {
            "fork": 20, "legacy-fork": 18, "upstream": 34, "pr34": 44,
        }[installation]
        seed_history(local_postgres)
        if installation != "upstream":
            seed_directory_history(local_postgres)
        before = snapshot(local_postgres)
        old_ledger = {row[0]: row for row in ledger(local_postgres)}

    for path in runner.migration_files(MIGRATIONS):
        shutil.copy2(path, directory / path.name)
    applied = runner.migrate()
    assert len(applied) == {
        "fresh": 51, "fork": 31, "legacy-fork": 33, "upstream": 17, "pr34": 7,
    }[installation]
    complete = ledger(local_postgres)
    assert len(complete) == 51
    for row in complete:
        if row[0] in old_ledger:
            assert row == old_ledger[row[0]]
    after = snapshot(local_postgres)
    for table, rows in before.items():
        assert len(after[table]) == len(rows)
        for record in rows:
            assert any(all(saved[key] == value for key, value in record.items())
                       for saved in after[table]), table
    assert runner.migrate() == []
    assert ledger(local_postgres) == complete
    assert snapshot(local_postgres) == after
    repository = PostgreSqlOpsDbProxy(local_postgres)
    try:
        ModelRuntimeService(repository, settings).registry()
    finally:
        repository.close()


def seed_directory_history(local_postgres: str) -> None:
    with psycopg.connect(local_postgres) as connection:
        connection.execute(
            """INSERT INTO directory_organization(id,code,name,updated_by)
               VALUES ('preserved-org','preserved','Preserved organization','merge-test')"""
        )
        person = connection.execute(
            """INSERT INTO directory_person(governance_user_id,display_name,updated_by)
               VALUES ('preserved@example.com','Preserved Person','merge-test') RETURNING id"""
        ).fetchone()
        assert person is not None
        connection.execute(
            """INSERT INTO directory_account_link(person_id,app_user_id,verified_by)
               SELECT %s,id,'merge-test' FROM app_user WHERE email='preserved@example.com'""",
            (person[0],),
        )


@pytest.mark.parametrize("fault", [None, "checksum", "collision"])
def test_explicit_pr35_identity_alignment_preserves_history_and_rejects_conflicts(
    local_postgres: str, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    monkeypatch.setattr(runner, "get_settings", lambda: Settings(
        database_url=local_postgres, migrations_dir=MIGRATIONS,
    ))
    runner.migrate()
    seed_history(local_postgres)
    before_data = snapshot(local_postgres)
    original = {row[0]: row for row in ledger(local_postgres)}
    with psycopg.connect(local_postgres) as connection:
        for previous, target in runner.PR35_MIGRATION_IDENTITIES.items():
            connection.execute(
                "UPDATE schema_migration SET version=%s WHERE version=%s", (previous, target),
            )
        if fault == "checksum":
            connection.execute(
                "UPDATE schema_migration SET checksum=%s WHERE version='009_assistant_api_format'",
                ("0" * 64,),
            )
        elif fault == "collision":
            connection.execute(
                "INSERT INTO schema_migration(version,checksum) "
                "SELECT '035_assistant_api_format',checksum FROM schema_migration "
                "WHERE version='009_assistant_api_format'",
            )
    previous_ledger = ledger(local_postgres)
    if fault is not None:
        with pytest.raises(RuntimeError, match="checksum is not approved|target already exists"):
            runner.align_pr35_identities(apply=True)
        assert ledger(local_postgres) == previous_ledger
        assert snapshot(local_postgres) == before_data
        return
    plan = runner.align_pr35_identities()
    assert dict(plan) == runner.PR35_MIGRATION_IDENTITIES
    assert ledger(local_postgres) == previous_ledger
    assert runner.align_pr35_identities(apply=True) == plan
    assert {row[0]: row for row in ledger(local_postgres)} == original
    assert snapshot(local_postgres) == before_data
    assert runner.align_pr35_identities() == []
    assert runner.migrate() == []


@pytest.mark.parametrize("session_minutes", [3, 15])
@pytest.mark.parametrize("authorization", ["active", "revoked", "disabled"])
def test_queue_upgrade_preserves_only_the_remaining_legacy_token_window(
    local_postgres: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_minutes: int,
    authorization: str,
) -> None:
    directory = tmp_path / "migrations"
    directory.mkdir()
    for path in runner.migration_files(MIGRATIONS):
        if not path.name.startswith("051_"):
            shutil.copy2(path, directory / path.name)
    monkeypatch.setattr(runner, "get_settings", lambda: Settings(
        database_url=local_postgres, migrations_dir=directory,
    ))
    runner.migrate()
    user, grant, installation = uuid4(), uuid4(), uuid4()
    with psycopg.connect(local_postgres) as connection:
        connection.execute(
            "UPDATE directory_control_state SET source='database',phase='fresh_empty_ready'",
        )
        connection.execute(
            "INSERT INTO app_user(id,email,display_name,role) VALUES (%s,%s,'Unit','owner')",
            (user, str(user) + "@example.test"),
        )
        expiry = connection.execute(
            "INSERT INTO client_user_grant(id,user_id,installation_id,method,access_digest,"
            "refresh_digest,access_expires_at,refresh_expires_at,expires_at,activated) "
            "VALUES (%s,%s,%s,'password',%s,%s,now()+make_interval(mins=>%s),"
            "now()+interval '7 days',now()+interval '30 days',true) RETURNING access_expires_at",
            (grant, user, installation, str(grant), str(installation), session_minutes),
        ).fetchone()
        assert expiry is not None
        connection.execute(
            "INSERT INTO client_gateway_binding(grant_id,application_id,source_subscription_id,"
            "subscription_id,gateway_profile_id,apim_subscription_id,primary_key_cipher,"
            "secondary_key_cipher,status) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'active')",
            (grant, uuid4(), uuid4(), uuid4(), uuid4(), "turnstile-user-" + grant.hex,
             b"retained-primary", b"retained-secondary"),
        )
        if authorization == "revoked":
            connection.execute("UPDATE client_user_grant SET revoked=true WHERE id=%s", (grant,))
        elif authorization == "disabled":
            connection.execute("UPDATE app_user SET enabled=false WHERE id=%s", (user,))
    before_data = snapshot(local_postgres)
    before_ledger = ledger(local_postgres)
    shutil.copy2(MIGRATIONS / "051_directory_publisher_work.up.sql", directory)
    assert runner.migrate() == ["051_directory_publisher_work"]
    assert ledger(local_postgres)[:-1] == before_ledger
    assert snapshot(local_postgres) == before_data
    with psycopg.connect(local_postgres) as connection:
        row = connection.execute(
            "SELECT projection_refresh_until,projection_refresh_until<=clock_timestamp()+"
            "interval '5 minutes',primary_key_cipher,secondary_key_cipher "
            "FROM client_gateway_binding WHERE grant_id=%s", (grant,),
        ).fetchone()
        assert row is not None and row[1] is True
        assert row[0] <= expiry[0]
        if session_minutes == 3:
            assert row[0] == expiry[0]
        assert row[2:] == (b"retained-primary", b"retained-secondary")
        assert connection.execute(
            "SELECT work_id FROM publisher_work_delivery WHERE kind='user_gateway'",
        ).fetchone() is None
        connection.execute("SELECT configure_directory_publisher_work(false,false,true)")
        assert connection.execute(
            "SELECT work_id FROM publisher_work_delivery WHERE kind='user_gateway'",
        ).fetchone() == (grant,)
