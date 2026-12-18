"""Associate reviewed directory people with verified Entra accounts, never by email."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from ..domain.directory import DirectoryError
from .directory_store import DirectoryConnection


def link_verified_entra_accounts(
    connection: DirectoryConnection,
    *,
    cloud: str,
    tenant_id: UUID,
    object_ids: list[UUID],
    actor_label: str,
    actor_account_id: UUID | None = None,
    job_id: UUID | None = None,
) -> tuple[UUID, ...]:
    """The caller holds the directory state lock and publishes the transaction's changes."""
    matches = connection.execute(
        """SELECT b.object_id,p.id AS person_id,p.organization_id,
             e.app_user_id,department.unit_id AS department_id,
             person_link.app_user_id AS linked_account,account_link.person_id AS linked_person,
             p.status='active' AND NOT p.manual_disabled AND o.status='active'
               AND NOT EXISTS(SELECT 1 FROM directory_external_binding disabled
                 WHERE disabled.person_id=p.id AND disabled.source_disabled) AS active
           FROM directory_external_binding b
           JOIN directory_person p ON p.id=b.person_id
           JOIN directory_organization o ON o.id=p.organization_id
           JOIN app_user_external_identity e ON e.cloud=b.cloud
             AND e.tenant_id=b.tenant_id AND e.object_id=b.object_id
           JOIN app_user a ON a.id=e.app_user_id AND a.enabled AND a.role='member'
           LEFT JOIN directory_account_link person_link ON person_link.person_id=p.id
           LEFT JOIN directory_account_link account_link ON account_link.app_user_id=a.id
           LEFT JOIN LATERAL (
             SELECT m.unit_id FROM directory_membership m WHERE m.person_id=p.id
               AND m.membership_kind='primary_department' AND m.valid_from<=now()
               AND (m.valid_to IS NULL OR m.valid_to>now())
           ) department ON TRUE
           WHERE b.cloud=%s AND b.tenant_id=%s AND b.object_type='user'
             AND b.object_id=ANY(%s)
           ORDER BY a.id,p.id,b.object_id FOR UPDATE OF a,p""",
        (cloud, tenant_id, object_ids),
    ).fetchall()
    if job_id is None and any(not row["active"] for row in matches):
        raise DirectoryError(
            "directory_identity_inactive", "This directory identity is not active", 403,
        )
    people: dict[UUID, dict[str, Any]] = {}
    accounts: dict[UUID, UUID] = {}
    for row in matches:
        if not row["active"]:
            continue
        account, person = row["app_user_id"], row["person_id"]
        if (
            row["linked_account"] not in (None, account)
            or row["linked_person"] not in (None, person)
            or person in people and people[person]["app_user_id"] != account
            or account in accounts and accounts[account] != person
        ):
            raise DirectoryError(
                "account_link_conflict",
                "Verified identity conflicts with an existing account link; "
                "administrator review is required",
            )
        accounts[account] = person
        if row["linked_account"] is None:
            people[person] = row
    if not people:
        return ()
    person_ids = list(people)
    connection.execute(
        """INSERT INTO directory_account_link(person_id,app_user_id,verified_by)
           SELECT person_id,app_user_id,%s
           FROM unnest(%s::uuid[],%s::uuid[]) AS links(person_id,app_user_id)""",
        (actor_label, person_ids, [people[person]["app_user_id"] for person in person_ids]),
    )
    connection.execute(
        """UPDATE directory_person SET revision=revision+1,updated_at=now(),updated_by=%s
           WHERE id=ANY(%s)""",
        (actor_label, person_ids),
    )
    with connection.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO directory_change_audit(
                 entity_type,entity_id,organization_id,department_id,action,
                 actor_account_id,actor_label,source,after_value,reason,job_id)
               VALUES ('person',%s,%s,%s,'account_auto_linked',%s,%s,'entra',%s,%s,%s)""",
            [
                (
                    str(person), row["organization_id"], row["department_id"],
                    actor_account_id, actor_label,
                    Jsonb({"app_user_id": str(row["app_user_id"]), "cloud": cloud,
                           "tenant_id": str(tenant_id), "object_id": str(row["object_id"])}),
                    "Matched verified Entra cloud, tenant and object identity", job_id,
                )
                for person, row in people.items()
            ],
        )
    return tuple(person_ids)
