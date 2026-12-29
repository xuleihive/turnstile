from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel

from ..domain.ledger import (
    BudgetPriceProjection,
    LedgerAdmissionReceipt,
    LedgerAttempt,
    LedgerAttemptIdentity,
    LedgerCharge,
    LedgerDispatch,
    LedgerProtocolConflict,
    LedgerRecoveryCursor,
    LedgerScope,
    LedgerSummary,
    complete_ledger,
    reserve_ledger,
    settle_ledger,
    transition_ledger_attempt,
    update_ledger_policy,
)
from .ledger import TableStorageLedger
from .table_batch import (
    TableBatchConflict,
    TableBatchUnavailable,
    conditional_batch,
    validate_batch_response,
)

logger = logging.getLogger(__name__)

SUMMARY_ROW = "S"
PRICE_ROW = "P"
PRICE_PARTITION_PREFIX = "budget-price|"


class LedgerUnavailable(RuntimeError):
    pass


class LedgerCompareFailed(LedgerUnavailable):
    pass


@dataclass(frozen=True)
class ConditionalEntity:
    row_key: str
    document: BaseModel
    etag: str | None


@dataclass(frozen=True)
class ReservedLedgerAttempt:
    summary: LedgerSummary
    attempt: LedgerAttempt
    created: bool


class AtomicTableLedger(TableStorageLedger):
    def __enter__(self) -> AtomicTableLedger:
        return self

    @staticmethod
    def _document(value: BaseModel) -> str:
        serialized = value.model_dump_json()
        if len(serialized.encode("utf-16-le")) > 60_000:
            raise LedgerProtocolConflict("Ledger document exceeds its property limit")
        return serialized

    def _read(self, scope: LedgerScope | str, row_key: str) -> tuple[dict[str, Any], str] | None:
        partition = scope.partition if isinstance(scope, LedgerScope) else scope
        response = self._request("GET", self._entity_url(partition, row_key))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        value = response.json()
        etag = response.headers.get("etag") or value.get("odata.etag")
        if not isinstance(etag, str) or not etag or etag == "*" or "\n" in etag or "\r" in etag:
            raise LedgerUnavailable("Ledger read returned no usable concurrency token")
        document = json.loads(value["Document"])
        if not isinstance(document, dict):
            raise LedgerUnavailable("Ledger read returned an invalid document")
        return document, etag

    def read_summary(self, scope: LedgerScope) -> LedgerSummary:
        return self.read_summary_with_etag(scope)[0]

    def read_summary_with_etag(self, scope: LedgerScope) -> tuple[LedgerSummary, str]:
        value = self._read(scope, SUMMARY_ROW)
        if value is None:
            raise LedgerUnavailable("Budget execution scope is not initialized")
        summary = LedgerSummary.model_validate(value[0])
        if summary.scope != scope:
            raise LedgerProtocolConflict("Ledger summary belongs to a different scope")
        return summary, value[1]

    def read_reservation_counts(self, scope: LedgerScope, epoch: UUID) -> tuple[int, int]:
        pending = upper_bound = 0
        for attempt in self._reservation_attempts(scope, epoch):
            pending += attempt.state in {"reserved", "dispatching", "uncertain"}
            upper_bound += attempt.state == "upper_bound"
        return pending, upper_bound

    def has_unsettled_attempts(self, scope: LedgerScope, epoch: UUID) -> bool:
        return any(attempt.state in {"reserved", "dispatching", "uncertain", "upper_bound"}
                   for attempt in self._reservation_attempts(scope, epoch, max_pages=8))

    def _reservation_attempts(
        self, scope: LedgerScope, epoch: UUID, *, max_pages: int | None = None,
    ) -> Iterator[LedgerAttempt]:
        partition = scope.partition.replace("'", "''")
        params = {
            "$filter": f"PartitionKey eq '{partition}' and RowKey ge 'A|' and RowKey lt 'B'",
            "$select": "RowKey,Document",
            "$top": "1000",
        }
        continuations: set[tuple[str, str]] = set()
        previous_row = ""
        while True:
            response = self._request(
                "GET", f"{self._endpoint}/{self._table}()",
                {"Cache-Control": "no-cache"}, params=params,
            )
            response.raise_for_status()
            if len(response.content) > 2_097_152:
                raise LedgerUnavailable("Reservation inventory response exceeds its limit")
            payload = response.json()
            rows = payload.get("value") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or len(rows) > 1000:
                raise LedgerUnavailable("Reservation inventory page is malformed")
            for row in rows:
                if (
                    not isinstance(row, dict) or not isinstance(row.get("RowKey"), str)
                    or not row["RowKey"].startswith("A|") or row["RowKey"] <= previous_row
                    or not isinstance(row.get("Document"), str)
                ):
                    raise LedgerUnavailable("Reservation inventory identity is invalid or repeated")
                attempt = LedgerAttempt.model_validate_json(row["Document"])
                if (
                    attempt.identity.scope != scope or attempt.epoch != epoch
                    or attempt.identity.row_key != row["RowKey"]
                ):
                    raise LedgerProtocolConflict("Reservation inventory belongs to another scope")
                previous_row = row["RowKey"]
                yield attempt
            continuation = (
                response.headers.get("x-ms-continuation-NextPartitionKey", ""),
                response.headers.get("x-ms-continuation-NextRowKey", ""),
            )
            if not any(continuation):
                return
            if continuation in continuations:
                raise LedgerUnavailable("Reservation inventory continuation did not advance")
            continuations.add(continuation)
            if max_pages is not None and len(continuations) >= max_pages:
                raise LedgerUnavailable("Budget switch could not prove all attempts drained")
            params["NextPartitionKey"] = continuation[0]
            if continuation[1]:
                params["NextRowKey"] = continuation[1]
            else:
                params.pop("NextRowKey", None)

    @staticmethod
    def _price_partition(model_id: UUID) -> str:
        return PRICE_PARTITION_PREFIX + str(model_id)

    def read_model_price(self, model_id: UUID) -> BudgetPriceProjection | None:
        """Read one current model-price projection, never route metadata."""
        value = self._read(self._price_partition(model_id), PRICE_ROW)
        if value is None:
            return None
        projection = BudgetPriceProjection.model_validate(value[0])
        if projection.model_id != model_id:
            raise LedgerProtocolConflict("Projected price belongs to another model")
        return projection

    def project_model_price(
        self, projection: BudgetPriceProjection, *, attempts: int = 3, create_only: bool = False,
    ) -> bool:
        """Conditionally publish a current price snapshot; older writers cannot roll it back."""
        partition = self._price_partition(projection.model_id)
        for _ in range(max(1, min(attempts, 5))):
            current = self._read(partition, PRICE_ROW)
            etag = None
            if current is not None:
                stored = BudgetPriceProjection.model_validate(current[0])
                if stored.model_id != projection.model_id:
                    raise LedgerProtocolConflict("Projected price row has a foreign model identity")
                if create_only:
                    return False
                if stored.price_sha256 == projection.price_sha256:
                    return False
                if stored.updated_at > projection.updated_at:
                    return False
                if stored.updated_at == projection.updated_at:
                    raise LedgerProtocolConflict("A price timestamp cannot identify two snapshots")
                etag = current[1]
            entity = {
                "Document": projection.model_dump_json(),
            }
            if self.replace_if_match(partition, PRICE_ROW, entity, etag):
                return True
        raise LedgerUnavailable("Price projection exhausted its bounded ETag retries")

    def _commit(self, scope: LedgerScope, entities: Sequence[ConditionalEntity]) -> None:
        try:
            content_type, content = conditional_batch(
                self._endpoint,
                self._table,
                scope.partition,
                [
                    (
                        entity.row_key,
                        {
                            "Document": self._document(entity.document),
                            **(
                                {"RecoveryPending": not entity.document.recovery_complete}
                                if isinstance(entity.document, LedgerDispatch)
                                else {}
                            ),
                        },
                        entity.etag,
                    )
                    for entity in entities
                ],
            )
        except ValueError as error:
            raise LedgerProtocolConflict(str(error)) from error
        response = self._request(
            "POST",
            f"{self._endpoint}/$batch",
            extra_headers={"Content-Type": content_type},
            content=content,
        )
        response.raise_for_status()
        try:
            validate_batch_response(
                response.status_code,
                response.headers.get("content-type", ""),
                response.content,
                len(entities),
            )
        except TableBatchConflict as error:
            raise LedgerCompareFailed(str(error)) from error
        except TableBatchUnavailable as error:
            raise LedgerUnavailable(str(error)) from error

    def initialize(self, summary: LedgerSummary) -> None:
        existing = self._read(summary.scope, SUMMARY_ROW)
        if existing is not None:
            if LedgerSummary.model_validate(existing[0]) != summary:
                raise LedgerProtocolConflict("An initialized budget cannot be replaced")
            return
        self._commit(summary.scope, [ConditionalEntity(SUMMARY_ROW, summary, None)])

    def reserve(
        self,
        identity: LedgerAttemptIdentity,
        reserved_tokens: int,
        *,
        epoch: UUID,
        reserved_usd: Decimal | None = None,
        price_snapshot: BudgetPriceProjection | None = None,
        attempts: int = 3,
    ) -> ReservedLedgerAttempt:
        for _ in range(max(1, min(attempts, 5))):
            current = self._read(identity.scope, SUMMARY_ROW)
            if current is None:
                raise LedgerUnavailable("Budget execution scope is not initialized")
            state = LedgerSummary.model_validate(current[0])
            if state.epoch != epoch or state.scope != identity.scope:
                raise LedgerProtocolConflict("Budget execution epoch does not match")
            previous = self._read(identity.scope, identity.row_key)
            if previous is not None:
                receipt = LedgerAttempt.model_validate(previous[0])
                if (
                    receipt.identity != identity
                    or receipt.epoch != state.epoch
                    or receipt.reserved_tokens != reserved_tokens
                    or receipt.reserved_usd != reserved_usd
                    or receipt.price_snapshot != price_snapshot
                ):
                    raise LedgerProtocolConflict("An attempt cannot change its reservation")
                return ReservedLedgerAttempt(state, receipt, False)
            updated, receipt = reserve_ledger(
                state, identity, reserved_tokens, datetime.now(UTC),
                reserved_usd=reserved_usd, price_snapshot=price_snapshot,
            )
            try:
                self._commit(
                    identity.scope,
                    [
                        ConditionalEntity(SUMMARY_ROW, updated, current[1]),
                        ConditionalEntity(identity.row_key, receipt, None),
                    ],
                )
            except (LedgerCompareFailed, httpx.TransportError):
                continue
            return ReservedLedgerAttempt(updated, receipt, True)
        raise LedgerUnavailable("Ledger admission exhausted its bounded retries")

    def _update_attempt(
        self,
        identity: LedgerAttemptIdentity,
        transition: Callable[
            [LedgerSummary, LedgerAttempt, datetime], tuple[LedgerSummary, LedgerAttempt]
        ],
        *,
        attempts: int = 3,
    ) -> tuple[LedgerSummary, LedgerAttempt]:
        for _ in range(max(1, min(attempts, 5))):
            summary_value = self._read(identity.scope, SUMMARY_ROW)
            attempt_value = self._read(identity.scope, identity.row_key)
            if summary_value is None or attempt_value is None:
                raise LedgerUnavailable("Ledger request or summary is not available")
            state = LedgerSummary.model_validate(summary_value[0])
            receipt = LedgerAttempt.model_validate(attempt_value[0])
            if (
                receipt.identity != identity
                or state.scope != identity.scope
                or receipt.epoch != state.epoch
            ):
                raise LedgerProtocolConflict("Ledger request identity does not match")
            updated, result = transition(state, receipt, datetime.now(UTC))
            if updated is state:
                return state, receipt
            try:
                self._commit(
                    identity.scope,
                    [
                        ConditionalEntity(SUMMARY_ROW, updated, summary_value[1]),
                        ConditionalEntity(identity.row_key, result, attempt_value[1]),
                    ],
                )
            except (LedgerCompareFailed, httpx.TransportError):
                continue
            return updated, result
        raise LedgerUnavailable("Ledger settlement exhausted its bounded retries")

    def settle(self, charge: LedgerCharge) -> tuple[LedgerSummary, LedgerAttempt]:
        return self._update_attempt(
            charge.identity,
            lambda state, receipt, now: settle_ledger(state, receipt, charge, now),
        )

    def complete(
        self,
        receipt: LedgerAdmissionReceipt,
        completion: dict[str, Any],
        *,
        stream_phase: Literal["prepare", "apply"] | None = None,
    ) -> tuple[LedgerSummary, LedgerAttempt]:
        return self._update_attempt(
            receipt.identity,
            lambda state, attempt, now: complete_ledger(
                state, attempt, receipt, completion, now, stream_phase=stream_phase,
            ),
        )

    def read_attempt(self, receipt: LedgerAdmissionReceipt) -> LedgerAttempt:
        stored = self._read(receipt.identity.scope, receipt.identity.row_key)
        if stored is None:
            raise LedgerUnavailable("Execution admission receipt is unavailable")
        attempt = LedgerAttempt.model_validate(stored[0])
        if (
            attempt.identity != receipt.identity
            or attempt.epoch != receipt.epoch
            or attempt.reserved_tokens != receipt.reserved_tokens
            or attempt.budget_mode != receipt.budget_mode
            or attempt.reserved_usd != receipt.reserved_usd
            or attempt.price_snapshot != receipt.price_snapshot
        ):
            raise LedgerProtocolConflict("Stored attempt does not match its immutable admission")
        return attempt

    def read_stream_dispatch(
        self, caller_request_id: str, receipts: Sequence[LedgerAdmissionReceipt],
    ) -> LedgerDispatch:
        if not receipts:
            raise LedgerProtocolConflict("Stream completion requires its dispatch receipts")
        coordinator = receipts[0]
        row = self._read(coordinator.identity.scope, "D|" + coordinator.identity.attempt_key)
        if row is None:
            raise LedgerUnavailable("Stream dispatch is not available")
        dispatch = LedgerDispatch.model_validate(row[0])
        if (dispatch.state != "dispatching"
                or dispatch.caller_request_id != caller_request_id
                or dispatch.receipts != list(receipts)):
            raise LedgerProtocolConflict("Stream completion differs from its durable dispatch")
        return dispatch

    def complete_stream_dispatch(
        self, owner: UUID, caller_request_id: str, receipts: Sequence[LedgerAdmissionReceipt],
        candidate: dict[str, Any] | None,
    ) -> list[tuple[LedgerAdmissionReceipt, LedgerAttempt]]:
        if self.read_stream_dispatch(caller_request_id, receipts).owner != owner:
            raise LedgerProtocolConflict("Stream completion differs from its durable dispatch")
        anchor = self.read_attempt(receipts[0])
        evidence = ((anchor.completion_evidence if anchor.stream_completion_applied else None)
                    or anchor.pending_stream_completion
                    or anchor.deferred_stream_completion or candidate)
        if evidence is None:
            return []
        prepared = [self.complete(receipt, evidence, stream_phase="prepare")[1]
                    for receipt in receipts]
        return [
            (receipt, attempt if attempt.deferred_stream_completion is not None else
                self.complete(receipt, evidence, stream_phase="apply")[1])
            for receipt, attempt in zip(receipts, prepared, strict=True)
        ]

    def transition(
        self,
        identity: LedgerAttemptIdentity,
        state: Literal["dispatching", "uncertain", "upper_bound", "cancelled"],
    ) -> tuple[LedgerSummary, LedgerAttempt]:
        if state == "cancelled":
            raise LedgerProtocolConflict("Cancellation requires a durable cancelled dispatch")
        return self._update_attempt(
            identity,
            lambda summary, receipt, now: transition_ledger_attempt(summary, receipt, state, now),
        )

    def quiesce_budget_scope(
        self, scope: LedgerScope, epoch: UUID, revision: int, *, enabled: bool = False,
    ) -> LedgerSummary:
        for _ in range(3):
            current = self._read(scope, SUMMARY_ROW)
            if current is None:
                raise LedgerUnavailable("Budget execution scope is not initialized")
            summary = LedgerSummary.model_validate(current[0])
            if summary.scope != scope or summary.epoch != epoch:
                raise LedgerProtocolConflict("Budget switch belongs to another scope or epoch")
            if summary.policy_revision >= revision:
                return summary
            if summary.enabled is enabled:
                return summary
            updated = LedgerSummary.model_validate({
                **summary.model_dump(), "enabled": enabled, "version": summary.version + 1,
                "updated_at": datetime.now(UTC),
            })
            try:
                self._commit(scope, [ConditionalEntity(SUMMARY_ROW, updated, current[1])])
            except (LedgerCompareFailed, httpx.TransportError):
                continue
            return updated
        raise LedgerUnavailable("Budget switch could not stop new reservations")

    def write_policy(
        self,
        scope: LedgerScope,
        *,
        epoch: UUID,
        revision: int,
        token_limit: int,
        enforce: bool,
        enabled: bool,
        budget_mode: Literal["tokens", "usd"] = "tokens",
        usd_limit: Decimal | None = None,
        opening_balance: int | Decimal | None = None,
        switch_snapshot: tuple[LedgerSummary, str] | None = None,
    ) -> LedgerSummary:
        for _ in range(3):
            summary, etag = switch_snapshot or self.read_summary_with_etag(scope)
            if summary.scope != scope:
                raise LedgerProtocolConflict("Budget policy belongs to another scope")
            if summary.epoch != epoch:
                raise LedgerProtocolConflict("Budget policy belongs to another epoch")
            if revision < summary.policy_revision:
                return summary
            if revision == summary.policy_revision and summary.budget_mode != budget_mode:
                raise LedgerProtocolConflict("A budget policy revision cannot change its unit")
            if summary.budget_mode != budget_mode:
                if (summary.enabled or summary.active_reserved_tokens or summary.upper_bound_tokens
                    or summary.active_reserved_usd or summary.upper_bound_usd
                    or switch_snapshot is None or opening_balance is None):
                    raise LedgerUnavailable("Budget unit switch awaits existing request settlement")
                summary = LedgerSummary.model_validate({
                    **summary.model_dump(), "budget_mode": budget_mode, "usd_limit": usd_limit,
                    "unit_revision": revision,
                    "confirmed_tokens": (int(opening_balance) if budget_mode == "tokens"
                                         else summary.confirmed_tokens),
                    "confirmed_usd": opening_balance if budget_mode == "usd" else Decimal(0),
                })
            updated = update_ledger_policy(
                summary,
                epoch=epoch,
                revision=revision,
                token_limit=token_limit,
                enforce=enforce,
                enabled=enabled,
                now=datetime.now(UTC),
                budget_mode=budget_mode,
                usd_limit=usd_limit,
            )
            if updated is summary:
                return summary
            try:
                self._commit(scope, [ConditionalEntity(SUMMARY_ROW, updated, etag)])
            except (LedgerCompareFailed, httpx.TransportError):
                if switch_snapshot is not None:
                    # A new ETag requires a new reconciliation, not a retry of the opening balance.
                    raise
                continue
            return updated
        raise LedgerUnavailable("Budget policy exhausted its bounded retries")

    def begin_dispatch(self, plan: LedgerDispatch) -> LedgerDispatch:
        if plan.state != "preparing" or plan.expires_at <= datetime.now(UTC):
            raise LedgerProtocolConflict("A new dispatch must have a live preparation lease")
        try:
            self._commit(plan.scope, [ConditionalEntity(plan.row_key, plan, None)])
        except (LedgerCompareFailed, httpx.TransportError):
            existing = self._read(plan.scope, plan.row_key)
            if existing is None or LedgerDispatch.model_validate(existing[0]) != plan:
                raise LedgerUnavailable("Dispatch creation was not confirmed") from None
        return plan

    def reserve_dispatch(self, plan: LedgerDispatch) -> None:
        for admission in plan.receipts:
            current = self._read(plan.scope, plan.row_key)
            if current is None or LedgerDispatch.model_validate(current[0]) != plan:
                raise LedgerProtocolConflict("Dispatch preparation was cancelled or fenced")
            if plan.expires_at <= datetime.now(UTC):
                raise LedgerProtocolConflict("Dispatch preparation lease expired")
            result = self.reserve(
                admission.identity,
                admission.reserved_tokens,
                epoch=admission.epoch,
                reserved_usd=admission.reserved_usd,
                price_snapshot=admission.price_snapshot,
            )
            if result.attempt.state != "reserved":
                raise LedgerProtocolConflict("An earlier attempt cannot authorize another dispatch")

    def authorize_dispatch(self, plan: LedgerDispatch) -> bool:
        current = self._read(plan.scope, plan.row_key)
        if current is None or LedgerDispatch.model_validate(current[0]) != plan:
            raise LedgerProtocolConflict("Only the current preparing owner can authorize dispatch")
        if plan.expires_at <= datetime.now(UTC):
            raise LedgerProtocolConflict("Dispatch preparation lease expired")
        for admission in plan.receipts:
            stored = self._read(admission.identity.scope, admission.identity.row_key)
            if stored is None:
                raise LedgerProtocolConflict(
                    "Every required budget must be reserved before dispatch"
                )
            attempt = LedgerAttempt.model_validate(stored[0])
            if (
                attempt.identity != admission.identity
                or attempt.epoch != admission.epoch
                or attempt.reserved_tokens != admission.reserved_tokens
                or attempt.budget_mode != (admission.budget_mode or "tokens")
                or attempt.reserved_usd != admission.reserved_usd
                or attempt.price_snapshot != admission.price_snapshot
                or attempt.state != "reserved"
            ):
                raise LedgerProtocolConflict("Dispatch reservation does not match its plan")
        authorized = LedgerDispatch.model_validate(
            {
                **plan.model_dump(),
                "state": "dispatching",
                "updated_at": datetime.now(UTC),
            }
        )
        if authorized.updated_at >= plan.expires_at:
            raise LedgerProtocolConflict("Dispatch preparation expired before authorization")
        try:
            self._commit(plan.scope, [ConditionalEntity(plan.row_key, authorized, current[1])])
        except (LedgerCompareFailed, httpx.TransportError):
            return False
        return True

    def cancel_dispatch(self, plan: LedgerDispatch, *, recovery: bool = False) -> bool:
        for _ in range(3):
            current = self._read(plan.scope, plan.row_key)
            if current is None:
                raise LedgerUnavailable("Dispatch cancellation requires its durable plan")
            stored = LedgerDispatch.model_validate(current[0])
            if stored.owner != plan.owner or stored.receipts != plan.receipts:
                raise LedgerProtocolConflict("Dispatch cancellation belongs to another owner")
            if stored.state == "dispatching":
                return False
            if stored.state == "cancelled":
                return True
            if recovery and stored.expires_at > datetime.now(UTC):
                return False
            cancelled = LedgerDispatch.model_validate(
                {
                    **stored.model_dump(),
                    "state": "cancelled",
                    "updated_at": datetime.now(UTC),
                }
            )
            try:
                self._commit(plan.scope, [ConditionalEntity(plan.row_key, cancelled, current[1])])
            except (LedgerCompareFailed, httpx.TransportError):
                continue
            return True
        raise LedgerUnavailable("Dispatch cancellation exhausted its bounded retries")

    def compensate_dispatch(self, plan: LedgerDispatch) -> LedgerDispatch:
        current = self._read(plan.scope, plan.row_key)
        if current is None:
            raise LedgerUnavailable("Dispatch compensation requires its durable plan")
        stored = LedgerDispatch.model_validate(current[0])
        if (
            stored.state != "cancelled"
            or stored.owner != plan.owner
            or stored.receipts != plan.receipts
        ):
            raise LedgerProtocolConflict("Unknown dispatch outcome cannot release reservations")
        receipts = []
        for admission in stored.receipts:
            for retry in range(3):
                current_summary = self._read(admission.identity.scope, SUMMARY_ROW)
                existing = self._read(admission.identity.scope, admission.identity.row_key)
                if current_summary is None:
                    raise LedgerUnavailable("Dispatch compensation requires its budget summary")
                summary = LedgerSummary.model_validate(current_summary[0])
                if (
                    summary.epoch != admission.epoch or summary.scope != admission.identity.scope
                    or (admission.budget_mode == "usd" and summary.budget_mode != "usd")
                ):
                    raise LedgerProtocolConflict("Dispatch compensation epoch does not match")
                if existing is not None:
                    attempt = LedgerAttempt.model_validate(existing[0])
                    if (
                        attempt.identity != admission.identity
                        or attempt.epoch != admission.epoch
                        or attempt.reserved_tokens != admission.reserved_tokens
                        # A cancelled placeholder never held funds. It retains the
                        # preparing receipt even if the scope is denominated in USD.
                        or (attempt.budget_mode != summary.budget_mode and not (
                            attempt.state == "cancelled"
                            and attempt.budget_mode == admission.budget_mode == "tokens"
                        ))
                        or (admission.budget_mode == "usd" and (
                            attempt.reserved_usd != admission.reserved_usd
                            or attempt.price_snapshot != admission.price_snapshot
                        ))
                    ):
                        raise LedgerProtocolConflict("Cancelled reservation identity changed")
                    if attempt.state in {"settled", "cancelled"}:
                        break
                    advanced, attempt = transition_ledger_attempt(
                        summary, attempt, "cancelled", datetime.now(UTC),
                    )
                else:
                    now = datetime.now(UTC)
                    attempt = LedgerAttempt(
                        identity=admission.identity, epoch=admission.epoch, state="cancelled",
                        reserved_tokens=admission.reserved_tokens,
                        budget_mode=admission.budget_mode,
                        reserved_usd=admission.reserved_usd,
                        price_snapshot=admission.price_snapshot, updated_at=now,
                    )
                    advanced = LedgerSummary.model_validate({
                        **summary.model_dump(), "version": summary.version + 1, "updated_at": now,
                    })
                try:
                    self._commit(
                        admission.identity.scope,
                        [
                            ConditionalEntity(SUMMARY_ROW, advanced, current_summary[1]),
                            ConditionalEntity(
                                admission.identity.row_key, attempt,
                                existing[1] if existing else None,
                            ),
                        ],
                    )
                except (LedgerCompareFailed, httpx.TransportError):
                    if retry == 2:
                        raise LedgerUnavailable(
                            "Cancellation was not confirmed"
                        ) from None
                    continue
                break
            # Dispatch receives USD evidence only after every scope succeeds.
            # A cancelled partial admission must use the actual stored reservation.
            receipts.append(LedgerAdmissionReceipt(
                identity=attempt.identity, epoch=attempt.epoch,
                reserved_tokens=attempt.reserved_tokens, budget_mode=attempt.budget_mode,
                reserved_usd=attempt.reserved_usd, price_snapshot=attempt.price_snapshot,
            ))
        return stored.model_copy(update={"receipts": receipts})

    def pending_dispatch_page(
        self,
        cursor: LedgerRecoveryCursor,
        *,
        limit: int = 16,
        defer_invalid: bool = False,
    ) -> tuple[list[LedgerDispatch], str | None, str | None]:
        partition = cursor.scope.partition.replace("'", "''")
        params = {
            "$filter": f"PartitionKey eq '{partition}' and RowKey ge 'D|' and RowKey lt 'E' "
            "and RecoveryPending eq true",
            "$top": str(max(1, min(limit, 32))),
            "$select": "RowKey,Document",
        }
        if cursor.next_partition is not None:
            params["NextPartitionKey"] = cursor.next_partition
        if cursor.next_row is not None:
            params["NextRowKey"] = cursor.next_row
        response = self._request("GET", f"{self._endpoint}/{self._table}()", params=params)
        response.raise_for_status()
        rows = response.json().get("value")
        if not isinstance(rows, list) or len(rows) > max(1, min(limit, 32)):
            raise LedgerUnavailable("Recovery page is malformed or exceeds its bounded size")
        plans = []
        for row in rows:
            try:
                plan = LedgerDispatch.model_validate_json(row["Document"])
                if (
                    plan.scope != cursor.scope
                    or plan.receipts[0].epoch != cursor.epoch
                    or plan.row_key != row["RowKey"]
                ):
                    raise LedgerProtocolConflict("Recovery row does not match its scope and epoch")
            except (KeyError, TypeError, ValueError) as error:
                if not defer_invalid:
                    raise
                # Leave the original row pending. Other attempts have independent evidence.
                logger.warning("Budget recovery row deferred error_type=%s", type(error).__name__)
                continue
            plans.append(plan)
        next_partition = response.headers.get("x-ms-continuation-NextPartitionKey")
        next_row = response.headers.get("x-ms-continuation-NextRowKey")
        if (next_partition or next_row) and (next_partition, next_row) == (
            cursor.next_partition,
            cursor.next_row,
        ):
            raise LedgerUnavailable("Recovery continuation did not advance")
        return plans, next_partition, next_row

    def finish_dispatch_recovery(self, plan: LedgerDispatch) -> None:
        current = self._read(plan.scope, plan.row_key)
        if current is None:
            raise LedgerUnavailable("Recovered dispatch is missing")
        stored = LedgerDispatch.model_validate(current[0])
        if stored.owner != plan.owner or stored.receipts != plan.receipts:
            raise LedgerProtocolConflict("Recovered dispatch identity changed")
        if stored.state == "preparing":
            raise LedgerProtocolConflict("A preparing dispatch cannot leave recovery")
        if stored.recovery_complete:
            return
        updated = LedgerDispatch.model_validate(
            {
                **stored.model_dump(),
                "recovery_complete": True,
                "updated_at": datetime.now(UTC),
            }
        )
        self._commit(plan.scope, [ConditionalEntity(plan.row_key, updated, current[1])])

    def finalize_uncertain(self, identity: LedgerAttemptIdentity) -> None:
        self._update_attempt(
            identity,
            lambda summary, attempt, now: (
                (summary, attempt)
                if attempt.state in {"settled", "cancelled", "upper_bound"}
                else transition_ledger_attempt(summary, attempt, "upper_bound", now)
            ),
        )
