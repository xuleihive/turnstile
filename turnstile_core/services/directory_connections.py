from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from psycopg.types.json import Jsonb

from ..domain.directory import (
    ConnectionWrite,
    DirectoryError,
    DirectoryPrincipal,
    ExternalBindingWrite,
    GroupMappingsWrite,
    SyncApplyWrite,
    SyncJobWrite,
)
from ..integrations.entra_directory import CLOUD_ENDPOINTS, GraphDirectoryClient
from ..persistence.directory_store import DirectoryConnection, DirectoryStore
from .directory_service import DirectoryService, json_value

GraphFactory = Callable[[dict[str, Any]], GraphDirectoryClient]


def public_connection(value: dict[str, Any]) -> dict[str, Any]:
    return json_value(
        {key: item for key, item in value.items() if key not in {"credential_ref"}}
        | {"credential_configured": bool(value.get("credential_ref"))}
    )


class DirectoryConnectionService:
    def __init__(
        self,
        directory: DirectoryService,
        graph_factory: GraphFactory,
        *,
        sync_enabled: bool,
        deployment_cloud: str = "public",
    ) -> None:
        self.directory = directory
        self.store: DirectoryStore = directory.store
        self.graph_factory = graph_factory
        self.sync_enabled = sync_enabled
        self.deployment_cloud = deployment_cloud

    @staticmethod
    def _connection(connection: DirectoryConnection, connection_id: UUID) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM directory_connection WHERE id=%s FOR UPDATE",
            (connection_id,),
        ).fetchone()
        if row is None:
            raise DirectoryError("connection_not_found", "Directory connection not found", 404)
        return dict(row)

    def connections(self, principal: DirectoryPrincipal) -> list[dict[str, Any]]:
        principal.require_owner()
        self.store.require_ready()
        with self.store.connection() as connection:
            return [
                public_connection(dict(row))
                for row in connection.execute(
                    "SELECT * FROM directory_connection ORDER BY name,id"
                ).fetchall()
            ]

    def _validate_configuration(
        self,
        connection: DirectoryConnection,
        write: ConnectionWrite,
    ) -> None:
        organization = self.directory._entity(connection, "organization", write.organization_id)
        self.directory._active(organization)
        if write.scope == "all_users" and write.default_department_id is not None:
            department = self.directory._entity(connection, "unit", write.default_department_id)
            self.directory._active(department)
            if (
                department["organization_id"] != write.organization_id
                or department["kind"] != "department"
            ):
                raise DirectoryError(
                    "invalid_default_department",
                    "Default department is outside this organization",
                    422,
                )
        if write.authentication_mode == "key_vault_secret":
            parsed = urlparse(write.credential_ref or "")
            if (
                not write.client_id
                or parsed.scheme != "https"
                or not parsed.hostname
                or not parsed.hostname.endswith(CLOUD_ENDPOINTS[self.deployment_cloud][2])
                or parsed.username
                or parsed.password
                or parsed.port not in {None, 443}
                or parsed.query
                or parsed.fragment
                or not parsed.path.startswith("/secrets/")
                or len(parsed.path.strip("/").split("/")) not in {2, 3}
            ):
                raise DirectoryError(
                    "invalid_credential_reference", "Select a Key Vault secret reference", 422
                )
        elif write.credential_ref is not None or write.client_id is not None:
            raise DirectoryError(
                "managed_identity_configuration",
                "System managed identity does not accept application credentials",
                422,
            )

    def create(
        self,
        principal: DirectoryPrincipal,
        write: ConnectionWrite,
        key: str | None,
    ) -> dict[str, Any]:
        principal.require_owner()
        if write.enabled:
            raise DirectoryError(
                "connection_unvalidated", "Validate the connection before enabling it"
            )

        def create(connection: DirectoryConnection) -> dict[str, Any]:
            self._validate_configuration(connection, write)
            row = self.directory._insert(
                connection,
                "directory_connection",
                {
                    **write.model_dump(exclude={"expected_revision", "reason"}),
                    "updated_by": principal.email,
                },
            )
            self.directory._audit(
                connection,
                principal,
                "connection",
                str(row["id"]),
                "created",
                after=public_connection(row),
                organization_id=write.organization_id,
                reason=write.reason,
            )
            return public_connection(row)

        return self.directory._mutate(
            principal,
            "create-connection",
            write.model_dump(),
            create,
            key,
        )

    def update(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
        write: ConnectionWrite,
    ) -> dict[str, Any]:
        principal.require_owner()

        def update(connection: DirectoryConnection) -> dict[str, Any]:
            before = self._connection(connection, connection_id)
            self.directory._revision(before, write)
            if "credential_ref" not in write.model_fields_set:
                write.credential_ref = before["credential_ref"]
            self._validate_configuration(connection, write)
            values = write.model_dump(exclude={"expected_revision", "reason"})
            changed = any(
                values[field] != before[field]
                for field in (
                    "organization_id",
                    "cloud",
                    "tenant_id",
                    "client_id",
                    "credential_ref",
                    "authentication_mode",
                    "scope",
                    "default_department_id",
                    "include_guests",
                )
            )
            if write.enabled and (changed or before["validated_revision"] != before["revision"]):
                raise DirectoryError(
                    "connection_unvalidated", "Validate the revised connection before enabling it"
                )
            row = self.directory._update(
                connection,
                "directory_connection",
                connection_id,
                {
                    **values,
                    "updated_by": principal.email,
                    "validated_revision": (
                        before["revision"] + 1
                        if not changed and before["validated_revision"] == before["revision"]
                        else None
                    ),
                    "validated_at": None if changed else before["validated_at"],
                },
            )
            self.directory._audit(
                connection,
                principal,
                "connection",
                str(connection_id),
                "updated",
                before=public_connection(before),
                after=public_connection(row),
                organization_id=write.organization_id,
                reason=write.reason,
            )
            return public_connection(row)

        return self.directory._mutate(
            principal,
            f"update-connection:{connection_id}",
            write.model_dump(),
            update,
        )

    def mappings(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
    ) -> list[dict[str, Any]]:
        principal.require_owner()
        with self.store.connection() as connection:
            self._connection(connection, connection_id)
            return json_value(
                [
                    dict(row)
                    for row in connection.execute(
                        """SELECT m.*,u.name AS unit_name,u.kind FROM directory_group_mapping m
                   JOIN directory_unit u ON u.id=m.unit_id WHERE m.connection_id=%s
                   ORDER BY u.name,m.group_id""",
                        (connection_id,),
                    ).fetchall()
                ]
            )

    def set_mappings(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
        write: GroupMappingsWrite,
    ) -> dict[str, Any]:
        principal.require_owner()

        def update(connection: DirectoryConnection) -> dict[str, Any]:
            before = self._connection(connection, connection_id)
            self.directory._revision(before, write)
            group_ids = [item.group_id for item in write.items]
            if len(group_ids) != len(set(group_ids)):
                raise DirectoryError(
                    "duplicate_group", "A Group may have only one explicit unit mapping", 422
                )
            for item in write.items:
                unit = self.directory._entity(connection, "unit", item.unit_id)
                self.directory._active(unit)
                if unit["organization_id"] != before["organization_id"]:
                    raise DirectoryError(
                        "mapping_scope", "Group unit is outside the connection organization", 422
                    )
            connection.execute(
                "UPDATE directory_group_mapping SET enabled=FALSE WHERE connection_id=%s",
                (connection_id,),
            )
            for item in write.items:
                connection.execute(
                    """INSERT INTO directory_group_mapping(
                         connection_id,group_id,unit_id,membership_mode,enabled)
                       VALUES (%s,%s,%s,%s,%s) ON CONFLICT(connection_id,group_id) DO UPDATE
                       SET unit_id=EXCLUDED.unit_id,membership_mode=EXCLUDED.membership_mode,
                           enabled=EXCLUDED.enabled,revision=directory_group_mapping.revision+1""",
                    (
                        connection_id,
                        item.group_id,
                        item.unit_id,
                        item.membership_mode,
                        item.enabled,
                    ),
                )
            row = self.directory._update(
                connection,
                "directory_connection",
                connection_id,
                {
                    "validated_revision": None,
                    "validated_at": None,
                    "enabled": False,
                    "updated_by": principal.email,
                },
            )
            self.directory._audit(
                connection,
                principal,
                "connection",
                str(connection_id),
                "group_mappings_updated",
                after={"mappings": write.model_dump(mode="json")["items"]},
                organization_id=before["organization_id"],
                reason=write.reason,
            )
            return public_connection(row)

        return self.directory._mutate(
            principal,
            f"group-mappings:{connection_id}",
            write.model_dump(),
            update,
        )

    def validate(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
    ) -> dict[str, Any]:
        principal.require_owner()
        with self.store.connection() as connection:
            saved = self._connection(connection, connection_id)
            mappings = connection.execute(
                "SELECT * FROM directory_group_mapping WHERE connection_id=%s AND enabled",
                (connection_id,),
            ).fetchall()
        graph = self.graph_factory(saved)
        try:
            if saved["scope"] == "selected_groups" and not mappings:
                raise DirectoryError(
                    "group_selection_required", "Map at least one selected Group", 422
                )
            users = graph.collection("users", {"$select": "id,accountEnabled", "$top": "1"})
            first_user = next(users, None)
            if first_user is not None and not isinstance(first_user.get("accountEnabled"), bool):
                raise DirectoryError(
                    "graph_incomplete_user", "Directory user fields are incomplete", 503
                )
            for mapping in mappings:
                # Validate the actual member and user-detail permissions.
                next(
                    graph.members(
                        mapping["group_id"],
                        transitive=mapping["membership_mode"] == "transitive",
                    ),
                    None,
                )
        finally:
            graph.close()

        def validate(connection: DirectoryConnection) -> dict[str, Any]:
            current = self._connection(connection, connection_id)
            if current["revision"] != saved["revision"]:
                raise DirectoryError("revision_conflict", "Connection changed during validation")
            connection.execute(
                """UPDATE directory_connection SET validated_revision=revision,
                   validated_at=now() WHERE id=%s""",
                (connection_id,),
            )
            return {"id": str(connection_id), "validated": True, "revision": current["revision"]}

        return self.directory._mutate(principal, f"validate:{connection_id}", {}, validate)

    def bind_person(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
        object_id: UUID,
        write: ExternalBindingWrite,
    ) -> dict[str, Any]:
        principal.require_owner()

        def bind(connection: DirectoryConnection) -> dict[str, Any]:
            saved = self._connection(connection, connection_id)
            person = self.directory._person(connection, write.person_id)
            self.directory._revision(person, write)
            stage = connection.execute(
                """SELECT s.payload FROM directory_sync_stage s
                   JOIN directory_sync_job j ON j.id=s.job_id
                   WHERE s.job_id=%s AND s.object_id=%s AND j.connection_id=%s
                     AND j.status='awaiting_review' AND j.connection_revision=%s
                     AND s.conflict_code IN (
                       'explicit_person_binding_required','login_identity_conflict')""",
                (write.job_id, object_id, connection_id, saved["revision"]),
            ).fetchone()
            if stage is None or person["organization_id"] != saved["organization_id"]:
                raise DirectoryError(
                    "binding_candidate_required",
                    "Select a current scoped synchronization conflict",
                )
            object_binding = connection.execute(
                """SELECT * FROM directory_external_binding
                   WHERE cloud=%s AND tenant_id=%s AND object_type='user' AND object_id=%s
                   FOR UPDATE""", (saved["cloud"], saved["tenant_id"], object_id),
            ).fetchone()
            if object_binding is not None and object_binding["connection_id"] != connection_id:
                raise DirectoryError(
                    "identity_owned_by_another_connection",
                    "Identity is already managed by another connection",
                )
            previous_bindings = connection.execute(
                """SELECT * FROM directory_external_binding
                   WHERE person_id=%s AND object_type='user' FOR UPDATE""",
                (write.person_id,),
            ).fetchall()
            if any(row["connection_id"] != connection_id for row in previous_bindings):
                raise DirectoryError(
                    "identity_owned_by_another_connection",
                    "Person is already managed by another connection",
                )
            previous_objects = [row["object_id"] for row in previous_bindings
                                if row["object_id"] != object_id]
            if connection.execute(
                """SELECT 1 FROM directory_sync_source WHERE job_id=%s AND object_id=ANY(%s)
                   AND payload->'profile'->'accountEnabled'='true'::jsonb LIMIT 1""",
                (write.job_id, previous_objects),
            ).fetchone():
                raise DirectoryError(
                    "external_identity_in_use",
                    "The person's existing source identity is still active; "
                    "select a different person",
                )
            login = connection.execute(
                """SELECT e.app_user_id,a.role,a.enabled,
                     a.password_hash IS NOT NULL AS has_password,l.person_id AS linked_person,
                     (SELECT count(*) FROM app_user_external_identity other
                       WHERE other.app_user_id=a.id) AS identity_count
                   FROM app_user_external_identity e JOIN app_user a ON a.id=e.app_user_id
                   LEFT JOIN directory_account_link l ON l.app_user_id=a.id
                   WHERE e.cloud=%s AND e.tenant_id=%s AND e.object_id=%s FOR UPDATE OF e,a""",
                (saved["cloud"], saved["tenant_id"], object_id),
            ).fetchone()
            reassigned = object_binding is not None and (
                object_binding["person_id"] != write.person_id
            )
            if reassigned and (login is None or login["linked_person"] != write.person_id):
                raise DirectoryError(
                    "login_identity_conflict",
                    "Select the person already linked to this console account "
                    "to correct the source binding without transferring the login account",
                )
            if reassigned and object_binding is not None:
                previous_person = self.directory._person(connection, object_binding["person_id"])
                if previous_person["status"] == "active" and not previous_person["manual_disabled"]:
                    raise DirectoryError(
                        "source_person_retirement_required",
                        "Deactivate or archive the original person in Person Status "
                        "before reassigning this source identity",
                    )
            conflicting_login = login is not None and (
                person["app_user_id"] is not None
                and str(login["app_user_id"]) != str(person["app_user_id"])
                or login["linked_person"] not in (None, write.person_id)
            )
            if conflicting_login and not write.bind_login_identity:
                raise DirectoryError(
                    "login_identity_conflict",
                    "This identity already has a console account. Select Bind login identity "
                    "to review and transfer an unlinked, single-identity member account",
                )
            if write.bind_login_identity:
                if saved["cloud"] != "public":
                    raise DirectoryError(
                        "login_cloud_unconfigured",
                        "Sovereign-cloud directory sync does not configure console sign-in",
                    )
                if not person["app_user_id"]:
                    raise DirectoryError(
                        "account_link_required",
                        "Link an existing account before authorizing sign-in",
                    )
                if conflicting_login and login is not None and (
                    login["linked_person"] is not None or login["role"] != "member"
                    or not login["enabled"] or login["has_password"] or login["identity_count"] != 1
                ):
                    raise DirectoryError(
                        "login_identity_conflict",
                        "The console account is linked, disabled, or has other credentials; "
                        "select its existing person or resolve account ownership first",
                    )
            retired_logins = connection.execute(
                """DELETE FROM app_user_external_identity
                   WHERE cloud=%s AND tenant_id=%s AND object_id=ANY(%s) AND app_user_id=%s
                   RETURNING *""",
                (saved["cloud"], saved["tenant_id"], previous_objects, person["app_user_id"]),
            ).fetchall()
            if retired_logins:
                if not write.bind_login_identity:
                    raise DirectoryError(
                        "login_identity_binding_required",
                        "Select Bind login identity when replacing an existing console identity",
                    )
                connection.execute(
                    "DELETE FROM user_session WHERE user_id=%s", (person["app_user_id"],),
                )
            connection.execute(
                """DELETE FROM directory_external_binding
                   WHERE person_id=%s AND connection_id=%s AND object_type='user'""",
                (write.person_id, connection_id),
            )
            connection.execute(
                """INSERT INTO directory_external_binding(
                     connection_id,cloud,tenant_id,object_type,object_id,person_id,
                     source_fields,source_disabled)
                   VALUES (%s,%s,%s,'user',%s,%s,%s,%s)
                   ON CONFLICT(cloud,tenant_id,object_type,object_id) DO UPDATE SET
                     person_id=EXCLUDED.person_id,source_fields=EXCLUDED.source_fields,
                     source_disabled=EXCLUDED.source_disabled,last_seen_at=EXCLUDED.last_seen_at""",
                (
                    connection_id,
                    saved["cloud"],
                    saved["tenant_id"],
                    object_id,
                    write.person_id,
                    Jsonb(stage["payload"]),
                    not stage["payload"]["profile"]["accountEnabled"],
                ),
            )
            if reassigned and object_binding is not None:
                closed_teams = connection.execute(
                    """UPDATE directory_membership SET valid_to=clock_timestamp(),
                         revision=revision+1 WHERE person_id=%s AND membership_kind='team'
                         AND source_key=%s AND valid_to IS NULL""",
                    (object_binding["person_id"], f"entra:{connection_id}"),
                ).rowcount
                self.directory._update(
                    connection, "directory_person", object_binding["person_id"],
                    {"updated_by": principal.email},
                )
                # Cross-person ownership details must remain outside department audit scopes.
                self.directory._audit(
                    connection, principal, "person", str(object_binding["person_id"]),
                    "external_identity_reassigned",
                    before=json_value(dict(object_binding)),
                    after={"person_id": str(write.person_id), "object_id": str(object_id),
                           "source_team_memberships_closed": closed_teams},
                    organization_id=saved["organization_id"], reason=write.reason,
                )
            if write.bind_login_identity:
                connection.execute(
                    """INSERT INTO app_user_external_identity(cloud,tenant_id,object_id,app_user_id)
                       VALUES (%s,%s,%s,%s) ON CONFLICT(cloud,tenant_id,object_id)
                       DO UPDATE SET app_user_id=EXCLUDED.app_user_id""",
                    (saved["cloud"], saved["tenant_id"], object_id, person["app_user_id"]),
                )
                if conflicting_login and login is not None:
                    connection.execute(
                        "UPDATE app_user SET enabled=false WHERE id=%s", (login["app_user_id"],),
                    )
                    connection.execute(
                        "DELETE FROM user_session WHERE user_id=%s", (login["app_user_id"],),
                    )
            connection.execute(
                """UPDATE directory_sync_job SET status='cancelled',completed_at=now()
                   WHERE id=%s""",
                (write.job_id,),
            )
            self.directory._update(
                connection,
                "directory_person",
                write.person_id,
                {"updated_by": principal.email},
            )
            self.directory._audit(
                connection,
                principal,
                "person",
                str(write.person_id),
                "external_identity_bound",
                before={
                    "bindings": [json_value(dict(row)) for row in previous_bindings],
                    "login_identities": [json_value(dict(row)) for row in retired_logins],
                    "replaced_login_account": (
                        str(login["app_user_id"]) if conflicting_login and login else None
                    ),
                },
                after={
                    "cloud": saved["cloud"],
                    "tenant_id": str(saved["tenant_id"]),
                    "object_id": str(object_id),
                    "login_authorized": write.bind_login_identity,
                },
                organization_id=saved["organization_id"],
                department_id=person["department_id"],
                reason=write.reason,
            )
            return {"id": str(write.person_id), "requires_new_preview": True}

        return self.directory._mutate(
            principal,
            f"external-binding:{connection_id}:{object_id}",
            write.model_dump(),
            bind,
        )

    def create_job(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID,
        write: SyncJobWrite,
        key: str,
    ) -> dict[str, Any]:
        principal.require_owner()
        if not self.sync_enabled:
            raise DirectoryError(
                "directory_worker_disabled", "Directory synchronization worker is not enabled", 503
            )
        if not 1 <= len(key) <= 128:
            raise DirectoryError("invalid_idempotency_key", "Invalid idempotency key", 422)
        with self.store.connection() as connection, connection.transaction():
            state = connection.execute(
                "SELECT * FROM directory_control_state FOR UPDATE"
            ).fetchone()
            saved = self._connection(connection, connection_id)
            if (
                not saved["enabled"]
                or saved["validated_revision"] != saved["revision"]
                or state is None
                or state["source"] != "database"
            ):
                raise DirectoryError(
                    "connection_unvalidated", "An enabled validated connection is required"
                )
            existing = connection.execute(
                "SELECT * FROM directory_sync_job WHERE idempotency_key=%s",
                (key,),
            ).fetchone()
            if existing:
                if existing["connection_id"] != connection_id or existing["mode"] != write.mode:
                    raise DirectoryError(
                        "idempotency_conflict", "Sync retry key belongs to another request"
                    )
                return self.public_job(dict(existing))
            if connection.execute(
                """SELECT 1 FROM directory_sync_job WHERE connection_id=%s
                   AND status IN ('queued','running','awaiting_review','applying')""",
                (connection_id,),
            ).fetchone():
                raise DirectoryError(
                    "sync_in_progress", "Review or finish the current synchronization first"
                )
            row = self.directory._insert(
                connection,
                "directory_sync_job",
                {
                    "connection_id": connection_id,
                    "connection_revision": saved["revision"],
                    "directory_version": state["active_version"],
                    "mode": write.mode,
                    "requested_by": principal.email,
                    "idempotency_key": key,
                },
            )
            return self.public_job(row)

    @staticmethod
    def public_job(value: dict[str, Any]) -> dict[str, Any]:
        return json_value(
            {
                key: item
                for key, item in value.items()
                if key
                not in {
                    "checkpoint_ciphertext",
                    "read_progress_ciphertext",
                    "lease_owner",
                    "lease_expires_at",
                    "analysis_cursor",
                }
            }
        )

    def jobs(
        self,
        principal: DirectoryPrincipal,
        connection_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        principal.require_owner()
        with self.store.connection() as connection:
            clause = " WHERE connection_id=%s" if connection_id else ""
            return [
                self.public_job(dict(row))
                for row in connection.execute(
                    f"SELECT * FROM directory_sync_job{clause} ORDER BY created_at DESC LIMIT 100",
                    (connection_id,) if connection_id else (),
                ).fetchall()
            ]

    def job(self, principal: DirectoryPrincipal, job_id: UUID) -> dict[str, Any]:
        principal.require_owner()
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM directory_sync_job WHERE id=%s", (job_id,)
            ).fetchone()
        if row is None:
            raise DirectoryError("sync_not_found", "Synchronization not found", 404)
        return self.public_job(dict(row))

    def changes(
        self,
        principal: DirectoryPrincipal,
        job_id: UUID,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        self.job(principal, job_id)
        with self.store.connection() as connection:
            count = connection.execute(
                "SELECT count(*) AS count FROM directory_sync_stage WHERE job_id=%s",
                (job_id,),
            ).fetchone()
            rows = connection.execute(
                """SELECT object_id,payload,decision,conflict_code FROM directory_sync_stage
                   WHERE job_id=%s ORDER BY object_id LIMIT %s OFFSET %s""",
                (job_id, limit, offset),
            ).fetchall()
        return {"total": count["count"] if count else 0, "items": json_value(rows)}

    def apply_job(
        self,
        principal: DirectoryPrincipal,
        job_id: UUID,
        write: SyncApplyWrite,
    ) -> dict[str, Any]:
        principal.require_owner()
        with self.store.connection() as connection, connection.transaction():
            state = connection.execute(
                "SELECT * FROM directory_control_state FOR UPDATE"
            ).fetchone()
            job = connection.execute(
                "SELECT * FROM directory_sync_job WHERE id=%s FOR UPDATE",
                (job_id,),
            ).fetchone()
            if job is None:
                raise DirectoryError("sync_not_found", "Synchronization not found", 404)
            saved = self._connection(connection, job["connection_id"])
            if (
                state is None
                or write.expected_directory_version != state["active_version"]
                or job["directory_version"] != state["active_version"]
                or saved["revision"] != job["connection_revision"]
            ):
                raise DirectoryError(
                    "preview_stale", "Directory or mapping changed; generate a new preview"
                )
            if job["status"] != "awaiting_review":
                raise DirectoryError(
                    "sync_not_reviewable", "Synchronization is not awaiting review"
                )
            if job["summary"].get("blocking_conflicts", job["summary"].get("conflicts", 0)):
                raise DirectoryError(
                    "sync_conflicts", "Resolve synchronization conflicts before applying"
                )
            if job["preview_expires_at"] is None or job["preview_expires_at"] <= datetime.now(UTC):
                raise DirectoryError(
                    "preview_expired",
                    "Synchronization preview expired; read the source again",
                )
            if job["summary"].get("missing") and not write.approve_missing:
                raise DirectoryError(
                    "missing_approval", "Explicitly approve missing-member changes"
                )
            if job["summary"].get("mass_change") and not write.approve_mass_changes:
                raise DirectoryError(
                    "mass_change_approval", "Explicitly approve a large membership reduction"
                )
            summary = {
                **job["summary"],
                "approved_by": str(principal.account_id),
                "approved_label": principal.email,
                "approve_missing": write.approve_missing,
                "approve_mass_changes": write.approve_mass_changes,
            }
            connection.execute(
                "UPDATE directory_sync_job SET status='applying',summary=%s WHERE id=%s",
                (Jsonb(summary), job_id),
            )
        return self.job(principal, job_id)

    def cancel(self, principal: DirectoryPrincipal, job_id: UUID) -> dict[str, Any]:
        principal.require_owner()
        with self.store.connection() as connection:
            row = connection.execute(
                """UPDATE directory_sync_job SET status='cancelled',completed_at=now(),
                     lease_owner=NULL,lease_expires_at=NULL
                   WHERE id=%s AND status IN ('queued','running','awaiting_review','conflicted')
                   RETURNING *""",
                (job_id,),
            ).fetchone()
        if row is None:
            raise DirectoryError(
                "sync_not_cancellable", "Applied or applying synchronization cannot be cancelled"
            )
        return self.public_job(dict(row))
