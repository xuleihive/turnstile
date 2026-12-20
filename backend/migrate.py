from __future__ import annotations

import argparse
import hashlib
import time
from pathlib import Path

import psycopg

from turnstile_core.config import get_settings

CREATE_MIGRATION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migration (
    version TEXT PRIMARY KEY,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

PR35_MIGRATION_IDENTITIES = {
    "009_assistant_api_format": "035_assistant_api_format",
    "010_models_dev_pricing": "036_models_dev_pricing",
    "011_user_settings_profile": "037_user_settings_profile",
    "012_organization_directory": "038_organization_directory",
    "013_menu_permission_groups": "039_menu_permission_groups",
    "014_multiple_menu_permission_groups": "040_multiple_menu_permission_groups",
    "015_scoped_menu_administrators": "041_scoped_menu_administrators",
    "016_organization_members": "042_organization_members",
    "017_department_memberships": "043_department_memberships",
    "018_permission_management": "044_permission_management",
    "019_client_user_authorization": "045_client_user_authorization",
    "020_plugin_download_permissions": "046_plugin_download_permissions",
    "031_entra_profile_departments": "047_entra_profile_departments",
    "032_client_gateway_authorization": "048_client_gateway_authorization",
    "033_client_gateway_credentials": "049_client_gateway_credentials",
    "034_client_gateway_image_authorization": "050_client_gateway_image_authorization",
    "035_publisher_work_delivery": "032_publisher_work_delivery",
    "036_publisher_work_recovery": "033_publisher_work_recovery",
    "037_model_availability_target_recovery": "034_model_availability_target_recovery",
}


def migration_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        raise RuntimeError(f"Migration directory does not exist: {directory}")
    files = sorted(directory.glob("[0-9][0-9][0-9]_*.up.sql"))
    if not files:
        raise RuntimeError(f"Migration directory contains no up migrations: {directory}")
    return files


def migrate() -> list[str]:
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is required to run migrations")
    applied: list[str] = []
    with psycopg.connect(settings.database_url) as connection:
        deadline = time.monotonic() + 120
        while True:
            lock = connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended('turnstile:schema-migration', 0))"
            ).fetchone()
            if lock is not None and lock[0]:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out waiting for another schema migration")
            time.sleep(0.1)
        connection.execute(CREATE_MIGRATION_TABLE)
        for path in migration_files(settings.migrations_dir):
            version = path.name.removesuffix(".up.sql")
            sql = path.read_text()
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            existing = connection.execute(
                "SELECT checksum FROM schema_migration WHERE version = %s", (version,)
            ).fetchone()
            if existing is not None:
                if existing[0] != checksum:
                    raise RuntimeError(f"Migration checksum changed after apply: {version}")
                continue
            with connection.transaction():
                connection.execute(sql)
                connection.execute(
                    "INSERT INTO schema_migration (version, checksum) VALUES (%s, %s)",
                    (version, checksum),
                )
            applied.append(version)
    return applied


def align_pr35_identities(*, apply: bool = False) -> list[tuple[str, str]]:
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is required to align migration identities")
    expected = {
        path.name.removesuffix(".up.sql"): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in migration_files(settings.migrations_dir)
    }
    with psycopg.connect(settings.database_url) as connection:
        if apply:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('turnstile:schema-migration', 0))",
            )
        rows: dict[str, str] = dict(
            connection.execute("SELECT version,checksum FROM schema_migration").fetchall(),
        )
        plan = []
        for version, checksum in rows.items():
            target = PR35_MIGRATION_IDENTITIES.get(version, version)
            if expected.get(target) != checksum:
                raise RuntimeError(f"Migration identity checksum is not approved: {version}")
            if target != version:
                if target in rows:
                    raise RuntimeError(f"Migration identity target already exists: {target}")
                plan.append((version, target))
        plan.sort()
        if apply:
            for previous, target in plan:
                connection.execute(
                    "UPDATE schema_migration SET version=%s WHERE version=%s",
                    (target, previous),
                )
    return plan


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply pending product migrations")
    parser.add_argument("--align-pr35-identities", action="store_true")
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    if arguments.align_pr35_identities:
        for previous, target in align_pr35_identities(apply=arguments.apply):
            print(f"{'aligned' if arguments.apply else 'would align'} {previous} -> {target}")
        return
    if arguments.apply:
        parser.error("--apply requires --align-pr35-identities")
    for version in migrate():
        print(f"applied {version}")


if __name__ == "__main__":
    main()
