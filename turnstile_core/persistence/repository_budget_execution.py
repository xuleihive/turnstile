from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from ..domain.application_access import UsageApplicationAttribution
from ..domain.budget_completion import (
    usd_completion_charge,
    utc_time,
    validate_completion,
    validate_terminal_observation,
)
from ..domain.gateway_targets import UsageGatewayAttribution, UsageGatewayAttributionSource
from ..domain.ledger import (
    BudgetRecoveryApproval,
    BudgetRecoveryApprovalWrite,
    BudgetReservationResolution,
    BudgetReservationResolutionWrite,
    LedgerAdmissionReceipt,
    LedgerAttempt,
    LedgerAttemptIdentity,
    LedgerDispatch,
    LedgerPolicyUpdate,
    LedgerProtocolConflict,
    LedgerRecoveryCursor,
    LedgerScope,
    LedgerScopeSeed,
    LedgerSettlementTask,
)
from ..domain.models import TokenUsageRecord
from .repository_support import budget_usage_cost_sql

_ADMISSION_UPSERT = """
INSERT INTO budget_execution_attempt (
        scope_type, scope_id, period_start, attempt_key, epoch,
        gateway_profile_id, native_gateway_id, correlation_id, model_id,
        admitted_at, reserved_tokens, identity, usage_id, usage_complete, caller_request_id,
        budget_mode, reserved_usd, price_snapshot
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (scope_type, scope_id, period_start, attempt_key) DO UPDATE SET
        usage_id = EXCLUDED.usage_id,
        usage_complete = budget_execution_attempt.usage_complete OR EXCLUDED.usage_complete
WHERE budget_execution_attempt.identity = EXCLUDED.identity
    AND (budget_execution_attempt.usage_id IS NULL
        OR budget_execution_attempt.usage_id = EXCLUDED.usage_id)
    AND budget_execution_attempt.epoch = EXCLUDED.epoch
    AND budget_execution_attempt.reserved_tokens = EXCLUDED.reserved_tokens
    AND budget_execution_attempt.caller_request_id = EXCLUDED.caller_request_id
    AND budget_execution_attempt.budget_mode = EXCLUDED.budget_mode
    AND budget_execution_attempt.reserved_usd IS NOT DISTINCT FROM EXCLUDED.reserved_usd
    AND budget_execution_attempt.price_snapshot IS NOT DISTINCT FROM EXCLUDED.price_snapshot
RETURNING attempt_key
"""


class PostgreSqlBudgetExecutionMixin:
    def _connection(self) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def budget_execution_status(self, scope: LedgerScope) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT epoch, state, budget_mode, policy_revision, policy_applied_revision
                   FROM budget_execution_scope WHERE scope_type = %s AND scope_id = %s
                   AND period_start = %s""",
                (scope.scope_type, scope.scope_id, scope.period_start),
            ).fetchone()
        return dict(row) if row is not None else None

    def active_budget_execution_rollout(self) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT epoch, gateway_profile_ids, admitted_after, prepared_period
                   FROM budget_execution_rollout WHERE state = 'active' AND scope_sync_enabled"""
            ).fetchone()
        return dict(row) if row is not None else None

    def prepare_budget_execution_period(
        self, epoch: UUID, period: date, known_people: Sequence[str],
    ) -> None:
        with self._connection() as connection, connection.transaction():
            rollout = connection.execute(
                """SELECT prepared_period FROM budget_execution_rollout
                   WHERE epoch = %s AND state = 'active' AND scope_sync_enabled FOR UPDATE""",
                (epoch,),
            ).fetchone()
            if rollout is None or rollout["prepared_period"] == period:
                return
            connection.execute(
                """SELECT prepare_budget_execution_scope(kind, identity, %s::date) FROM (
                   SELECT 'person' AS kind, unnest(%s::text[]) AS identity
                   UNION SELECT 'person', scope_id FROM token_budget
                     WHERE scope_type = 'user' AND period_start = %s
                   UNION SELECT 'person', user_id FROM user_model_policy
                   UNION SELECT 'person', email FROM app_user
                   UNION SELECT 'person', user_id FROM token_usage
                     WHERE usage_domain = 'apim' AND user_id LIKE '%%@%%'
                       AND ts >= %s::date - interval '1 month'
                       AND ts < %s::date + interval '1 month'
                   UNION SELECT 'application', id::text FROM gateway_application
                     WHERE NOT system_managed AND status <> 'retired'
                   ) scopes ORDER BY kind, identity""",
                (period, list(known_people), period, period, period),
            )
            connection.execute(
                "UPDATE budget_execution_rollout SET prepared_period = %s WHERE epoch = %s",
                (period, epoch),
            )

    def budget_scope_seed_candidates(
        self, *, limit: int = 16, application_id: UUID | None = None,
    ) -> list[LedgerScopeSeed]:
        with self._connection() as connection, connection.transaction():
            if application_id is not None:
                connection.execute(
                    """SELECT prepare_budget_execution_scope('application', %s,
                       date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date)""",
                    (str(application_id),),
                )
            rows = connection.execute(
                                    """SELECT scope.scope_type, scope.scope_id, scope.period_start,
                                             scope.epoch, scope.state, scope.budget_mode,
                                             scope.seed_confirmed_tokens, scope.seed_confirmed_usd,
                                             scope.seed_checked_at,
                         scope.policy_revision, scope.desired_limit, scope.desired_enforce,
                                                 scope.desired_enabled, scope.desired_usd_limit
                                     FROM budget_execution_scope scope
                   JOIN budget_execution_rollout rollout USING (epoch)
                   WHERE rollout.state = 'active' AND rollout.scope_sync_enabled
                   AND (scope.state = 'prepared' OR %s::uuid IS NOT NULL)
                   AND scope.period_start =
                   date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date
                   AND (%s::uuid IS NULL OR (
                   scope.scope_type = 'application' AND scope.scope_id = %s))
                                     ORDER BY scope.recovery_checked_at, scope.created_at,
                                         scope.scope_type, scope.scope_id
                   LIMIT %s FOR UPDATE OF scope SKIP LOCKED""",
                (application_id, application_id, str(application_id), max(1, min(limit, 32))),
            ).fetchall()
            seeds = []
            for row in rows:
                seed_field = (
                    "seed_confirmed_usd" if row["budget_mode"] == "usd"
                    else "seed_confirmed_tokens"
                )
                seed_value = row[seed_field]
                if seed_value is None:
                    if row["state"] != "prepared":
                        continue
                    seed_expression = (
                        "budget_scope_confirmed_usd(scope_type, scope_id, period_start)"
                        if row["budget_mode"] == "usd"
                        else "budget_scope_confirmed_tokens(scope_type, scope_id, period_start, "
                        "(period_start + interval '1 month')::date)"
                    )
                    selected = connection.execute(
                        f"""UPDATE budget_execution_scope SET {seed_field} = {seed_expression},
                           seed_checked_at = clock_timestamp()
                           WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                             AND epoch = %s AND state = 'prepared' AND {seed_field} IS NULL
                           RETURNING {seed_field}, seed_checked_at""",
                        (row["scope_type"], row["scope_id"], row["period_start"], row["epoch"]),
                    ).fetchone()
                    row = {**row, **selected}
                    seed_value = row[seed_field]
                if seed_value is None:
                    continue
                scope = {name: row[name] for name in ("scope_type", "scope_id", "period_start")}
                seeds.append(LedgerScopeSeed.model_validate({
                    "summary": {"epoch": row["epoch"], "scope": scope, "token_limit": 0,
                        "enforce": True, "enabled": False,
                        "budget_mode": row["budget_mode"],
                        "usd_limit": Decimal(0) if row["budget_mode"] == "usd" else None,
                        "confirmed_tokens": row["seed_confirmed_tokens"] or 0,
                        "confirmed_usd": row["seed_confirmed_usd"] or Decimal(0),
                        "updated_at": row["seed_checked_at"]},
                    "policy": {"scope": scope, "epoch": row["epoch"],
                        "revision": row["policy_revision"], "token_limit": row["desired_limit"],
                        "budget_mode": row["budget_mode"],
                        "usd_limit": row["desired_usd_limit"],
                        "enforce": row["desired_enforce"], "enabled": row["desired_enabled"]},
                    "active": row["state"] == "active",
                }))
        return seeds

    def activate_budget_scope_seed(self, seed: LedgerScopeSeed) -> None:
        scope = seed.summary.scope
        is_usd = seed.summary.budget_mode == "usd"
        balance_column = "seed_confirmed_usd" if is_usd else "seed_confirmed_tokens"
        opening_balance = seed.summary.confirmed_usd if is_usd else seed.summary.confirmed_tokens
        with self._connection() as connection:
            result = connection.execute(
                f"""UPDATE budget_execution_scope scope SET state = 'active'
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND epoch = %s AND state IN ('prepared', 'active')
                     AND budget_mode = %s AND {balance_column} = %s
                     AND seed_checked_at = %s
                     AND EXISTS (SELECT 1 FROM budget_execution_rollout rollout
                       WHERE rollout.epoch = scope.epoch AND rollout.state = 'active'
                         AND rollout.scope_sync_enabled)
                   RETURNING epoch""",
                (scope.scope_type, scope.scope_id, scope.period_start, seed.summary.epoch,
                 seed.summary.budget_mode, opening_balance,
                 seed.summary.updated_at),
            ).fetchone()
        if result is None:
            raise ValueError("Execution scope activation was fenced or its opening balance changed")

    def defer_budget_scope_seed(self, scope: LedgerScope) -> None:
        with self._connection() as connection:
            connection.execute(
                """UPDATE budget_execution_scope SET recovery_checked_at = clock_timestamp()
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND state = 'prepared'""",
                (scope.scope_type, scope.scope_id, scope.period_start),
            )

    @staticmethod
    def _write_execution_receipts(
        connection: Any,
        record: TokenUsageRecord,
        usage_id: str,
        application: UsageApplicationAttribution | None,
        gateway: UsageGatewayAttribution | None,
        receipts: Sequence[LedgerAdmissionReceipt],
        usage_complete: bool,
        terminal_observation: dict[str, Any] | None = None,
    ) -> None:
        observed = (
            validate_terminal_observation(terminal_observation)
            if terminal_observation is not None else None
        )
        if observed is not None and (
            not receipts or usage_complete or not record.estimated or gateway is None
            or gateway.attribution_source != {
                "apim": UsageGatewayAttributionSource.EVENT_HUB,
                "observer": UsageGatewayAttributionSource.OBSERVER,
            }[observed["source"]]
            or observed["rejection"]["status_code"] != record.status_code
        ):
            raise ValueError("Terminal observations require trusted incomplete-usage attribution")
        if receipts:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("execution-ack:" + (record.request_id or ""),),
            )
        seen = set()
        for receipt in receipts:
            identity, scope = receipt.identity, receipt.identity.scope
            key = (scope.scope_type, scope.scope_id, scope.period_start)
            expected_scope = (
                record.user_id
                if scope.scope_type == "person"
                else str(application.application_id)
                if application is not None
                else None
            )
            if (
                key in seen
                or scope.scope_id != expected_scope
                or identity.model_id != record.model_id
                or identity.correlation_id != record.correlation_id
                or gateway is None
                or identity.gateway_profile_id != gateway.apim_target_id
                or identity.native_gateway_id != gateway.native_gateway_id
            ):
                raise ValueError(
                    "Budget execution receipt does not match trusted usage attribution"
                )
            seen.add(key)
            state = connection.execute(
                """SELECT epoch, state, admitted_after FROM budget_execution_scope
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s FOR SHARE""",
                key,
            ).fetchone()
            if (
                state is None
                or state["epoch"] != receipt.epoch
                or state["state"] not in {"active", "draining"}
                or identity.admitted_at < state["admitted_after"]
            ):
                raise ValueError("Budget execution scope is not active for this admission")
            values = (*key, identity.attempt_key)
            prior = connection.execute(
                     """SELECT identity, epoch, reserved_tokens,
                               budget_mode, reserved_usd, price_snapshot
                         FROM budget_execution_attempt
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND attempt_key = %s FOR UPDATE""",
                values,
            ).fetchone()
            identity_json = identity.model_dump(mode="json")
            if prior is not None and (
                prior["identity"] != identity_json
                or prior["epoch"] != receipt.epoch
                or prior["reserved_tokens"] != receipt.reserved_tokens
                or prior["budget_mode"] != receipt.budget_mode
                or prior["reserved_usd"] != receipt.reserved_usd
                or prior["price_snapshot"] != (
                    receipt.price_snapshot.model_dump(mode="json")
                    if receipt.price_snapshot is not None else None
                )
            ):
                raise ValueError("Budget execution admission is immutable")
            inserted = connection.execute(
                _ADMISSION_UPSERT,
                (
                    *values,
                    receipt.epoch,
                    identity.gateway_profile_id,
                    identity.native_gateway_id,
                    identity.correlation_id,
                    identity.model_id,
                    identity.admitted_at,
                    receipt.reserved_tokens,
                    Jsonb(identity_json),
                    usage_id,
                    usage_complete,
                    record.request_id,
                    receipt.budget_mode,
                    receipt.reserved_usd,
                    Jsonb(receipt.price_snapshot.model_dump(mode="json"))
                    if receipt.price_snapshot is not None else None,
                ),
            ).fetchone()
            if inserted is None:
                raise ValueError("Concurrent admission conflicts with immutable execution receipt")
            if record.provider_outcome is not None:
                connection.execute(
                    """UPDATE budget_execution_attempt SET stream_coordinated = TRUE
                       WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                         AND attempt_key = %s AND NOT stream_coordinated""", values,
                )
            if observed is not None:
                if utc_time(observed["observed_at"]) < identity.admitted_at:
                    raise ValueError("Terminal observation cannot precede admission")
                connection.execute(
                    """INSERT INTO budget_execution_observation (
                       scope_type, scope_id, period_start, attempt_key, source,
                       observation_sha256, observed_at, observation
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (*values, observed["source"], observed["rejection"]["observation_sha256"],
                     observed["observed_at"], Jsonb(observed)),
                )
            if (usage_complete and not record.estimated and record.ingest_error is None
                    and record.provider_outcome is None):
                connection.execute(
                    """SELECT queue_budget_execution_evidence(
                         execution, %s, 3::smallint, %s, %s
                       ) FROM budget_execution_attempt execution
                       WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                         AND attempt_key = %s""",
                    (
                        f"{gateway.attribution_source.value}:{record.id}",
                        record.input_tokens + record.cached_tokens + record.output_tokens,
                        record.ts,
                        *values,
                    ),
                )

            connection.execute(
                """SELECT enqueue_budget_execution_ack(execution)
                   FROM budget_execution_attempt execution
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND attempt_key = %s""",
                values,
            )

    def budget_recovery_scopes(self, limit: int = 8) -> list[LedgerRecoveryCursor]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT scope_type, scope_id, period_start, epoch, recovery_next_partition,
                   recovery_next_row, recovery_version FROM budget_execution_scope
                   WHERE state IN ('active', 'draining') ORDER BY recovery_checked_at, scope_type,
                   scope_id, period_start LIMIT %s""",
                (max(1, min(limit, 32)),),
            ).fetchall()
        return [
            LedgerRecoveryCursor.model_validate(
                {
                    "scope": {
                        "scope_type": row["scope_type"],
                        "scope_id": row["scope_id"],
                        "period_start": row["period_start"],
                    },
                    "epoch": row["epoch"],
                    "next_partition": row["recovery_next_partition"],
                    "next_row": row["recovery_next_row"],
                    "version": row["recovery_version"],
                }
            )
            for row in rows
        ]

    def advance_budget_recovery(
        self,
        cursor: LedgerRecoveryCursor,
        next_partition: str | None,
        next_row: str | None,
    ) -> bool:
        scope = cursor.scope
        with self._connection() as connection:
            row = connection.execute(
                """UPDATE budget_execution_scope SET recovery_next_partition = %s,
                   recovery_next_row = %s, recovery_version = recovery_version + 1,
                   recovery_checked_at = clock_timestamp()
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND epoch = %s AND recovery_version = %s RETURNING epoch""",
                (
                    next_partition,
                    next_row,
                    scope.scope_type,
                    scope.scope_id,
                    scope.period_start,
                    cursor.epoch,
                    cursor.version,
                ),
            ).fetchone()
        return row is not None

    def register_budget_dispatch(self, dispatch: LedgerDispatch) -> None:
        with self._connection() as connection, connection.transaction():
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("execution-ack:" + dispatch.caller_request_id,),
            )
            usage_ids: set[str | None] = set()
            for receipt in dispatch.receipts:
                identity, scope = receipt.identity, receipt.identity.scope
                key = (scope.scope_type, scope.scope_id, scope.period_start)
                state = connection.execute(
                    """SELECT epoch, state, admitted_after FROM budget_execution_scope
                       WHERE scope_type = %s AND scope_id = %s AND period_start = %s FOR SHARE""",
                    key,
                ).fetchone()
                if (
                    state is None
                    or state["epoch"] != receipt.epoch
                    or state["state"] not in {"active", "draining"}
                    or identity.admitted_at < state["admitted_after"]
                ):
                    raise ValueError(
                        "Recovered dispatch does not belong to an active execution epoch"
                    )
                connection.execute(
                    """INSERT INTO budget_execution_attempt (
                       scope_type, scope_id, period_start, epoch, attempt_key,
                       gateway_profile_id, native_gateway_id, correlation_id, caller_request_id,
                       model_id, admitted_at, reserved_tokens, identity,
                       budget_mode, reserved_usd, price_snapshot
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (scope_type, scope_id, period_start, attempt_key) DO NOTHING""",
                    (
                        *key,
                        receipt.epoch,
                        identity.attempt_key,
                        identity.gateway_profile_id,
                        identity.native_gateway_id,
                        identity.correlation_id,
                        dispatch.caller_request_id,
                        identity.model_id,
                        identity.admitted_at,
                        receipt.reserved_tokens,
                        Jsonb(identity.model_dump(mode="json")),
                        receipt.budget_mode,
                        receipt.reserved_usd,
                        Jsonb(receipt.price_snapshot.model_dump(mode="json"))
                        if receipt.price_snapshot is not None else None,
                    ),
                )
                prior = connection.execute(
                    """SELECT identity, epoch, reserved_tokens, caller_request_id, usage_id,
                              budget_mode, reserved_usd, price_snapshot
                       FROM budget_execution_attempt WHERE scope_type = %s AND scope_id = %s
                       AND period_start = %s AND attempt_key = %s FOR UPDATE""",
                    (*key, identity.attempt_key),
                ).fetchone()
                if (
                    prior["identity"] != identity.model_dump(mode="json")
                    or prior["epoch"] != receipt.epoch
                    or prior["reserved_tokens"] != receipt.reserved_tokens
                    or prior["caller_request_id"] != dispatch.caller_request_id
                    or prior["budget_mode"] != receipt.budget_mode
                    or prior["reserved_usd"] != receipt.reserved_usd
                    or prior["price_snapshot"] != (
                        receipt.price_snapshot.model_dump(mode="json")
                        if receipt.price_snapshot is not None else None
                    )
                ):
                    raise ValueError("Recovered dispatch conflicts with immutable admission")
                if dispatch.counting_basis.get("responses_stream") is True:
                    usage_ids.add(prior["usage_id"])
                    connection.execute(
                        """UPDATE budget_execution_attempt SET stream_coordinated = TRUE
                           WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                             AND attempt_key = %s AND NOT stream_coordinated""",
                        (*key, identity.attempt_key),
                    )
            if len(usage_ids) > 1:
                raise ValueError("Recovered dispatch differs from the original stream admission")
            if dispatch.state == "dispatching":
                members = Jsonb([receipt.model_dump(mode="json") for receipt in dispatch.receipts])
                connection.execute(
                    """INSERT INTO budget_execution_dispatch (id, caller_request_id, receipts)
                       VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                    (dispatch.owner, dispatch.caller_request_id, members),
                )
                group = connection.execute(
                    """SELECT id FROM budget_execution_dispatch WHERE id = %s
                       AND caller_request_id = %s AND receipts = %s""",
                    (dispatch.owner, dispatch.caller_request_id, members),
                ).fetchone()
                if group is None:
                    raise ValueError("Recovered dispatch conflicts with immutable scope membership")
                for receipt in dispatch.receipts:
                    identity, scope = receipt.identity, receipt.identity.scope
                    linked = connection.execute(
                        """UPDATE budget_execution_attempt SET dispatch_id = %s
                           WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                             AND attempt_key = %s AND epoch = %s AND identity = %s
                             AND caller_request_id = %s AND reserved_tokens = %s
                             AND (dispatch_id IS NULL OR dispatch_id = %s) RETURNING attempt_key""",
                        (dispatch.owner, scope.scope_type, scope.scope_id, scope.period_start,
                         identity.attempt_key, receipt.epoch,
                         Jsonb(identity.model_dump(mode="json")),
                         dispatch.caller_request_id, receipt.reserved_tokens, dispatch.owner),
                    ).fetchone()
                    if linked is None:
                        raise ValueError("Execution already belongs to another immutable dispatch")
            for receipt in dispatch.receipts:
                identity, scope = receipt.identity, receipt.identity.scope
                connection.execute(
                    """SELECT enqueue_budget_execution_ack(execution)
                       FROM budget_execution_attempt execution
                       WHERE scope_type = %s AND scope_id = %s
                       AND period_start = %s AND attempt_key = %s""",
                    (scope.scope_type, scope.scope_id, scope.period_start, identity.attempt_key),
                )

    def pending_budget_completions(
        self, limit: int = 8, *, usage_id: str | None = None,
    ) -> list[LedgerAdmissionReceipt]:
        with self._connection() as connection:
            rows = connection.execute(
                     """SELECT execution.identity, execution.epoch, execution.reserved_tokens,
                                  execution.budget_mode, execution.reserved_usd,
                                  execution.price_snapshot
                   FROM budget_execution_attempt execution LEFT JOIN budget_settlement_task task
                   USING (scope_type, scope_id, period_start, attempt_key)
                         WHERE (task.id IS NULL OR task.evidence_rank < 3
                                OR (task.evidence_key = 'stream-total:' || execution.usage_id
                                    AND execution.usage_complete))
                            AND execution.deferred_stream_accounting_at IS NULL
                            AND (%s::text IS NULL OR execution.usage_id = %s)
                   ORDER BY execution.completion_checked_at, execution.created_at LIMIT %s""",
                     (usage_id, usage_id, max(1, min(limit, 32))),
            ).fetchall()
        return [LedgerAdmissionReceipt.model_validate(row) for row in rows]

    def stream_completion_context(
        self, receipt: LedgerAdmissionReceipt, *, observed_stream: bool = False,
    ) -> tuple[UUID | None, str, list[LedgerAdmissionReceipt], dict[str, Any] | None] | None:
        identity, scope = receipt.identity, receipt.identity.scope
        with self._connection() as connection:
            row = connection.execute(
                """SELECT dispatch.id, execution.caller_request_id, dispatch.receipts,
                       execution.usage_id, usage.verified_stream_total,
                       CASE WHEN execution.usage_complete AND NOT usage.estimated
                            AND usage.verified_stream_total IS NOT NULL
                       THEN jsonb_build_object('source', 'observer',
                            'observed_at', usage.stream_evidence_updated_at,
                            'input_tokens', usage.input_tokens,
                            'cached_tokens', usage.cached_tokens,
                            'cache_write_tokens', usage.cache_write_tokens,
                            'output_tokens', usage.output_tokens,
                            'total_tokens', usage.verified_stream_total) END AS candidate
                   FROM budget_execution_attempt execution
                   LEFT JOIN budget_execution_dispatch dispatch
                     ON dispatch.id = execution.dispatch_id
                   LEFT JOIN token_usage usage ON usage.id = execution.usage_id
                   WHERE (execution.stream_coordinated OR %s)
                     AND (dispatch.id IS NULL OR execution.usage_id IS NULL OR
                          jsonb_array_length(dispatch.receipts) = (
                              SELECT count(*) FROM budget_execution_attempt member
                              WHERE member.usage_id = execution.usage_id
                                AND member.dispatch_id = dispatch.id))
                     AND execution.scope_type = %s AND execution.scope_id = %s
                     AND execution.period_start = %s AND execution.attempt_key = %s
                     AND execution.epoch = %s""",
                (observed_stream, scope.scope_type, scope.scope_id, scope.period_start,
                 identity.attempt_key, receipt.epoch),
            ).fetchone()
            if row is None:
                return None
            if row["id"] is None:
                if not observed_stream and row["verified_stream_total"] is None:
                    return None
                # The stream can finish before the periodic dispatch scan reaches this row.
                row["receipts"] = connection.execute(
                    """SELECT identity, epoch, reserved_tokens, budget_mode, reserved_usd,
                              price_snapshot FROM budget_execution_attempt
                       WHERE usage_id = %s AND attempt_key = %s AND caller_request_id = %s
                       ORDER BY scope_type = 'person' DESC""",
                    (row["usage_id"], identity.attempt_key, row["caller_request_id"]),
                ).fetchall()
        return (
            row["id"], row["caller_request_id"],
            [LedgerAdmissionReceipt.model_validate(value) for value in row["receipts"]],
            row["candidate"],
        )

    def record_stream_completion(
        self, receipt: LedgerAdmissionReceipt, attempt: LedgerAttempt,
    ) -> None:
        identity, scope = receipt.identity, receipt.identity.scope
        key = (scope.scope_type, scope.scope_id, scope.period_start, identity.attempt_key)
        with self._connection() as connection, connection.transaction():
            registered = connection.execute(
                """SELECT price_snapshot, reserved_usd, budget_mode, reserved_tokens,
                          identity, epoch
                   FROM budget_execution_attempt
                   WHERE scope_type = %s AND scope_id = %s
                     AND period_start = %s AND attempt_key = %s
                   FOR UPDATE""", key,
            ).fetchone()
            if registered is None or LedgerAdmissionReceipt.model_validate(registered) != receipt:
                raise LedgerProtocolConflict("Stream completion has a different registered receipt")
            if (attempt.identity != identity or attempt.epoch != receipt.epoch
                    or attempt.reserved_tokens != receipt.reserved_tokens
                    or attempt.budget_mode != receipt.budget_mode
                    or attempt.reserved_usd != receipt.reserved_usd
                    or attempt.price_snapshot != receipt.price_snapshot):
                raise LedgerProtocolConflict("Table stream accounting differs from its admission")
            connection.execute(
                """UPDATE budget_execution_attempt SET stream_coordinated = TRUE
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND attempt_key = %s AND NOT stream_coordinated""", key,
            )
            if attempt.deferred_stream_completion is not None:
                connection.execute(
                    """UPDATE budget_execution_attempt SET deferred_stream_accounting_at = now()
                       WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                         AND attempt_key = %s AND deferred_stream_accounting_at IS NULL""", key,
                )
                return
            if not attempt.stream_completion_applied or attempt.completion_evidence is None:
                raise LedgerProtocolConflict("Stream completion has not been applied by Table")
            evidence = validate_completion(attempt.completion_evidence)
            price = (receipt.price_snapshot.model_dump(mode="json")
                     if receipt.price_snapshot else None)
            amount = usd_completion_charge(price, evidence) if price is not None else None
            if attempt.actual_tokens != evidence["total_tokens"] or attempt.actual_usd != amount:
                raise LedgerProtocolConflict("Table stream charge differs from the retained usage")
            evidence_key = "stream-" + str(attempt.evidence_key)
            record = connection.execute(
                """INSERT INTO budget_execution_evidence (
                       scope_type, scope_id, period_start, attempt_key, evidence_key,
                       evidence_rank, total_tokens, observed_at, actual_usd, price_snapshot,
                       stream_completion
                   ) VALUES (%s,%s,%s,%s,%s,3,%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING RETURNING id""",
                (*key, evidence_key, attempt.actual_tokens, evidence["observed_at"], amount,
                 Jsonb(price) if price is not None else None, Jsonb(evidence)),
            ).fetchone()
            if record is None:
                return
            task = connection.execute(
                """INSERT INTO budget_settlement_task AS stored (
                       scope_type, scope_id, period_start, attempt_key, selected_evidence_id,
                       evidence_rank, evidence_key, total_tokens, actual_usd, price_snapshot,
                       revision, applied_revision, applied_at
                   ) VALUES (%s,%s,%s,%s,%s,3,%s,%s,%s,%s,1,1,clock_timestamp())
                   ON CONFLICT (scope_type, scope_id, period_start, attempt_key) DO UPDATE SET
                       selected_evidence_id = EXCLUDED.selected_evidence_id,
                       evidence_rank = 3, evidence_key = EXCLUDED.evidence_key,
                       total_tokens = EXCLUDED.total_tokens, actual_usd = EXCLUDED.actual_usd,
                       price_snapshot = EXCLUDED.price_snapshot,
                       revision = stored.revision + 1, applied_revision = stored.revision + 1,
                       applied_at = clock_timestamp(), updated_at = clock_timestamp(),
                       lease_token = NULL, lease_until = NULL, last_error = NULL
                   WHERE stored.evidence_rank < 3 OR (
                       stored.evidence_key = 'stream-total:' || (
                           SELECT usage_id FROM budget_execution_attempt
                           WHERE (scope_type, scope_id, period_start, attempt_key) = (%s,%s,%s,%s))
                       AND stored.total_tokens = EXCLUDED.total_tokens)
                   RETURNING id""",
                (*key, record["id"], evidence_key, attempt.actual_tokens, amount,
                 Jsonb(price) if price is not None else None, *key),
            ).fetchone()
            if task is None:
                raise LedgerProtocolConflict("Stream receipt conflicts with an earlier exact task")

    def budget_terminal_observations(
        self, receipt: LedgerAdmissionReceipt,
    ) -> list[dict[str, Any]]:
        identity, scope = receipt.identity, receipt.identity.scope
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT observation.observation
                   FROM budget_execution_observation observation
                   JOIN budget_execution_attempt execution
                     USING (scope_type, scope_id, period_start, attempt_key)
                   WHERE scope_type = %s AND scope_id = %s
                     AND period_start = %s AND attempt_key = %s
                     AND execution.identity = %s AND execution.epoch = %s
                     AND execution.reserved_tokens = %s
                   ORDER BY observation.observed_at, observation.source
                   LIMIT 3""",
                (scope.scope_type, scope.scope_id, scope.period_start,
                 identity.attempt_key, Jsonb(identity.model_dump(mode="json")),
                 receipt.epoch, receipt.reserved_tokens),
            ).fetchall()
        return [validate_terminal_observation(row["observation"]) for row in rows]

    def record_budget_completion(
        self,
        receipt: LedgerAdmissionReceipt,
        completion: dict[str, Any] | None,
        *, checked_stream: bool = False,
    ) -> bool:
        identity, scope = receipt.identity, receipt.identity.scope
        key = (scope.scope_type, scope.scope_id, scope.period_start, identity.attempt_key)
        evidence = validate_completion(completion) if completion is not None else None
        found = evidence is not None
        with self._connection() as connection, connection.transaction():
            current = connection.execute(
                """SELECT identity, epoch, reserved_tokens FROM budget_execution_attempt
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND attempt_key = %s FOR UPDATE""",
                key,
            ).fetchone()
            if (
                current is None
                or current["identity"] != identity.model_dump(mode="json")
                or current["epoch"] != receipt.epoch
                or current["reserved_tokens"] != receipt.reserved_tokens
            ):
                raise ValueError("Recovered completion does not match its registered admission")
            if evidence is not None:
                rejected = "rejection" in evidence
                connection.execute(
                    """SELECT queue_budget_execution_evidence(execution, %s, %s::smallint, %s, %s)
                       FROM budget_execution_attempt execution WHERE scope_type = %s
                       AND scope_id = %s AND period_start = %s AND attempt_key = %s""",
                    (
                        ("rejection:" if rejected else "completion:") + identity.attempt_key,
                        2 if rejected else 3,
                        evidence["total_tokens"],
                        evidence["observed_at"],
                        *key,
                    ),
                )
            elif checked_stream and receipt.budget_mode == "tokens":
                # A terminal provider total settles tokens without inventing price buckets.
                found = connection.execute(
                    """SELECT queue_budget_execution_evidence(
                           execution, 'stream-total:' || usage.id, 3::smallint,
                           usage.verified_stream_total, usage.stream_evidence_updated_at)
                       FROM budget_execution_attempt execution
                       JOIN token_usage usage ON usage.id = execution.usage_id
                       WHERE (execution.scope_type, execution.scope_id,
                              execution.period_start, execution.attempt_key) = (%s,%s,%s,%s)
                         AND execution.budget_mode = 'tokens' AND execution.stream_coordinated
                         AND execution.dispatch_id IS NOT NULL AND NOT execution.usage_complete
                         AND usage.provider_outcome IN ('completed','incomplete','failed')
                         AND usage.verified_stream_total IS NOT NULL
                         AND usage.stream_evidence_updated_at IS NOT NULL
                         AND usage.stream_started_at BETWEEN
                             execution.admitted_at - interval '1 minute'
                             AND execution.admitted_at + interval '20 minutes'
                         AND usage.correlation_id = execution.correlation_id
                         AND usage.model_id = execution.model_id""",
                    key,
                ).fetchone() is not None
            connection.execute(
                """UPDATE budget_execution_attempt SET completion_checked_at = clock_timestamp()
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                   AND attempt_key = %s""",
                key,
            )
            return found

    def budget_reservation_receipts(
        self, scope: LedgerScope, *, limit: int = 20, include_resolved: bool = False,
    ) -> list[LedgerAdmissionReceipt]:
        with self._connection() as connection:
            rows = connection.execute(
                     """SELECT execution.identity, execution.epoch, execution.reserved_tokens,
                                  execution.budget_mode, execution.reserved_usd,
                                  execution.price_snapshot
                   FROM budget_execution_attempt execution
                   LEFT JOIN budget_settlement_task task
                                         USING (scope_type, scope_id, period_start, attempt_key)
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND (execution.dispatch_id IS NOT NULL OR execution.usage_id IS NOT NULL)
                     AND (%s OR task.id IS NULL OR task.applied_revision < task.revision
                          OR (task.evidence_rank <> 3
                              AND task.evidence_key NOT LIKE 'rejection:%%'
                              AND task.evidence_key NOT LIKE 'resolution:%%'))
                   ORDER BY execution.admitted_at DESC, execution.attempt_key LIMIT %s""",
                (scope.scope_type, scope.scope_id, scope.period_start,
                 include_resolved, max(1, min(limit, 20))),
            ).fetchall()
        return [LedgerAdmissionReceipt.model_validate(row) for row in rows]

    def set_budget_recovery(
        self, write: BudgetRecoveryApprovalWrite, actor: str,
    ) -> BudgetRecoveryApproval:
        scope = write.scope
        key = (scope.scope_type, scope.scope_id, scope.period_start, write.epoch)
        with self._connection() as connection, connection.transaction():
            current = connection.execute(
                """SELECT state, budget_mode FROM budget_execution_scope
                   WHERE (scope_type, scope_id, period_start, epoch) = (%s,%s,%s,%s)
                   FOR UPDATE""", key,
            ).fetchone()
            if current is None or (write.max_tokens and (
                current["state"] != "active" or current["budget_mode"] != "tokens"
            )):
                raise LedgerProtocolConflict("Recovery requires an active token budget epoch")
            connection.execute(
                """INSERT INTO budget_stream_recovery_approval
                   (id, scope_type, scope_id, period_start, epoch, admitted_from, max_tokens,
                    accepts_late_usage, actor) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO NOTHING""",
                (write.id, *key, write.admitted_from, write.max_tokens,
                 write.accepts_late_usage, actor),
            )
            saved = connection.execute(
                """SELECT id, jsonb_build_object('scope_type', scope_type, 'scope_id', scope_id,
                          'period_start', period_start) AS scope, epoch, admitted_from, max_tokens,
                          accepts_late_usage, actor, approved_at
                   FROM budget_stream_recovery_approval WHERE id = %s""", (write.id,),
            ).fetchone()
            approval = BudgetRecoveryApproval.model_validate(saved)
            if approval != BudgetRecoveryApproval(
                **write.model_dump(), actor=actor, approved_at=approval.approved_at,
            ):
                raise LedgerProtocolConflict("Recovery approval identity conflicts")
            return approval

    def approved_stream_candidates(self, limit: int) -> list[tuple[UUID, LedgerAdmissionReceipt]]:
        with self._connection() as connection, connection.transaction():
            connection.execute("SET LOCAL statement_timeout = '5s'")
            rows = connection.execute(
                """SELECT recovery_id, identity, epoch, reserved_tokens
                   FROM budget_stream_recovery_candidate
                   ORDER BY completion_checked_at, admitted_at, attempt_key LIMIT %s""",
                (max(1, min(limit, 32)),),
            ).fetchall()
        return [
            (row["recovery_id"], LedgerAdmissionReceipt(
                identity=row["identity"], epoch=row["epoch"],
                reserved_tokens=row["reserved_tokens"],
            ))
            for row in rows
        ]

    def resolve_approved_stream(
        self, approval_id: UUID, receipt: LedgerAdmissionReceipt, dispatch_id: UUID,
    ) -> bool:
        identity, scope = receipt.identity, receipt.identity.scope
        key = (scope.scope_type, scope.scope_id, scope.period_start)
        with self._connection() as connection, connection.transaction():
            connection.execute("SET LOCAL lock_timeout = '2s'")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            # Serialize cap consumption and revocation on the same scope. Read the latest
            # grant and remaining allowance after the lock, never from the timer snapshot.
            connection.execute(
                """SELECT 1 FROM budget_execution_scope
                   WHERE (scope_type, scope_id, period_start, epoch) = (%s,%s,%s,%s)
                   FOR UPDATE""", (*key, receipt.epoch),
            )
            row = connection.execute(
                """SELECT actor, provider_outcome, provider_error_code, status_code
                   FROM budget_stream_recovery_candidate
                   WHERE (scope_type, scope_id, period_start, attempt_key) = (%s,%s,%s,%s)
                     AND recovery_id = %s AND epoch = %s AND dispatch_id = %s""",
                (*key, identity.attempt_key, approval_id, receipt.epoch, dispatch_id),
            ).fetchone()
            if row is None:
                return False
            evidence = {
                "recovery_id": str(approval_id), "dispatch_id": str(dispatch_id),
                "receipt": receipt.model_dump(mode="json"), **row,
            }
            write = BudgetReservationResolutionWrite(
                id=uuid4(), receipt=receipt, reason="provider_result_unavailable",
                evidence_sha256=hashlib.sha256(json.dumps(
                    evidence, sort_keys=True, separators=(",", ":"),
                ).encode()).hexdigest(),
                accepts_late_usage=True,
            )
            self._approve_budget_resolution(connection, write, row["actor"], approval_id)
            return True

    def get_budget_resolution(self, resolution_id: UUID) -> BudgetReservationResolution | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT document FROM budget_execution_resolution WHERE id = %s",
                (resolution_id,),
            ).fetchone()
        return BudgetReservationResolution.model_validate(row["document"]) if row else None

    def approve_budget_resolution(
        self, write: BudgetReservationResolutionWrite, actor: str,
    ) -> BudgetReservationResolution:
        with self._connection() as connection, connection.transaction():
            return self._approve_budget_resolution(connection, write, actor)

    @staticmethod
    def _approve_budget_resolution(
        connection: Any, write: BudgetReservationResolutionWrite, actor: str,
        recovery_id: UUID | None = None,
    ) -> BudgetReservationResolution:
        receipt = write.receipt
        identity, scope = receipt.identity, receipt.identity.scope
        key = (scope.scope_type, scope.scope_id, scope.period_start, identity.attempt_key)
        current = connection.execute(
            """SELECT identity, epoch, reserved_tokens, usage_complete, usage_id,
                      budget_mode, reserved_usd, price_snapshot
               FROM budget_execution_attempt WHERE scope_type = %s AND scope_id = %s
                 AND period_start = %s AND attempt_key = %s FOR UPDATE""",
            key,
        ).fetchone()
        if (
            current is None or current["identity"] != identity.model_dump(mode="json")
            or current["epoch"] != receipt.epoch
            or current["reserved_tokens"] != receipt.reserved_tokens
            or current["budget_mode"] != receipt.budget_mode
            or current["reserved_usd"] != receipt.reserved_usd
            or current["price_snapshot"] != (
                receipt.price_snapshot.model_dump(mode="json")
                if receipt.price_snapshot is not None else None
            )
        ):
            raise LedgerProtocolConflict("Resolution does not match a registered admission")
        prior = connection.execute(
            """SELECT document FROM budget_execution_resolution WHERE id = %s
               OR (scope_type = %s AND scope_id = %s AND period_start = %s
                   AND attempt_key = %s)""",
            (write.id, *key),
        ).fetchall()
        if prior:
            if len(prior) != 1:
                raise LedgerProtocolConflict("Resolution request identity conflicts")
            approved = BudgetReservationResolution.model_validate(prior[0]["document"])
            if (
                approved.id != write.id or approved.receipt != receipt
                or approved.actor != actor or approved.reason != write.reason
                or approved.evidence_sha256 != write.evidence_sha256
            ):
                raise LedgerProtocolConflict("An immutable resolution already exists")
            return approved
        selected = connection.execute(
            """SELECT evidence_rank FROM budget_settlement_task
               WHERE scope_type = %s AND scope_id = %s
                 AND period_start = %s AND attempt_key = %s FOR UPDATE""",
            key,
        ).fetchone()
        if current["usage_complete"] or selected is not None or connection.execute(
            """SELECT 1 FROM token_usage WHERE id = %s
               AND verified_stream_total IS NOT NULL""", (current["usage_id"],),
        ).fetchone() is not None:
            raise LedgerProtocolConflict("Authoritative settlement must not be waived")
        approved = BudgetReservationResolution(
            id=write.id, receipt=receipt, actor=actor, reason=write.reason,
            evidence_sha256=write.evidence_sha256, approved_at=datetime.now(UTC),
        )
        inserted = connection.execute(
            """INSERT INTO budget_execution_resolution
               (id, scope_type, scope_id, period_start, attempt_key, document, recovery_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (approved.id, *key, Jsonb(approved.model_dump(mode="json")), recovery_id),
        ).fetchone()
        if inserted is None:
            raise LedgerProtocolConflict("Concurrent resolution identity conflicts")
        connection.execute(
            """SELECT queue_budget_execution_evidence(execution, %s, 2::smallint, 0, %s)
               FROM budget_execution_attempt execution
               WHERE scope_type = %s AND scope_id = %s
                 AND period_start = %s AND attempt_key = %s""",
            ("resolution:" + str(approved.id), approved.approved_at, *key),
        )
        return approved

    def pending_budget_policies(self, limit: int = 16) -> list[LedgerPolicyUpdate]:
        with self._connection() as connection:
            rows = connection.execute(
                     """SELECT scope_type, scope_id, period_start, epoch, policy_revision,
                         desired_limit, desired_enforce, desired_enabled,
                         budget_mode, desired_usd_limit
                         FROM budget_execution_scope WHERE state IN ('active','draining')
                   AND policy_applied_revision < policy_revision
                   ORDER BY policy_updated_at, scope_type, scope_id, period_start LIMIT %s""",
                (max(1, min(limit, 32)),),
            ).fetchall()
        return [
            LedgerPolicyUpdate.model_validate(
                {
                    "scope": {
                        "scope_type": row["scope_type"],
                        "scope_id": row["scope_id"],
                        "period_start": row["period_start"],
                    },
                    "epoch": row["epoch"],
                    "revision": row["policy_revision"],
                    "token_limit": row["desired_limit"],
                    "budget_mode": row.get("budget_mode", "tokens"),
                    "usd_limit": row.get("desired_usd_limit"),
                    "enforce": row["desired_enforce"],
                    "enabled": row["desired_enabled"],
                }
            )
            for row in rows
        ]

    def budget_switch_released_receipts(
        self, update: LedgerPolicyUpdate,
    ) -> list[LedgerAdmissionReceipt]:
        scope = update.scope
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT resolution.document->'receipt' AS receipt
                   FROM budget_execution_resolution resolution
                   LEFT JOIN budget_settlement_task task
                   USING (scope_type, scope_id, period_start, attempt_key)
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND resolution.document #>> '{receipt,epoch}' = %s
                     AND (task.id IS NULL OR task.evidence_rank <> 3
                          OR task.applied_revision < task.revision)
                   LIMIT 65""",
                (scope.scope_type, scope.scope_id, scope.period_start, str(update.epoch)),
            ).fetchall()
        if len(rows) == 65:
            raise LedgerProtocolConflict("Too many released attempts to verify this budget switch")
        return [LedgerAdmissionReceipt.model_validate(row["receipt"]) for row in rows]

    def budget_switch_usage(self, update: LedgerPolicyUpdate) -> dict[str, Any] | None:
        scope = update.scope
        with self._connection() as connection:
            row = connection.execute(
                """WITH scope AS (
                     SELECT scope_type, scope_id, period_start, epoch,
                            (period_start + interval '1 month')::date AS period_end
                     FROM budget_execution_scope
                     WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                       AND epoch = %s AND policy_revision = %s AND budget_mode = %s
                   ), booked AS (
                     SELECT accounting.* FROM budget_stream_accounting accounting
                     JOIN scope USING (scope_type, scope_id, period_start, epoch)
                   ), token_adjustment AS (
                     SELECT SUM(
                         CASE WHEN booked.deferred THEN 0 ELSE booked.total_tokens END
                         - COALESCE(selected.total_tokens, prior.effective_tokens,
                                    ordinary.total_tokens, 0)
                     ) AS delta
                     FROM booked
                     LEFT JOIN budget_usage_evidence bound ON bound.usage_id = booked.usage_id
                       AND (bound.scope_type, bound.scope_id) = (booked.scope_type, booked.scope_id)
                     LEFT JOIN billable_request_effective_v1 prior ON prior.id = bound.attempt_id
                       AND prior.period_start = booked.period_start
                       AND NOT strict_budget_evidence(prior.created_at)
                     LEFT JOIN budget_evidence_selected selected ON
                       (selected.scope_type, selected.scope_id, selected.period_start,
                        selected.request_key)
                       = (booked.scope_type, booked.scope_id, booked.period_start,
                          bound.request_key)
                     LEFT JOIN budget_legacy_usage ordinary ON
                       (ordinary.scope_type, ordinary.scope_id, ordinary.correlation_id,
                        ordinary.occurred_at)
                       = (booked.scope_type, booked.scope_id, bound.correlation_id, bound.ts)
                       AND ordinary.occurred_at >= booked.period_start::timestamp AT TIME ZONE 'UTC'
                       AND ordinary.occurred_at <
                           (booked.period_start + interval '1 month')::timestamp AT TIME ZONE 'UTC'
                   ), scoped_usage AS (
                     SELECT usage.*, """ + budget_usage_cost_sql(
                         "usage", "scope.scope_type", "scope.scope_id",
                     ) + """ AS cost
                     FROM scope JOIN budget_period_usage usage ON usage.usage_domain = 'apim'
                       AND usage.budget_ts >= scope.period_start::timestamp AT TIME ZONE 'UTC'
                       AND usage.budget_ts < scope.period_end::timestamp AT TIME ZONE 'UTC'
                       AND (scope.scope_type = 'person' AND usage.user_id = scope.scope_id
                         OR scope.scope_type = 'application' AND EXISTS (
                           SELECT 1 FROM token_usage_application_attribution attribution
                           WHERE attribution.usage_id = usage.id
                             AND attribution.application_id::text = scope.scope_id))
                   ), priced_usage AS (
                     SELECT cost FROM scoped_usage
                     WHERE NOT EXISTS (SELECT 1 FROM booked WHERE booked.usage_id = scoped_usage.id)
                     UNION ALL
                     SELECT COALESCE(booked.actual_usd, usage.cost)
                     FROM booked LEFT JOIN scoped_usage usage ON usage.id = booked.usage_id
                       AND NOT usage.estimated
                       AND (usage.input_tokens, usage.cached_tokens,
                            usage.cache_write_tokens, usage.output_tokens)
                         = ((booked.stream_completion->>'input_tokens')::bigint,
                            (booked.stream_completion->>'cached_tokens')::bigint,
                            (booked.stream_completion->>'cache_write_tokens')::bigint,
                            (booked.stream_completion->>'output_tokens')::bigint)
                     WHERE NOT booked.deferred
                     UNION ALL
                     SELECT NULL::NUMERIC FROM budget_verified_stream_projection proof
                     JOIN scope USING (scope_type, scope_id, period_start)
                     WHERE NOT proof.has_usage
                   )
                   SELECT budget_scope_confirmed_tokens(
                            scope.scope_type, scope.scope_id, scope.period_start, scope.period_end
                          ) + COALESCE(token_adjustment.delta, 0)::BIGINT AS tokens,
                          (SELECT CASE WHEN count(*) FILTER (WHERE cost IS NULL) > 0 THEN NULL
                            ELSE COALESCE(sum(cost), 0)::NUMERIC(30,14) END
                            FROM priced_usage) AS usd
                   FROM scope CROSS JOIN token_adjustment
                   WHERE NOT EXISTS (
                     SELECT 1 FROM budget_execution_attempt attempt
                     LEFT JOIN budget_settlement_task task
                       USING (scope_type, scope_id, period_start, attempt_key)
                     LEFT JOIN budget_execution_evidence winner
                       ON winner.id = task.selected_evidence_id
                     WHERE (attempt.scope_type, attempt.scope_id, attempt.period_start)
                       = (scope.scope_type, scope.scope_id, scope.period_start)
                       AND (attempt.dispatch_id IS NOT NULL OR attempt.usage_id IS NOT NULL)
                       AND (task.id IS NULL OR task.applied_revision < task.revision
                         OR (task.evidence_rank <> 3 AND task.evidence_key NOT LIKE 'rejection:%%'
                           AND task.evidence_key NOT LIKE 'resolution:%%')
                         OR (attempt.stream_coordinated AND attempt.usage_complete
                           AND attempt.deferred_stream_accounting_at IS NULL
                           AND (task.evidence_rank IS DISTINCT FROM 3
                             OR (winner.stream_completion IS NULL AND NOT EXISTS (
                               SELECT 1 FROM token_usage actual
                               JOIN token_usage_gateway_attribution gateway
                                 ON gateway.usage_id = actual.id
                               WHERE actual.id = attempt.usage_id
                                 AND ((actual.provider_outcome IS NULL
                                       AND actual.stream_started_at IS NULL)
                                      OR actual.verified_stream_total = winner.total_tokens)
                                 AND NOT actual.estimated AND actual.ingest_error IS NULL
                                 AND gateway.apim_target_id = attempt.gateway_profile_id
                                 AND gateway.native_gateway_id = attempt.native_gateway_id
                                 AND gateway.attribution_source IN ('eventhub', 'observer')
                                 AND winner.evidence_key =
                                     gateway.attribution_source || ':' || actual.id
                                 AND winner.total_tokens = actual.input_tokens
                                     + actual.cached_tokens + actual.output_tokens
                             )))))
                   )""",
                (scope.scope_type, scope.scope_id, scope.period_start,
                 update.epoch, update.revision, update.budget_mode),
            ).fetchone()
        return dict(row) if row is not None else None

    def complete_budget_policy(self, update: LedgerPolicyUpdate) -> None:
        scope = update.scope
        with self._connection() as connection:
            connection.execute(
                """UPDATE budget_execution_scope SET policy_applied_revision =
                   GREATEST(policy_applied_revision, %s)
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND epoch = %s AND policy_revision >= %s""",
                (
                    update.revision,
                    scope.scope_type,
                    scope.scope_id,
                    scope.period_start,
                    update.epoch,
                    update.revision,
                ),
            )

    def unverified_execution_attempts(self, limit: int = 16) -> list[LedgerAttemptIdentity]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT execution.identity FROM budget_execution_attempt execution
                                     LEFT JOIN budget_settlement_task task
                                         USING (scope_type,scope_id,period_start,attempt_key)
                   WHERE execution.uncertain_finalized_at IS NULL
                     AND execution.admitted_at < clock_timestamp() - interval '24 hours'
                     AND task.id IS NULL ORDER BY execution.admitted_at LIMIT %s""",
                (max(1, min(limit, 32)),),
            ).fetchall()
        return [LedgerAttemptIdentity.model_validate(row["identity"]) for row in rows]

    def complete_execution_finalization(self, identity: LedgerAttemptIdentity) -> None:
        scope = identity.scope
        with self._connection() as connection:
            connection.execute(
                """UPDATE budget_execution_attempt SET uncertain_finalized_at = clock_timestamp()
                   WHERE scope_type = %s AND scope_id = %s AND period_start = %s
                     AND attempt_key = %s AND uncertain_finalized_at IS NULL""",
                (scope.scope_type, scope.scope_id, scope.period_start, identity.attempt_key),
            )

    def claim_budget_settlement(
        self,
        *,
        usage_id: str | None = None,
        lease_seconds: int = 30,
    ) -> LedgerSettlementTask | None:
        token = uuid4()
        with self._connection() as connection, connection.transaction():
            row = connection.execute(
                                """SELECT task.*, attempt.identity, attempt.epoch,
                                                    attempt.budget_mode,
                                                    resolution.document AS resolution_evidence
                   FROM budget_settlement_task task JOIN budget_execution_attempt attempt
                     USING (scope_type, scope_id, period_start, attempt_key)
                                     LEFT JOIN budget_execution_resolution resolution
                                         ON task.evidence_key = 'resolution:' || resolution.id::text
                                        AND resolution.scope_type = task.scope_type
                                        AND resolution.scope_id = task.scope_id
                                        AND resolution.period_start = task.period_start
                                        AND resolution.attempt_key = task.attempt_key
                   WHERE task.applied_revision < task.revision
                     AND task.available_at <= clock_timestamp()
                     AND (task.lease_until IS NULL OR task.lease_until < clock_timestamp())
                     AND (%s::text IS NULL OR attempt.usage_id = %s)
                   ORDER BY task.available_at, task.id
                   LIMIT 1 FOR UPDATE OF task SKIP LOCKED""",
                (usage_id, usage_id),
            ).fetchone()
            if row is None:
                return None
            lease = connection.execute(
                """UPDATE budget_settlement_task SET lease_token = %s,
                   lease_until = clock_timestamp() + (%s * interval '1 second'),
                   attempts = attempts + 1, updated_at = clock_timestamp()
                   WHERE id = %s RETURNING lease_until, attempts""",
                (token, max(5, min(lease_seconds, 120)), row["id"]),
            ).fetchone()
            return LedgerSettlementTask.model_validate(
                {
                    "id": row["id"],
                    "lease_token": token,
                    **lease,
                    "created_at": row["created_at"],
                    "charge": {
                        "identity": row["identity"],
                        "epoch": row["epoch"],
                        "revision": row["revision"],
                        "evidence_key": row["evidence_key"],
                        "total_tokens": row["total_tokens"],
                        "budget_mode": row.get("budget_mode", "tokens"),
                        "actual_usd": row.get("actual_usd"),
                        "price_snapshot": row.get("price_snapshot"),
                        "evidence_rank": row["evidence_rank"],
                        "resolution_evidence": row.get("resolution_evidence"),
                    },
                }
            )

    def complete_budget_settlement(self, task: LedgerSettlementTask) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """UPDATE budget_settlement_task SET
                   applied_revision = GREATEST(applied_revision, %s),
                   applied_at = clock_timestamp(), lease_token = NULL, lease_until = NULL,
                   last_error = NULL, updated_at = clock_timestamp()
                   WHERE id = %s AND lease_token = %s AND lease_until > clock_timestamp()
                     AND revision >= %s RETURNING id""",
                (task.charge.revision, task.id, task.lease_token, task.charge.revision),
            ).fetchone()
        return row is not None

    def retry_budget_settlement(self, task: LedgerSettlementTask, error_code: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """UPDATE budget_settlement_task SET lease_token = NULL, lease_until = NULL,
                   available_at = clock_timestamp() + (%s * interval '1 second'),
                   last_error = %s, updated_at = clock_timestamp()
                   WHERE id = %s AND lease_token = %s AND lease_until > clock_timestamp()
                   RETURNING id""",
                (min(60, 2 ** min(task.attempts, 6)), error_code[:128], task.id, task.lease_token),
            ).fetchone()
        return row is not None

    def budget_settlement_health(self) -> dict[str, int | float]:
        with self._connection() as connection:
            row = connection.execute(
                                """WITH unresolved AS (
                                         SELECT execution.admitted_at, EXISTS (
                                             SELECT 1 FROM budget_execution_observation observation
                                             WHERE observation.scope_type = execution.scope_type
                                                 AND observation.scope_id = execution.scope_id
                                                 AND observation.period_start
                                                     = execution.period_start
                                                 AND observation.attempt_key = execution.attempt_key
                                         ) AS has_terminal_observation
                                         FROM budget_execution_attempt execution
                                         LEFT JOIN budget_settlement_task task
                                             USING (scope_type, scope_id, period_start, attempt_key)
                                         WHERE task.id IS NULL
                                     ) SELECT count(*) AS pending,
                   COALESCE(extract(epoch FROM clock_timestamp() - min(created_at)),0)
                     AS oldest_seconds,
                                     count(*) FILTER (WHERE attempts >= 5) AS repeatedly_failed,
                                     (SELECT count(*) FROM unresolved) AS unresolved,
                                     (SELECT count(*) FROM unresolved
                                         WHERE has_terminal_observation)
                                         AS terminal_unresolved,
                                     (SELECT COALESCE(extract(epoch FROM clock_timestamp()
                                              - min(admitted_at)),0) FROM unresolved)
                                             AS oldest_unresolved_seconds
                   FROM budget_settlement_task WHERE applied_revision < revision""",
            ).fetchone()
        return {
            "pending": int(row["pending"]),
            "oldest_seconds": float(row["oldest_seconds"]),
            "repeatedly_failed": int(row["repeatedly_failed"]),
            "unresolved": int(row["unresolved"]),
            "terminal_unresolved": int(row["terminal_unresolved"]),
            "oldest_unresolved_seconds": float(row["oldest_unresolved_seconds"]),
        }
