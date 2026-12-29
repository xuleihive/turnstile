from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID, uuid4

import azure.functions as func
import psycopg
import pytest
from psycopg_pool import PoolTimeout

from backend.services.budget_service import BudgetConflictError, TokenBudgetService
from functions.telemetry.function_app import process_usage_events
from tests.backend.persistence.test_price_sync_concurrency import (
    pricing_postgres as pricing_postgres,
)
from tests.backend.persistence.test_price_sync_concurrency import pricing_postgres_cluster
from tests.backend.telemetry.test_atomic_ledger import completion, identity, summary
from tests.backend.telemetry.test_processor import (
    GATEWAY_ID,
    RecordingRepository,
    execution_event,
    schema_two_event,
)
from tests.platform.infrastructure.test_envoy_cache_adapter import execution_row, load_shipper
from turnstile_core.domain.billable_requests import BillableRequestPlan
from turnstile_core.domain.gateway_targets import canonical_usage_id_v2, gateway_deployment_id_for
from turnstile_core.domain.ledger import (
    BudgetPriceProjection,
    BudgetRecoveryApprovalWrite,
    BudgetReservationAdmission,
    BudgetReservationResolutionWrite,
    LedgerAdmissionReceipt,
    LedgerDispatch,
    LedgerPolicyUpdate,
    LedgerProtocolConflict,
    LedgerScope,
    StreamReservationBinding,
    complete_ledger,
    reserve_ledger,
    settle_ledger,
    transition_ledger_attempt,
)
from turnstile_core.domain.model_router import ROUTER_OBSERVATION_PREFIX
from turnstile_core.domain.models import (
    BudgetScopeType,
    ModelPrice,
    ReconciledUsage,
    TokenBudgetWrite,
    UsageEvent,
    UsageRequestDetail,
    UsageRequestSummary,
)
from turnstile_core.ingestion.processor import CoefficientResolver, UsageProcessor
from turnstile_core.integrations.atomic_ledger import AtomicTableLedger
from turnstile_core.integrations.budget_completion import BudgetCompletionClient
from turnstile_core.integrations.ledger import (
    LedgerReservation,
    LedgerSyncService,
    application_partition_key,
    partition_key,
    reservation_row_key,
)
from turnstile_core.integrations.router_table_projection import RouterTableProjector
from turnstile_core.persistence.in_memory import InMemoryRepository
from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy, UsageFilters
from turnstile_core.services.application_access import ApplicationAccessService
from turnstile_core.services.budget_settlement import (
    BudgetRecoveryService,
    BudgetReservationService,
    BudgetSettlementService,
)


def encoded_receipts(receipts: list[LedgerAdmissionReceipt]) -> str:
    return base64.b64encode(json.dumps([
        receipt.model_dump(mode="json") for receipt in receipts
    ]).encode()).decode()


@pytest.mark.parametrize("body", [
    b'{"model":"unit\\u0000model"}',
    b'{"model":"unit\\ud800model"}',
    b'{"model":"unit","extra":NaN}',
])
def test_failed_event_retains_exact_bytes_once_with_safe_error_text(
    pricing_postgres: tuple[str, Event], body: bytes,
) -> None:
    info, _waiting = pricing_postgres
    repository = PostgreSqlOpsDbProxy(info)
    processor = UsageProcessor(repository, CoefficientResolver({}))
    error = ValueError("unit\x00\ud800failure")
    try:
        assert processor.retain_failed_event(body, error)
        assert processor.retain_failed_event(body, error)
        with psycopg.connect(info) as connection:
            retained = connection.execute(
                "SELECT body, error_type, reason, body_sha256 "
                "FROM usage_ingestion_failure WHERE body = %s",
                (body,),
            ).fetchall()
        assert retained == [
            (body, "ValueError", str(error).encode("unicode_escape").decode("ascii"),
             hashlib.sha256(body).digest()),
        ]
        with (psycopg.connect(info) as connection,
              pytest.raises(psycopg.errors.RaiseException, match="ingestion failure evidence")):
            connection.execute("DELETE FROM usage_ingestion_failure WHERE body = %s", (body,))
    finally:
        processor.close()


@contextmanager
def _ingestion_case(
    info: str, mode: Literal["tokens", "usd"], *, age_hours: int = 25,
) -> Iterator[tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]]]:
    repository = PostgreSqlOpsDbProxy(info)
    admitted_at = datetime.now(UTC) - timedelta(hours=age_hours)
    period = admitted_at.date().replace(day=1)
    epoch, application_id, subscription_id, model_id = uuid4(), uuid4(), uuid4(), uuid4()
    correlation, caller, person = uuid4().hex, uuid4().hex, f"{uuid4().hex}@example.test"
    subscription = f"ingestion-{subscription_id}"
    service = (
        "/subscriptions/unit/resourceGroups/unit/providers/Microsoft.ApiManagement/service/unit"
    )
    price = ModelPrice(input_price_per_million=10, cached_price_per_million=1,
                       cache_write_price_per_million=20, output_price_per_million=30)
    projection = BudgetPriceProjection.create(model_id, price, admitted_at)
    try:
        with psycopg.connect(info, autocommit=True) as connection:
            connection.execute(
                """INSERT INTO apim_target_metadata (
                   gateway_profile_id, arm_resource_id, tenant_id, subscription_id,
                   resource_group, service_name, api_id, api_path, service_tier,
                   tier_family, service_location, ownership_mode
                   ) VALUES (%s,%s,%s,%s,'unit','unit','unit','unit','Developer',
                             'classic','unit','adopted') ON CONFLICT DO NOTHING""",
                (GATEWAY_ID, service, uuid4(), uuid4()),
            )
            connection.execute(
                """INSERT INTO gateway_deployment (
                   id, apim_target_id, native_gateway_id, kind, display_name,
                   hosting_mode, lifecycle_ownership
                   ) VALUES (%s,%s,'managed','managed','Unit','azure_managed','customer')
                   ON CONFLICT DO NOTHING""",
                (gateway_deployment_id_for(GATEWAY_ID, "managed"), GATEWAY_ID),
            )
        repository.sync_gateway_applications(GATEWAY_ID, [{
            "application_id": application_id, "subscription_id": subscription_id,
            "apim_subscription_id": subscription, "slug": subscription,
            "display_name": subscription, "application_type": "service", "system_managed": False,
            "state": "active", "scope_type": "api", "scope_id": "unit", "scope_exists": True,
        }], "unit", period, 10000, 10000)
        receipts = []
        for scope in (
            LedgerScope(scope_type="person", scope_id=person, period_start=period),
            LedgerScope(
                scope_type="application", scope_id=str(application_id), period_start=period,
            ),
        ):
            kind, scope_id = scope.scope_type, scope.scope_id
            receipt = LedgerAdmissionReceipt(
                identity=identity(correlation, scope=scope, gateway_profile_id=GATEWAY_ID,
                                  admitted_at=admitted_at, model_id=str(model_id)),
                epoch=epoch, reserved_tokens=2000, budget_mode=mode,
                reserved_usd=Decimal("0.5") if mode == "usd" else None,
                price_snapshot=projection if mode == "usd" else None,
            )
            receipts.append(receipt)
            with psycopg.connect(info, autocommit=True) as connection:
                connection.execute(
                    """INSERT INTO budget_execution_scope (
                       scope_type, scope_id, period_start, epoch, state,
                       admitted_after, legacy_fence_verified_at
                       ) VALUES (%s,%s,%s,%s,'active',%s,%s)""",
                    (kind, scope_id, period, epoch, admitted_at, admitted_at),
                )
                if mode == "usd":
                    connection.execute(
                        """UPDATE budget_execution_scope SET budget_mode = 'usd',
                           desired_usd_limit = 1 WHERE scope_type = %s AND scope_id = %s
                           AND period_start = %s""", (kind, scope_id, period),
                    )
        row = execution_row(
            timestamp=admitted_at.isoformat(), request_id=caller, correlation_id=correlation,
            user_id=person, model_id=str(model_id), model=str(model_id),
            gateway_profile_id=str(GATEWAY_ID), apim_service_id=service,
            native_gateway_id="managed", native_gateway_instance_id="managed",
            gateway_is_managed="true", apim_subscription_id=subscription,
            application_actor_type="person", application_actor_id=person,
            usage_id=canonical_usage_id_v2(GATEWAY_ID, service, "managed", correlation),
            budget_execution=encoded_receipts(receipts),
        )
        yield repository, row, receipts
    finally:
        repository.close()


@pytest.fixture(params=["tokens", "usd"])
def ingestion_case(
    pricing_postgres: tuple[str, Event], request: pytest.FixtureRequest,
) -> Iterator[tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]]]:
    with _ingestion_case(pricing_postgres[0], request.param) as case:
        yield case


def observer_event(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
    event = load_shipper().normalize_access_row({**row, **changes})
    assert event is not None
    UsageEvent.model_validate(event)
    return cast(dict[str, Any], event)


def test_observer_transport_failure_preserves_raw_status_and_disconnect_reason() -> None:
    raw = load_shipper().normalize_access_row(execution_row(
        response_code=0, response_flags="DC",
        response_code_details="downstream_remote_disconnect",
    ))
    assert raw is not None
    parsed = UsageEvent.model_validate(raw)
    assert parsed.status == "0" and parsed.status_code == 0
    assert parsed.estimated and not parsed.usage_complete
    assert parsed.error_message is not None
    assert "DC" in parsed.error_message
    assert "downstream_remote_disconnect" in parsed.error_message


def test_transport_status_cannot_turn_attached_counters_into_complete_usage() -> None:
    repository = RecordingRepository()
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(execution_event(status="0", status_code=0))
    assert repository.records[0].estimated
    assert repository.records[0].usd_cost is None
    assert repository.execution_writes[0]["complete"] is False


def test_batch_continues_after_a_reliably_retained_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    processor = MagicMock()
    processor.process.side_effect = [ValueError("single event failed"), True]
    processor.retain_failed_event.return_value = True
    bad, good = MagicMock(), MagicMock()
    bad.get_body.return_value = b'{"id":"bad"}'
    good.get_body.return_value = b'{"id":"good"}'
    processing_error = None
    with patch("functions.telemetry.function_app._processor", return_value=processor):
        try:
            process_usage_events.build().get_user_function()([bad, good])
        except ValueError as error:
            processing_error = error
    assert processor.process.call_count == 2
    assert processing_error is None
    processor.close.assert_called_once_with()
    assert hashlib.sha256(b'{"id":"bad"}').hexdigest() in caplog.text
    assert '"id":"bad"' not in caplog.text


@pytest.mark.parametrize("error", [
    psycopg.OperationalError("Unit connection lost"),
    psycopg.errors.ConnectionFailure("Unit connection failed"),
    psycopg.errors.DeadlockDetected("Unit deadlock"),
    psycopg.errors.SerializationFailure("Unit serialization failure"),
    psycopg.errors.DiskFull("Unit temporary capacity"),
    psycopg.errors.AdminShutdown("Unit restart"),
    psycopg.errors.LockNotAvailable("Unit lock unavailable"),
    PoolTimeout("Unit pool timeout"),
])
def test_transient_database_errors_retry_without_parking(error: psycopg.OperationalError) -> None:
    processor = MagicMock()
    processor.process.side_effect = error
    processor.retain_failed_event.return_value = True
    event = func.EventHubEvent(body=b'{"id":"unit-transient"}')
    with (patch("functions.telemetry.function_app._processor", return_value=processor),
          pytest.raises(type(error))):
        process_usage_events.build().get_user_function()([event])
    processor.retain_failed_event.assert_not_called()
    processor.close.assert_called_once_with()


@pytest.mark.parametrize("model", ["unit\x00model", "unit\ud800model"])
def test_poison_body_is_retained_and_same_batch_good_event_is_written(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    model: str,
) -> None:
    repository, row, _receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    original_process = processor.process
    poison = {"id": "unit-poison", "model": model}
    bodies = [json.dumps(value).encode() for value in (
        {"id": "unit-first", "model": "unit"}, poison, observer_event(row),
    )]

    def process(payload: dict[str, Any]) -> bool:
        if payload["id"] in {"unit-first", "unit-poison"}:
            raise ValueError("unit\x00\ud800failure")
        return original_process(payload)

    with (patch("functions.telemetry.function_app._processor", return_value=processor),
            patch.object(processor, "process", side_effect=process),
            patch.object(processor, "close")):
        for _attempt in range(2):
            process_usage_events.build().get_user_function()([
                func.EventHubEvent(body=body) for body in bodies
            ])
    with repository._connection() as connection:
        retained = connection.execute(
            "SELECT body, reason FROM usage_ingestion_failure WHERE body = %s", (bodies[1],),
        ).fetchall()
        assert len(retained) == 1 and retained[0]["body"] == bodies[1]
        assert "\x00" not in retained[0]["reason"] and "\ud800" not in retained[0]["reason"]
        assert connection.execute(
            "SELECT count(*) AS total FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()["total"] == 1


def test_index_size_failure_is_parked_once_and_good_usage_continues(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, _receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    bad = observer_event(row, workflow="".join(uuid4().hex for _part in range(188)))
    good = observer_event(row)
    bad_body = json.dumps(bad).encode()
    with (patch("functions.telemetry.function_app._processor", return_value=processor),
          patch.object(processor, "close")):
        for _attempt in range(2):
            process_usage_events.build().get_user_function()([
                func.EventHubEvent(body=bad_body),
                func.EventHubEvent(body=json.dumps(good).encode()),
            ])
    with repository._connection() as connection:
        retained = connection.execute(
            "SELECT error_type FROM usage_ingestion_failure WHERE body = %s", (bad_body,),
        ).fetchall()
        assert len(retained) == 1 and retained[0]["error_type"] == "ProgramLimitExceeded"
        assert connection.execute(
            "SELECT id FROM token_usage WHERE id = %s", (good["id"],),
        ).fetchone() is not None


@pytest.mark.parametrize("placeholder", [False, True])
def test_postgres_transport_usage_retains_holds_and_late_exact_settles_both_scopes_once(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    placeholder: bool,
) -> None:
    repository, row, receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    if placeholder:
        assert processor.process(observer_event(row, output_tokens=None))
    failed = observer_event(row, response_code=0, response_flags="DC",
                            response_code_details="downstream_remote_disconnect")
    assert processor.process(failed)
    assert processor.process(failed)
    observed_at = UsageEvent.model_validate(failed).ts
    assert repository.oldest_unreconciled_usage(observed_at) is None
    assert repository.apply_reconciled_usage([ReconciledUsage(
        correlation_id=row["correlation_id"], input_tokens=72, cached_tokens=1128, output_tokens=30,
    )]) == 0
    detail = repository.get_usage_request(row["correlation_id"])
    assert detail is not None
    parsed_detail = UsageRequestDetail.model_validate(detail)
    assert parsed_detail.status_code is None and parsed_detail.gateway_status_code is None
    assert parsed_detail.error_message and "DC" in parsed_detail.error_message
    listed = repository.list_usage_requests(
        observed_at, observed_at + timedelta(seconds=1), UsageFilters(user_id=row["user_id"]), 10,
    )
    assert len(listed) == 1
    parsed_summary = UsageRequestSummary.model_validate(listed[0])
    assert parsed_summary.status_code is None and parsed_summary.gateway_status_code is None
    with repository._connection() as connection:
        stored = connection.execute("SELECT * FROM token_usage WHERE id = %s",
                                    (row["usage_id"],)).fetchone()
        assert stored["status"] == "0" and stored["status_code"] == 0
        assert stored["estimated"] and stored["usd_cost"] is None
        assert "DC" in stored["error_message"]
        assert "downstream_remote_disconnect" in stored["error_message"]
        assert stored["ingest_error"] and stored["input_tokens"] == stored["output_tokens"] == 0
        assert connection.execute(
            "SELECT usage_complete, identity, price_snapshot FROM budget_execution_attempt "
            "WHERE usage_id = %s ORDER BY scope_type", (row["usage_id"],),
        ).fetchall() == [{
            "usage_complete": False, "identity": receipt.identity.model_dump(mode="json"),
            "price_snapshot": receipt.price_snapshot.model_dump(mode="json")
            if receipt.price_snapshot else None,
        } for receipt in reversed(receipts)]
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_settlement_task task "
            "JOIN budget_execution_attempt attempt "
            "USING(scope_type,scope_id,period_start,attempt_key) "
            "WHERE attempt.usage_id = %s", (row["usage_id"],),
        ).fetchone()["total"] == 0
    for assignment in (
        "estimated = false", "status = '200'", "usd_cost = 0", "ingest_error = NULL",
    ):
        with pytest.raises(psycopg.errors.CheckViolation), repository._connection() as connection:
            connection.execute(
                f"UPDATE token_usage SET {assignment} WHERE id = %s", (row["usage_id"],),
            )
    eligible = repository.unverified_execution_attempts(limit=32)
    states = {}
    for receipt in receipts:
        assert receipt.identity in eligible
        initial = summary(limit=10000, scope=receipt.identity.scope, epoch=receipt.epoch,
                          budget_mode=receipt.budget_mode,
                          usd_limit=Decimal("1") if receipt.budget_mode == "usd" else None)
        reserved, attempt = reserve_ledger(
            initial, receipt.identity, receipt.reserved_tokens, receipt.identity.admitted_at,
            reserved_usd=receipt.reserved_usd, price_snapshot=receipt.price_snapshot,
        )
        bounded, attempt = transition_ledger_attempt(
            reserved, attempt, "upper_bound", datetime.now(UTC),
        )
        assert bounded.available_usd == reserved.available_usd
        assert bounded.available_tokens == reserved.available_tokens
        assert attempt.actual_tokens is None and attempt.actual_usd is None
        assert (bounded.upper_bound_usd == Decimal("0.5") if receipt.budget_mode == "usd"
                else bounded.upper_bound_tokens == 2000)
        repository.complete_execution_finalization(receipt.identity)
        states[receipt.identity.scope.scope_type] = (bounded, attempt)
    complete = observer_event(row)
    if receipts[0].budget_mode == "usd":
        processor._prices = {row["model_id"]: ModelPrice(
            input_price_per_million=999, cached_price_per_million=999,
            cache_write_price_per_million=999, output_price_per_million=999,
        )}
    assert processor.process(complete)
    assert processor.process(complete)
    for _scope in receipts:
        task = repository.claim_budget_settlement(usage_id=row["usage_id"])
        assert task is not None and task.charge.evidence_rank == 3
        kind = task.charge.identity.scope.scope_type
        bounded, attempt = states[kind]
        settled, retained = settle_ledger(bounded, attempt, task.charge, datetime.now(UTC))
        duplicate, duplicate_attempt = settle_ledger(
            settled, retained, task.charge, datetime.now(UTC),
        )
        assert duplicate is settled and duplicate_attempt is retained
        assert task.charge.total_tokens == 1230
        if receipts[0].budget_mode == "usd":
            assert task.charge.actual_usd == settled.confirmed_usd == Decimal("0.00518")
            assert settled.available_usd is not None and bounded.available_usd is not None
            assert settled.available_usd - bounded.available_usd == Decimal("0.49482")
            assert settled.upper_bound_usd == settled.active_reserved_usd == 0
        else:
            assert settled.confirmed_tokens == 1230
            assert settled.available_tokens - bounded.available_tokens == 770
            assert settled.upper_bound_tokens == settled.active_reserved_tokens == 0
        assert repository.complete_budget_settlement(task)
        assert not repository.complete_budget_settlement(task)
    assert processor.process(failed)
    assert processor.process(complete)
    assert repository.claim_budget_settlement(usage_id=row["usage_id"]) is None
    with repository._connection() as connection:
        exact = connection.execute("SELECT * FROM token_usage WHERE id = %s",
                                   (row["usage_id"],)).fetchone()
        assert exact["status_code"] == 200 and not exact["estimated"]
        assert exact["error_message"] is None and exact["ingest_error"] is None
        if receipts[0].price_snapshot is not None:
            assert exact["usd_cost"] == Decimal("0.00518")
            assert exact["usd_price_sha256"] == receipts[0].price_snapshot.price_sha256
            changed = [receipt.model_copy(update={"reserved_usd": Decimal("0.6")})
                       for receipt in receipts]
            with pytest.raises(ValueError, match="immutable"):
                processor.process(observer_event(row, budget_execution=encoded_receipts(changed)))
            assert connection.execute(
                "SELECT DISTINCT reserved_usd FROM budget_execution_attempt WHERE usage_id = %s",
                (row["usage_id"],),
            ).fetchall() == [{"reserved_usd": Decimal("0.5")}]
            changed_price = BudgetPriceProjection.create(
                receipts[0].price_snapshot.model_id,
                ModelPrice(input_price_per_million=999, cached_price_per_million=999,
                           cache_write_price_per_million=999, output_price_per_million=999),
                receipts[0].price_snapshot.updated_at,
            )
            drifted = [receipt.model_copy(update={"price_snapshot": changed_price})
                       for receipt in receipts]
            with pytest.raises(ValueError, match="immutable"):
                processor.process(observer_event(row, budget_execution=encoded_receipts(drifted)))
            assert connection.execute(
                "SELECT DISTINCT price_snapshot FROM budget_execution_attempt WHERE usage_id = %s",
                (row["usage_id"],),
            ).fetchall() == [{
                "price_snapshot": receipts[0].price_snapshot.model_dump(mode="json"),
            }]


@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("late_receipt", [False, True])
def test_postgres_late_transport_failure_preserves_recovered_usage_and_admission_prices(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    recovered: bool, late_receipt: bool,
) -> None:
    repository, row, receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(observer_event(row, output_tokens=None))
    if recovered:
        assert repository.apply_reconciled_usage([ReconciledUsage(
            correlation_id=row["correlation_id"], input_tokens=72, output_tokens=30,
            cached_tokens=None,
        )]) == 1
    with repository._connection() as connection:
        before = connection.execute(
            "SELECT * FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()
    assert before["estimated"] and before["usd_cost"] is None
    assert before["input_tokens"] == (72 if recovered else 0)
    assert before["output_tokens"] == (30 if recovered else 0)
    if receipts[0].price_snapshot is not None:
        assert before["usd_price_sha256"] == receipts[0].price_snapshot.price_sha256
        assert before["input_price_per_million"] == 10
    processor._prices = {row["model_id"]: ModelPrice(
        input_price_per_million=999, cached_price_per_million=999,
        cache_write_price_per_million=999, output_price_per_million=999,
    )}
    failed = observer_event(
        row, response_code=0, response_flags="DC",
        response_code_details="downstream_remote_disconnect",
        budget_execution=row["budget_execution"] if late_receipt else "",
    )
    assert processor.process(failed)
    assert processor.process(failed)
    with repository._connection() as connection:
        after = connection.execute(
            "SELECT * FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()
        expected = before if recovered else {
            **before, "status": "0", "status_code": 0,
            "error_message": failed["error_message"],
            "ingest_error": failed["ingest_error"] or "transport_failure_usage_unknown",
        }
        assert after == expected
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_settlement_task task "
            "JOIN budget_execution_attempt attempt "
            "USING(scope_type,scope_id,period_start,attempt_key) "
            "WHERE attempt.usage_id = %s", (row["usage_id"],),
        ).fetchone()["total"] == 0


@pytest.mark.parametrize(("status_code", "reconciled"), [
    (0, False), (200, False), (200, True), (400, False), (504, False),
])
def test_late_transport_and_unreconciled_repository_parity(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    status_code: int, reconciled: bool,
) -> None:
    repository, row, _receipts = ingestion_case
    memory = InMemoryRepository()
    processor = UsageProcessor(repository, CoefficientResolver({}))
    record = processor.normalize(observer_event(row, response_code=status_code, output_tokens=None))
    assert record is not None and record.estimated
    repository.write_token_usage(record)
    memory.write_token_usage(record)
    correction = ReconciledUsage(
        correlation_id=record.correlation_id, input_tokens=72, output_tokens=30,
        cached_tokens=None,
    )
    if reconciled:
        assert repository.apply_reconciled_usage([correction]) == 1
        assert memory.apply_reconciled_usage([correction]) == 1
    failed = record.model_copy(update={
        "status": "0", "status_code": 0, "estimated": True,
        "error_message": "Unit transport failed", "ingest_error": "transport_failure_usage_unknown",
        "usd_cost": None,
    })
    repository.write_token_usage(failed)
    memory.write_token_usage(failed)
    fields = {"status", "status_code", "estimated", "input_tokens", "output_tokens", "ingest_error"}
    with repository._connection() as connection:
        stored = connection.execute(
            "SELECT * FROM token_usage WHERE id = %s", (record.id,),
        ).fetchone()
    assert {field: stored[field] for field in fields} == memory.usage_records[0].model_dump(
        include=fields,
    )
    expected_status = (
        0 if status_code == 0 or (status_code == 200 and not reconciled) else status_code
    )
    assert stored["status_code"] == expected_status
    if expected_status == 0:
        since = record.ts - timedelta(seconds=1)
        assert repository.oldest_unreconciled_usage(since) is None
        assert memory.oldest_unreconciled_usage(since) is None
        assert repository.apply_reconciled_usage([correction]) == 0
        assert memory.apply_reconciled_usage([correction]) == 0


@pytest.mark.parametrize("status_code", [0, 200, 400, 429, 500, 504])
def test_postgres_transport_and_http_outcomes_share_query_failure_contract(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    status_code: int,
) -> None:
    repository, row, receipts = ingestion_case
    raw = observer_event(row, response_code=status_code,
                         response_flags="DC" if status_code == 0 else "-")
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(raw)
    memory = InMemoryRepository()
    record = processor.normalize(raw)
    assert record is not None
    memory.write_token_usage(
        record, processor._application_attribution(UsageEvent.model_validate(raw)),
    )
    observed_at = UsageEvent.model_validate(raw).ts
    until = observed_at + timedelta(seconds=1)
    filters = UsageFilters(user_id=row["user_id"])
    success = 100 <= status_code < 400
    overview = repository.executive_overview(observed_at, until, filters)["totals"]
    distribution = repository.distribution(observed_at, until, "user", filters, 10)
    assert len(distribution) == 1
    for totals in (overview, distribution[0],
                   memory.executive_overview(observed_at, until, filters)["totals"],
                   memory.distribution(observed_at, until, "user", filters, 10)[0]):
        assert totals["total_requests"] == 1
        assert totals["success_requests"] == int(success)
        assert totals["client_error_requests"] == int(400 <= status_code < 500)
        assert totals["server_error_requests"] == int(status_code == 0 or status_code >= 500)
        assert (
            totals["success_requests"] + totals["client_error_requests"]
            + totals["server_error_requests"]
        ) == totals["total_requests"]
        assert totals["error_rate"] == (0 if success else 100)
    for storage in (repository, memory):
        trends = storage.trends(observed_at, until, "hour", "none", "UTC", filters)
        assert sum(
            point["totals"]["failed_calls"] for point in trends["points"]
        ) == int(not success)
    activity = repository.gateway_application_usage_activity(
        UUID(receipts[1].identity.scope.scope_id), observed_at, until, "hour", "UTC",
    )
    assert len(activity) == 1
    assert activity[0]["totals"]["calls"] == 1
    assert activity[0]["totals"]["failed_calls"] == int(not success)
    assert memory.gateway_application_usage_activity(
        UUID(receipts[1].identity.scope.scope_id), observed_at, until, "hour", "UTC",
    )[0]["totals"]["failed_calls"] == int(not success)
    detail = memory.get_usage_request(row["correlation_id"])
    assert detail is not None
    parsed = UsageRequestDetail.model_validate(detail)
    assert parsed.status_code == parsed.gateway_status_code == (status_code or None)
    rule = repository.create_anomaly_rule({
        "name": "Ingestion failure", "description": "", "metric": "error_rate_percent",
        "threshold_mode": "absolute", "threshold_value": 100, "minimum_sample_size": 1,
        "severity": "warning", "scope_type": "user", "scope_id": row["user_id"],
        "enabled": True, "updated_by": "unit",
    })
    anomalies = repository.list_usage_anomalies(observed_at, until, filters, 100)
    failures = [item for item in anomalies if item["rule_id"] == str(rule["id"])]
    assert len(failures) == int(not success)
    if failures:
        assert failures[0]["actual_value"] == 100
    with repository._connection() as connection:
        stored = connection.execute(
            "SELECT status, status_code FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()
        assert stored == {"status": str(status_code), "status_code": status_code}


@pytest.mark.parametrize("measured,first_stream", [(True, True), (True, False), (False, False)])
def test_diagnostic_failure_preserves_previous_measured_usage(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    measured: bool, first_stream: bool,
) -> None:
    repository, row, receipts = ingestion_case
    memory = InMemoryRepository()
    deployment_id = gateway_deployment_id_for(GATEWAY_ID, "managed")
    target = repository.get_apim_target(GATEWAY_ID)
    deployment = repository.get_gateway_deployment(deployment_id)
    assert target is not None and deployment is not None
    memory.apim_targets[GATEWAY_ID] = target
    memory.gateway_deployments[deployment_id] = deployment
    memory.sync_gateway_applications(GATEWAY_ID, [{
        "audit_id": uuid4(),
        "application_id": receipts[1].identity.scope.scope_id, "subscription_id": uuid4(),
        "apim_subscription_id": row["apim_subscription_id"], "slug": "unit",
        "display_name": "Unit", "application_type": "service", "system_managed": False,
        "state": "active", "scope_type": "api", "scope_id": "unit", "scope_exists": True,
    }], "unit", receipts[0].identity.scope.period_start, 10000, 10000)
    event = observer_event(
        row, budget_execution=None, api_format="openai_responses",
        response_content_type="application/json", response_code=200, response_status="completed",
        last_event_type="response.completed", prompt_tokens=300,
        output_tokens=100 if measured else None, total_tokens=400 if measured else None,
        cache_read_tokens=0, cache_write_tokens=0,
    )
    diagnostic = ReconciledUsage(
        correlation_id=row["correlation_id"], provider_error_code="rate_limit_exceeded",
        api_id="unit", gateway_resource_id=row["apim_service_id"],
        observed_at=receipts[0].identity.admitted_at, diagnostic_total_tokens=43418,
    )
    unknown = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
    )
    conflict = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.failed", responses_status="failed", responses_total=900,
    )
    for store in (repository, memory):
        processor = UsageProcessor(store, CoefficientResolver({}))
        if first_stream:
            assert processor.process(unknown)
        assert processor.process(event)
        assert store.apply_reconciled_usage([diagnostic]) == int(not measured)
        assert store.apply_reconciled_usage([diagnostic]) == 0
        if measured:
            assert processor.process(unknown)
            with pytest.raises(ValueError, match="Conflicting verified stream total"):
                processor.process(conflict)
        for receipt in receipts:
            scope = receipt.identity.scope
            month = scope.period_start
            end = (month + timedelta(days=32)).replace(day=1)
            assert store.budget_scope_confirmed_tokens(
                scope.scope_type, scope.scope_id, month, end,
            ) == (400 if measured else 0)


def test_stream_failure_does_not_promote_diagnostic_usage(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, _receipts = ingestion_case
    raw = observer_event(
        row, api_format="openai_responses", response_code=200, responses_event="response.failed",
        responses_status="failed", responses_error="rate_limit_exceeded",
        prompt_tokens=43418, output_tokens=0, total_tokens=43418,
    )
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    placeholder = {**raw, "provider_outcome": "unknown", "provider_error_code": None}
    assert processor.process(placeholder) and processor.process(raw)
    assert processor.process(placeholder) and processor.process(raw)
    assert repository.apply_reconciled_usage([ReconciledUsage(
        correlation_id=row["correlation_id"], input_tokens=43418, output_tokens=0,
    )]) == 0
    observed = UsageEvent.model_validate(raw).ts
    until = observed + timedelta(seconds=1)
    filters = UsageFilters(user_id=row["user_id"])
    counts = repository.usage_request_counts(observed, until, filters)
    assert (counts["total_requests"], counts["success_requests"], counts["failed_requests"]) == (
        1, 0, 1,
    )
    assert counts["http_4xx_requests"] == counts["http_5xx_requests"] == 0
    listed, = repository.list_usage_requests(observed, until, filters, 10)
    detail = repository.get_usage_request(listed["trace_id"])
    assert detail is not None
    for trace in (listed, detail):
        assert trace["status_code"] == trace["gateway_status_code"] == 200
        assert trace["provider_outcome"] == "failed"
        assert trace["provider_error_code"] == "rate_limit_exceeded"
        assert trace["usage_available"] is False and trace["cost_available"] is False
    totals = repository.executive_overview(observed, until, filters)["totals"]
    assert totals["failed_requests"] == 1 and totals["error_rate"] == 100
    assert totals["total_tokens"] == totals["estimated_cost"] == 0
    assert totals["cost_unavailable_requests"] == totals["usage_unavailable_requests"] == 1
    with repository._connection() as connection:
        assert connection.execute(
            "SELECT usd_cost FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()["usd_cost"] is None
        assert connection.execute(
            """SELECT count(*) AS tasks FROM budget_settlement_task JOIN budget_execution_attempt
               USING(scope_type, scope_id, period_start, attempt_key) WHERE usage_id = %s""",
            (row["usage_id"],),
        ).fetchone()["tasks"] == 0


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("pending_limit", [False, True], ids=["synced", "pending-limit"])
def test_unpriced_stream_blocks_organization_usd_switch(late: bool, pending_limit: bool) -> None:
    with pricing_postgres_cluster() as (info, _), _ingestion_case(info, "tokens") as case:
        repo, row, receipts = case
        organization, department = "org-contoso-global", "department-platform"
        scope = receipts[0].identity.scope
        period = scope.period_start.strftime("%Y-%m")
        processor = UsageProcessor(repo, CoefficientResolver({}))
        failed = observer_event(
            row, organization_id=organization, department_id=department, budget_execution=None,
            api_format="openai_responses", response_code=200, responses_event="response.failed",
            responses_status="failed", responses_error="rate_limit_exceeded",
        )
        if late:
            assert processor.process({
                **failed, "provider_outcome": None, "provider_error_code": None,
                "stream_started_at": None,
            })
            assert repo.apply_reconciled_usage([ReconciledUsage(
                correlation_id=row["correlation_id"], input_tokens=43_418, output_tokens=0,
            )]) == 1
        assert processor.process(failed)
        service = TokenBudgetService(repo)
        limits: list[tuple[BudgetScopeType, str, int]] = [
            ("organization", organization, 200_000),
            ("department", department, 100_000),
            ("user", scope.scope_id, 50_000),
        ]
        for kind, key, limit in limits:
            service.save(period, kind, key, TokenBudgetWrite(token_limit=limit), "owner")
        policy, = (item for item in repo.pending_budget_policies() if item.scope == scope)
        assert policy.budget_mode == "tokens"
        repo.complete_budget_policy(policy)
        if pending_limit:
            service.save(
                period, "user", scope.scope_id, TokenBudgetWrite(token_limit=51_000), "owner",
            )
            update, = (item for item in repo.pending_budget_policies() if item.scope == scope)
            assert update.budget_mode == "tokens" and update.token_limit == 51_000
            assert update.revision > policy.revision
        before = repo.list_token_budgets(scope.period_start)
        pending = repo.pending_budget_policies()
        with pytest.raises(BudgetConflictError, match="unpriced usage"):
            service.save(
                period, "organization", organization,
                TokenBudgetWrite(budget_mode="usd", usd_limit=Decimal("1000")), "owner",
            )
        assert repo.list_token_budgets(scope.period_start) == before
        assert repo.pending_budget_policies() == pending
        observed = UsageEvent.model_validate(failed).ts
        usage = repo.token_usage_by_budget_scope(observed, observed + timedelta(seconds=1))
        assert {
            (item["scope_type"], item["scope_id"]): (
                item["used_tokens"], item["unpriced_usage_count"],
            ) for item in usage
        } == {(kind, key): (0, 1) for kind, key, _ in limits}


def test_application_list_keeps_execution_spend_separate_from_diagnostics() -> None:
    with (
        pricing_postgres_cluster() as (info, _),
        _ingestion_case(info, "tokens", age_hours=0) as case,
    ):
        repo, row, receipts = case
        receipt = receipts[1]
        scope = receipt.identity.scope
        app_id = UUID(scope.scope_id)
        month = scope.period_start
        admitted = receipt.identity.admitted_at
        raw = observer_event(
            row, budget_execution=None, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
        )
        processor = UsageProcessor(repo, CoefficientResolver({}))
        assert processor.process({
            **raw, "provider_outcome": None, "provider_error_code": None, "stream_started_at": None,
        })
        assert repo.apply_reconciled_usage([ReconciledUsage(
            correlation_id=row["correlation_id"], input_tokens=2500, output_tokens=0,
        )]) == 1
        read = Mock()
        service = ApplicationAccessService(repo, sync_available=False, read_execution_budget=read)

        def snapshot(expected: int) -> None:
            item, = (item for item in service.applications().items if item.id == app_id)
            assert item.usage.total_tokens == 2500
            assert item.budget is not None
            assert item.budget.used_tokens == expected
            assert item.budget.remaining_tokens == 10000 - expected
            assert item.budget.usage_percent == expected / 100
            assert item.budget.ledger_source == item.budget.ledger_status == "snapshot"
            read.assert_not_called()

        snapshot(2500)
        with repo._connection() as connection:
            connection.execute(
                """UPDATE budget_execution_scope SET seed_confirmed_tokens = 0
                   WHERE scope_type = 'application' AND scope_id = %s AND period_start = %s""",
                (scope.scope_id, month),
            )
        snapshot(0)
        # A Table completion can be applied before its raw usage arrives.
        repo.register_budget_dispatch(LedgerDispatch(
            owner=uuid4(), receipts=[receipt], caller_request_id=row["request_id"],
            state="dispatching", counting_basis={}, expires_at=admitted + timedelta(seconds=45),
            updated_at=admitted,
        ))
        repo.record_budget_completion(receipt, completion(500, observed_at=admitted.isoformat()))
        snapshot(0)
        task = repo.claim_budget_settlement()
        assert task is not None and task.charge.identity == receipt.identity
        assert repo.complete_budget_settlement(task)
        snapshot(500)
        with repo._connection() as connection:
            connection.execute(
                """UPDATE budget_execution_scope SET seed_confirmed_tokens = 100
                   WHERE scope_type = 'application' AND scope_id = %s AND period_start = %s""",
                (scope.scope_id, month),
            )
        snapshot(600)
        for mode in ("usd", "tokens"):
            repo.update_gateway_application_budget(app_id, month, {
                "budget_mode": mode, "token_limit": 10000 if mode == "tokens" else None,
                "usd_limit": Decimal("100") if mode == "usd" else None,
                "tokens_per_minute": 10000, "enforce": True, "warning_threshold_percent": 80,
            }, "unit")
            item, = (item for item in service.applications().items if item.id == app_id)
            assert item.budget is not None and item.budget.budget_mode == mode
            assert item.budget.used_tokens == item.usage.total_tokens == 2500
        read.assert_not_called()


def test_late_failure_excludes_preexisting_reconciled_diagnostics_from_budgets(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}))
    failed = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.failed", responses_status="failed",
        responses_error="rate_limit_exceeded",
    )
    assert processor.process({
        **failed, "provider_outcome": None, "provider_error_code": None, "stream_started_at": None,
    })
    assert repository.apply_reconciled_usage([ReconciledUsage(
        correlation_id=row["correlation_id"], input_tokens=43418, output_tokens=0,
    )]) == 1
    assert processor.process(failed)
    for receipt in receipts:
        scope = receipt.identity.scope
        start = scope.period_start
        end = (start + timedelta(days=32)).replace(day=1)
        assert repository.budget_scope_confirmed_tokens(
            scope.scope_type, scope.scope_id, start, end,
        ) == 0
        assert repository.settled_reservation_correlations(
            [row["correlation_id"]], scope_type=scope.scope_type, scope_id=scope.scope_id,
        ) == set()
    with repository._connection() as connection:
        stored = connection.execute(
            "SELECT input_tokens FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()
        assert stored["input_tokens"] == 43418
    application_id = UUID(receipts[1].identity.scope.scope_id)
    observed = UsageEvent.model_validate(failed).ts
    memory = InMemoryRepository()
    normalized = processor.normalize(failed)
    attribution = processor._application_attribution(UsageEvent.model_validate(failed))
    assert normalized is not None and attribution is not None
    memory.usage_records.append(normalized.model_copy(update={"input_tokens": 43418}))
    memory.usage_application_attributions[normalized.id] = attribution
    for storage in (repository, memory):
        usage, = storage.gateway_application_usage(start, end, [application_id])
        activity, = storage.gateway_application_usage_activity(
            application_id, observed - timedelta(seconds=1), observed + timedelta(seconds=1),
            "day", "UTC",
        )
        for totals in (usage, activity["totals"]):
            assert totals["input_tokens"] == totals["total_tokens"] == 0


@pytest.mark.parametrize("strict,json_response", [(False, True), (True, False), (True, True)])
def test_bound_response_projects_physical_scope_and_correct_month_before_releasing(
    strict: bool, json_response: bool,
) -> None:
    with pricing_postgres_cluster() as (info, _waiting):
        if strict:
            with psycopg.connect(info, autocommit=True) as connection:
                connection.execute(
                    "UPDATE budget_evidence_policy SET effective_at = clock_timestamp() "
                    "+ interval '10 milliseconds' WHERE version = 2"
                )
                connection.execute("SELECT pg_sleep(0.02)")
        with _ingestion_case(info, "tokens") as (repository, row, receipts):
            created = datetime(datetime.now(UTC).year + 1, 7, 31, 23, 59, 58, tzinfo=UTC)
            observed = created + timedelta(seconds=4)
            common = dict(
                timestamp=observed.isoformat(), budget_execution=None,
                api_format="openai_responses", response_code=200,
            )
            fields = (
                dict(response_content_type="application/json", response_status="completed",
                     prompt_tokens=70, output_tokens=30, total_tokens=100,
                     cache_read_tokens=0, cache_write_tokens=0)
                if json_response else
                dict(responses_event="response.completed", responses_status="completed",
                     responses_input=70, responses_output=30, responses_total=100,
                     responses_cache_read=0, responses_cache_write=0)
            )
            raw = observer_event(row, **common, **fields)
            assert raw["estimated"] is False
            assert UsageProcessor(repository, CoefficientResolver({})).process(raw)
            store = Mock()
            physical = {}
            for receipt in receipts:
                scope = receipt.identity.scope
                key = partition_key if scope.scope_type == "person" else application_partition_key
                pk = key(scope.scope_id, created.strftime("%Y-%m"))
                rk = reservation_row_key(created, row["correlation_id"])
                binding = StreamReservationBinding(
                    gateway_profile_id=GATEWAY_ID, service_id=row["apim_service_id"], api_id="unit",
                    native_gateway_id="managed", usage_id=row["usage_id"], started_at=created,
                    correlation_id=row["correlation_id"], partition_key=pk, row_key=rk,
                )
                physical[pk] = [LedgerReservation(
                    rk, row["correlation_id"], 500, created, stream_binding=binding,
                )]
            store.list_pending_partitions.return_value = list(physical)
            store.list_reservations.side_effect = physical.__getitem__
            store.delete_reservations.side_effect = lambda _partition, rows: len(rows)
            LedgerSyncService(repository, store)._project_budgets(observed + timedelta(hours=1))
            for pk, rows in physical.items():
                store.upsert.assert_any_call(pk, "C", {"ConfirmedUsed": 100 if strict else 0})
                store.delete_reservations.assert_any_call(pk, [rows[0].row_key])
            for receipt in receipts:
                scope = receipt.identity.scope
                assert [
                    repository.budget_scope_confirmed_tokens(
                        scope.scope_type, scope.scope_id, created.date().replace(day=1),
                        observed.date(),
                    ),
                    repository.budget_scope_confirmed_tokens(
                        scope.scope_type, scope.scope_id, observed.date(),
                        observed.date().replace(month=9),
                    ),
                ] == ([100, 0] if strict else [0, 100])


@pytest.fixture(params=["tokens", "usd"])
def stream_settlement_case(
    request: pytest.FixtureRequest, late: bool,
) -> Iterator[tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]]]:
    # The timer consumes a global queue. Each case needs its own admission history.
    with pricing_postgres_cluster() as (info, _waiting):
        if not late:
            with psycopg.connect(info, autocommit=True) as connection:
                connection.execute(
                    "UPDATE budget_evidence_policy SET effective_at = clock_timestamp() "
                    "+ interval '10 milliseconds' WHERE version = 2"
                )
                connection.execute("SELECT pg_sleep(0.02)")
        with _ingestion_case(info, request.param, age_hours=25 if late else 0) as case:
            yield case


@pytest.mark.parametrize("late", [False, True])
def test_execution_stream_total_releases_only_measured_token_difference(
    stream_settlement_case: tuple[
        PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt],
    ],
    late: bool,
) -> None:
    repository, row, receipts = stream_settlement_case
    first = receipts[0]
    admitted = first.identity.admitted_at
    person = first.identity.scope
    request = repository.begin_billable_request(BillableRequestPlan(
        operation_key=str(uuid4()), plan_sha256="a" * 64, scope_type="person",
        scope_id=person.scope_id, period_start=person.period_start, model_id=row["model_id"],
        model_key=row["model"], reserved_tokens=2000, admission_authority="apim_execution",
    ))
    row = {**row, "request_id": str(request.id)}
    dispatch = LedgerDispatch(
        owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
        state="dispatching", counting_basis={"responses_stream": True},
        expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
    )
    if late:
        repository.register_budget_dispatch(dispatch)
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    failed = observer_event(
        row, api_format="openai_responses", response_code=200, responses_event="response.failed",
        responses_status="failed", responses_error="rate_limit_exceeded",
        prompt_tokens=43418, output_tokens=0, total_tokens=43418,
    )
    assert processor.process(failed)
    states = {}
    for receipt in receipts:
        scope = receipt.identity.scope
        state, attempt = reserve_ledger(
            summary(limit=10000, scope=scope, epoch=receipt.epoch, budget_mode=receipt.budget_mode,
                    usd_limit=Decimal(1) if receipt.budget_mode == "usd" else None),
            receipt.identity, receipt.reserved_tokens, admitted,
            reserved_usd=receipt.reserved_usd, price_snapshot=receipt.price_snapshot,
        )
        states[scope.scope_type] = (state, attempt)
    ledger = AtomicTableLedger("https://unit.table.core.windows.net", "Unit")
    recovery = BudgetRecoveryService(repository, ledger)
    settlement = BudgetSettlementService(repository, ledger)

    def read(scope: LedgerScope, key: str) -> tuple[dict[str, Any], str] | None:
        state, attempt = states[scope.scope_type]
        if key == dispatch.row_key and scope != dispatch.scope:
            return None
        record = {"S": state, attempt.identity.row_key: attempt, dispatch.row_key: dispatch}[key]
        return record.model_dump(mode="json"), "version"

    def commit(scope: LedgerScope, changes: Any) -> None:
        nonlocal dispatch
        if changes[0].row_key == dispatch.row_key:
            dispatch = changes[0].document
            return
        states[scope.scope_type] = (changes[0].document, changes[1].document)

    with ledger, patch.object(ledger, "_read", read), patch.object(ledger, "_commit", commit):
        recovery.completions()
        assert settlement.drain() == 0
        if late:
            assert recovery.finalize_uncertain() == 2
            assert all(attempt.state == "upper_bound" for _, attempt in states.values())
            if first.budget_mode == "tokens":
                repository.approve_budget_resolution(BudgetReservationResolutionWrite(
                    id=uuid4(), receipt=receipts[1], reason="provider_result_unavailable",
                    evidence_sha256="b" * 64, accepts_late_usage=True,
                ), "owner")
                assert settlement.drain() == 1
                released = states["application"][1]
                assert released.state == "released" and released.actual_tokens is None
        total = observer_event(
            row, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
            responses_error="rate_limit_exceeded", responses_total=400,
        )
        assert total["verified_stream_total"] == 400 and not total["usage_complete"]
        assert processor.process(total)
        original = dispatch
        dispatch = dispatch.model_copy(update={"caller_request_id": "another-request"})
        recovery.completions(usage_id=row["usage_id"])
        assert settlement.drain() == 0
        dispatch = original
        assert recovery.completions() == (2 if first.budget_mode == "tokens" else 0)
        if not late:
            assert dispatch.recovery_complete
        conflicting = observer_event(
            row, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
            responses_total=900, responses_input=800, responses_output=100,
            responses_cache_read=100, responses_cache_write=0,
        )
        with pytest.raises(ValueError, match="Conflicting verified stream total"):
            processor.process(conflicting)
        settlement.drain()
        snapshot = states.copy()
        for state, attempt in states.values():
            if first.budget_mode == "tokens":
                assert attempt.state == "settled" and attempt.actual_tokens == 400
                assert state.confirmed_tokens == 400
                assert state.available_tokens == 9600
                assert state.active_reserved_tokens == state.upper_bound_tokens == 0
            else:
                assert attempt.actual_usd is None and state.available_usd == Decimal("0.5")
        assert processor.process(total)
        recovery.completions()
        settlement.drain()
        assert states == snapshot
        if first.budget_mode == "tokens":
            repository.finish_billable_request(
                request.id, actual_tokens=300 if late else 400,
                correlation_id=row["correlation_id"],
                evidence={"gateway_profile_id": str(GATEWAY_ID), "native_gateway_id": "managed"},
            )
            when = UsageEvent.model_validate(total).ts
            usage = repository.token_usage_by_budget_scope(when, when + timedelta(seconds=1))
            user, = (v for v in usage if v["scope_type"] == "user")
            assert user["used_tokens"] == 400 and user["unpriced_usage_count"] == 1
            status = repository.budget_execution_status(person)
            assert status is not None
            update = LedgerPolicyUpdate(
                scope=person, epoch=first.epoch, revision=status["policy_revision"],
                token_limit=10000, enforce=True, enabled=True,
            )
            assert repository.budget_switch_usage(update) == {"tokens": 400, "usd": None}
            for receipt in receipts:
                scope = receipt.identity.scope
                month = scope.period_start
                end = (month + timedelta(days=32)).replace(day=1)
                assert repository.budget_scope_confirmed_tokens(
                    scope.scope_type, scope.scope_id, month, end,
                ) == 400
            with pytest.raises(ValueError, match="Conflicting verified stream total"):
                processor.process(conflicting)
            with pytest.raises(ValueError, match="immutable"):
                processor.process(observer_event(
                    row, apim_service_id="unit",
                    usage_id=canonical_usage_id_v2(
                        GATEWAY_ID, "unit", "managed", row["correlation_id"],
                    ),
                    api_format="openai_responses", responses_event="response.failed",
                    responses_status="failed", responses_total=900,
                ))

        full = observer_event(
            row, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
            responses_error="rate_limit_exceeded", responses_total=400,
            responses_input=300, responses_output=100, responses_cache_read=100,
            responses_cache_write=0,
        )
        assert processor.process(full)
        recovery.completions()
        settlement.drain()
        for state, attempt in states.values():
            assert attempt.actual_tokens == 400 and attempt.stream_completion_applied
            if first.budget_mode == "tokens":
                assert state.confirmed_tokens == 400 and state.available_tokens == 9600
            else:
                assert state.confirmed_usd == Decimal("0.0051")
        assert not repository.pending_budget_completions(usage_id=row["usage_id"])
        if first.budget_mode == "tokens":
            opening = repository.budget_switch_usage(update)
            assert opening is not None and opening["tokens"] == 400


@pytest.mark.parametrize("outcome", ["limited", "interrupted", "transport"])
def test_approved_stream_recovery_is_scoped_and_preserves_late_usage(outcome: str) -> None:
    with pricing_postgres_cluster() as (info, _), _ingestion_case(info, "tokens") as (
        repository, row, receipts,
    ):
        first, target = receipts
        admitted = target.identity.admitted_at
        dispatch = LedgerDispatch(
            owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
            state="dispatching", counting_basis={"responses_stream": True},
            expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
        )
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        failed = observer_event(
            row, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
            responses_error="rate_limit_exceeded",
        )
        if outcome == "limited":
            # APIM starts timing before a large request body has been uploaded.
            placeholder = observer_event(
                row, api_format="openai_responses", response_code=200,
                timestamp=(admitted - timedelta(minutes=2)).isoformat(),
            )
            assert processor.process({**placeholder, "usage_event_source": "apim"})
            initial = failed
        else:
            initial = observer_event(
                row, api_format="openai_responses", response_flags="DC",
                response_code=0 if outcome == "transport" else 200,
            )
        assert processor.process(initial)
        states = {
            r.identity.scope.scope_type: reserve_ledger(
                summary(limit=10000, scope=r.identity.scope, epoch=r.epoch),
                r.identity, r.reserved_tokens, admitted,
            ) for r in receipts
        }
        ledger = AtomicTableLedger("https://unit.table.core.windows.net", "Unit")
        recovery = BudgetRecoveryService(repository, ledger)
        service = BudgetReservationService(repository, ledger)
        settlement = BudgetSettlementService(repository, ledger)

        def read(scope: LedgerScope, key: str) -> tuple[dict[str, Any], str]:
            state, attempt = states[scope.scope_type]
            record = (dispatch if key == dispatch.row_key else state if key == "S" else attempt)
            return record.model_dump(mode="json"), "version"

        def commit(scope: LedgerScope, changes: Any) -> None:
            nonlocal dispatch
            if changes[0].row_key == dispatch.row_key:
                dispatch = changes[0].document
            else:
                states[scope.scope_type] = (changes[0].document, changes[1].document)

        write = BudgetRecoveryApprovalWrite(
            id=uuid4(), scope=target.identity.scope, epoch=target.epoch,
            admitted_from=admitted, max_tokens=target.reserved_tokens, accepts_late_usage=True,
        )
        with ledger, patch.object(ledger, "_read", read), patch.object(ledger, "_commit", commit):
            assert recovery.recover_approved_streams() == 0
            approved = service.set_recovery(write, "owner")
            assert service.set_recovery(write, "owner") == approved
            with pytest.raises(LedgerProtocolConflict):
                service.set_recovery(write, "another-owner")
            revoke = write.model_copy(update={"id": uuid4(), "max_tokens": 0})
            service.set_recovery(revoke, "owner")
            assert service.set_recovery(write, "owner") == approved
            assert recovery.recover_approved_streams() == 0
            service.set_recovery(write.model_copy(update={
                "id": uuid4(), "max_tokens": target.reserved_tokens - 1,
            }), "owner")
            assert recovery.recover_approved_streams() == 0
            approved = service.set_recovery(write.model_copy(update={"id": uuid4()}), "owner")
            original = dispatch
            dispatch = original.model_copy(update={"caller_request_id": "different"})
            assert recovery.recover_approved_streams() == 0
            with repository._connection() as connection:
                assert connection.execute(
                    "SELECT completion_checked_at = '-infinity' AS untouched "
                    "FROM budget_execution_attempt WHERE scope_id = %s",
                    (target.identity.scope.scope_id,),
                ).fetchone()["untouched"]
            dispatch = original.model_copy(update={"counting_basis": {}})
            assert recovery.recover_approved_streams() == 0
            dispatch = original
            assert recovery.recover_approved_streams() == 1
            assert recovery.recover_approved_streams() == 0
            assert settlement.drain() == 1
            balance, released = states["application"]
            assert released.state == "released" and released.actual_tokens is None
            assert balance.available_tokens == 10000
            assert states["person"][0].available_tokens == 10000 - first.reserved_tokens
            with repository._connection() as connection:
                decision, = connection.execute(
                    "SELECT recovery_id, document FROM budget_execution_resolution "
                    "WHERE scope_id = %s", (target.identity.scope.scope_id,),
                ).fetchall()
                assert decision["recovery_id"] == approved.id
                assert decision["document"]["actor"] == "owner"
            assert processor.process({**failed, "verified_stream_total": 400})
            recovery.completions(usage_id=row["usage_id"])
            assert settlement.drain() == 2
            recovery.completions(usage_id=row["usage_id"])
            assert settlement.drain() == 0
            assert all(s.available_tokens == 9600 and a.actual_tokens == 400
                       for s, a in states.values())
            assert states["application"][1].resolution_evidence == released.resolution_evidence


def test_approved_recovery_rechecks_revocation_and_serializes_monthly_cap(
    pricing_postgres: tuple[str, Event],
) -> None:
    with _ingestion_case(pricing_postgres[0], "tokens", age_hours=2) as (repository, row, receipts):
        target = receipts[-1]
        admitted = target.identity.admitted_at
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        write = BudgetRecoveryApprovalWrite(
            id=uuid4(), scope=target.identity.scope, epoch=target.epoch,
            admitted_from=admitted, max_tokens=target.reserved_tokens, accepts_late_usage=True,
        )
        dispatches = {}
        for code in (0, 200):
            correlation = uuid4().hex
            receipt = target.model_copy(update={"identity": target.identity.model_copy(
                update={"correlation_id": correlation},
            )})
            dispatch = LedgerDispatch(
                owner=uuid4(), receipts=[receipt], caller_request_id=uuid4().hex,
                state="dispatching", counting_basis={"responses_stream": True},
                expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
            )
            repository.register_budget_dispatch(dispatch)
            dispatches[correlation] = dispatch.owner
            assert processor.process(observer_event(
                row, api_format="openai_responses", correlation_id=correlation,
                request_id=dispatch.caller_request_id, response_code=code, response_flags="DC",
                usage_id=canonical_usage_id_v2(
                    GATEWAY_ID, row["apim_service_id"], "managed", correlation,
                ), budget_execution=encoded_receipts([receipt]),
            ))
        repository.set_budget_recovery(write, "owner")
        candidates = repository.approved_stream_candidates(8)
        assert len(candidates) == 2
        repository.set_budget_recovery(write.model_copy(update={
            "id": uuid4(), "max_tokens": 0,
        }), "owner")

        def resolve(item: tuple[UUID, LedgerAdmissionReceipt]) -> bool:
            grant, admission = item
            return repository.resolve_approved_stream(
                grant, admission, dispatches[admission.identity.correlation_id],
            )

        assert not resolve(candidates[0])
        repository.set_budget_recovery(write.model_copy(update={"id": uuid4()}), "owner")
        candidates = repository.approved_stream_candidates(8)
        assert len(candidates) == 2
        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(resolve, candidates)) == [False, True]
        repository.set_budget_recovery(write.model_copy(update={"id": uuid4()}), "owner")
        assert not repository.approved_stream_candidates(8)
        with repository._connection() as connection:
            assert connection.execute(
                "SELECT count(*) AS n FROM budget_execution_resolution WHERE scope_id = %s",
                (target.identity.scope.scope_id,),
            ).fetchone()["n"] == 1


@pytest.mark.parametrize("case", [
    "apim_placeholder", "wrong_time", "fresh", "older_than_approval", "other_error", "usd",
    "completed", "known_total", "observer_unknown",
])
def test_recovery_filters_unproven_or_ineligible_streams(
    pricing_postgres: tuple[str, Event], case: str,
) -> None:
    mode: Literal["tokens", "usd"] = "usd" if case == "usd" else "tokens"
    with _ingestion_case(pricing_postgres[0], mode, age_hours=0 if case == "fresh" else 2) as (
        repository, row, receipts,
    ):
        target = receipts[-1]
        admitted = target.identity.admitted_at
        start = admitted - timedelta(minutes=90) if case == "wrong_time" else admitted
        write = BudgetRecoveryApprovalWrite(
            id=uuid4(), scope=target.identity.scope, epoch=target.epoch,
            admitted_from=(admitted + timedelta(microseconds=1)
                           if case == "older_than_approval" else admitted),
            max_tokens=target.reserved_tokens, accepts_late_usage=True,
        )
        if case == "usd":
            with pytest.raises(LedgerProtocolConflict):
                repository.set_budget_recovery(write, "owner")
            return
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        changes: dict[str, Any] = {
            "api_format": "openai_responses", "response_code": 200,
            "responses_event": "response.failed", "responses_status": "failed",
            "responses_error": "rate_limit_exceeded", "timestamp": start.isoformat(),
        }
        if case in {"apim_placeholder", "observer_unknown"}:
            changes = {"api_format": "openai_responses", "response_code": 200}
        if case == "completed":
            changes.update(responses_event="response.completed", responses_status="completed")
        if case == "other_error":
            changes["responses_error"] = "other_error"
        if case == "known_total":
            changes["responses_total"] = 42
        event = observer_event(row, **changes)
        if case == "apim_placeholder":
            event["usage_event_source"] = "apim"
        if case == "wrong_time":
            with pytest.raises(ValueError, match="stream start"):
                processor.process(event)
        else:
            assert processor.process(event)
        approval = repository.set_budget_recovery(write, "owner")
        eligible = [(i, r) for i, r in repository.approved_stream_candidates(32)
                    if i == approval.id]
        repository.set_budget_recovery(write.model_copy(update={
            "id": uuid4(), "max_tokens": 0,
        }), "owner")
        assert eligible == ([(approval.id, target)] if case == "observer_unknown" else [])


@pytest.mark.parametrize("observer_first", [False, True])
@pytest.mark.parametrize("proof", ["missing", "partial", "caller", "model"])
def test_stream_evidence_cannot_change_admission_membership(
    pricing_postgres: tuple[str, Event], observer_first: bool, proof: str,
) -> None:
    with _ingestion_case(pricing_postgres[0], "tokens") as (repository, row, receipts):
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        apim = {**observer_event(row, api_format="openai_responses", response_code=200),
                "usage_event_source": "apim"}
        changes: dict[str, Any] = {"budget_execution": None}
        if proof == "partial":
            changes["budget_execution"] = encoded_receipts(receipts[:1])
        if proof == "caller":
            changes["request_id"] = uuid4().hex
        if proof == "model":
            changes["model_id"] = str(uuid4())
        observed = observer_event(
            row, api_format="openai_responses", response_code=200,
            responses_event="response.failed", responses_status="failed",
            responses_error="rate_limit_exceeded", responses_total=400, **changes,
        )
        first, second = (observed, apim) if observer_first else (apim, observed)
        assert processor.process(first)
        with pytest.raises(ValueError, match="stream admission"):
            processor.process(second)
        assert repository.claim_budget_settlement(usage_id=row["usage_id"]) is None
        with repository._connection() as connection:
            count = connection.execute(
                "SELECT count(*) AS n FROM budget_execution_attempt WHERE usage_id = %s",
                (row["usage_id"],),
            ).fetchone()["n"]
            assert count == (int(proof == "partial") if observer_first else 2)
        if observer_first and proof == "partial":
            admitted = receipts[0].identity.admitted_at
            dispatch = LedgerDispatch(
                owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
                state="dispatching", counting_basis={"responses_stream": True},
                expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
            )
            with pytest.raises(ValueError, match="stream admission"):
                repository.register_budget_dispatch(dispatch)


def test_incomplete_historical_dispatch_cannot_settle_or_release_a_sibling(
    pricing_postgres: tuple[str, Event],
) -> None:
    with _ingestion_case(pricing_postgres[0], "tokens") as (repo, row, receipts):
        admitted = receipts[0].identity.admitted_at
        repo.register_budget_dispatch(LedgerDispatch(
            owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
            state="dispatching", counting_basis={"responses_stream": True},
            expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
        ))
        assert UsageProcessor(repo, CoefficientResolver({}), execution_enabled=True).process(
            observer_event(row, api_format="openai_responses", response_code=200,
                           responses_event="response.failed", responses_status="failed",
                           responses_error="rate_limit_exceeded")
        )
        assert repo.stream_completion_context(receipts[0]) is not None
        with repo._connection() as connection:
            connection.execute(
                "UPDATE budget_execution_attempt SET usage_id = NULL "
                "WHERE usage_id = %s AND scope_type = 'application'", (row["usage_id"],),
            )
        assert repo.stream_completion_context(receipts[0]) is None


@pytest.mark.parametrize("minutes", [-90, 21])
def test_apim_placeholder_cannot_mask_wrong_observer_time(
    pricing_postgres: tuple[str, Event], minutes: int,
) -> None:
    with _ingestion_case(pricing_postgres[0], "tokens") as (repository, row, receipts):
        admitted = receipts[0].identity.admitted_at
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        placeholder = observer_event(row, api_format="openai_responses", response_code=200)
        assert processor.process({**placeholder, "usage_event_source": "apim"})
        changes: dict[str, Any] = {
            "api_format": "openai_responses", "response_code": 200,
            "timestamp": (admitted + timedelta(minutes=minutes)).isoformat(),
        }
        for fields in (
            {}, {"responses_event": "response.failed", "responses_status": "failed",
                 "responses_error": "rate_limit_exceeded"}, {"responses_total": 400},
            {"responses_input": 300, "responses_output": 100, "responses_cache_read": 0,
             "responses_cache_write": 0},
        ):
            changes.update(fields)
            raw = observer_event(row, **changes)
            with pytest.raises(ValueError, match="stream start"):
                processor.process(raw)
        assert raw["usage_complete"]
        client = BudgetCompletionClient("https://unit.table.core.windows.net", "Unit", lambda: "")
        with patch.object(client, "_read") as read, pytest.raises(ValueError, match="stream start"):
            client.complete_event(raw)
        read.assert_not_called()
        with repository._connection() as connection:
            stored = connection.execute(
                "SELECT u.provider_outcome, u.verified_stream_total, a.attribution_source "
                "FROM token_usage u JOIN token_usage_gateway_attribution a ON u.id = a.usage_id "
                "WHERE u.id = %s", (row["usage_id"],),
            ).fetchone()
            assert stored == {"provider_outcome": "unknown", "verified_stream_total": None,
                              "attribution_source": "eventhub"}


def test_known_terminal_total_blocks_release_before_dispatch_recovery(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(observer_event(
        row, api_format="openai_responses", response_code=200,
        responses_event="response.failed", responses_status="failed",
        responses_error="rate_limit_exceeded", responses_total=400,
    ))
    for receipt in receipts:
        with pytest.raises(LedgerProtocolConflict, match="Authoritative settlement"):
            repository.approve_budget_resolution(BudgetReservationResolutionWrite(
                id=uuid4(), receipt=receipt, reason="provider_result_unavailable",
                evidence_sha256="a" * 64, accepts_late_usage=True,
            ), "unit-owner")
    assert repository.claim_budget_settlement(usage_id=row["usage_id"]) is None


def test_stream_total_only_recovery_binds_exact_scope_and_physical_row(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    raw = observer_event(
        row, api_format="openai_responses", response_code=200, responses_event="response.completed",
        responses_status="completed", responses_total=400,
    )
    assert raw["verified_stream_total"] == 400 and not raw["usage_complete"]
    assert UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True).process(raw)
    service = LedgerSyncService(repository, Mock())
    for receipt in receipts:
        scope = receipt.identity.scope
        created = receipt.identity.admitted_at
        correlation = receipt.identity.correlation_id
        month = created.strftime("%Y-%m")
        key = partition_key if scope.scope_type == "person" else application_partition_key
        partition = key(scope.scope_id, month)
        exact_row = reservation_row_key(created, correlation)
        binding = StreamReservationBinding(
            gateway_profile_id=GATEWAY_ID, service_id=row["apim_service_id"],
            api_id="unit", native_gateway_id="managed", usage_id=row["usage_id"],
            correlation_id=correlation, started_at=created, partition_key=partition,
            row_key=exact_row,
        )
        second_time = created + timedelta(seconds=1)
        other_row = reservation_row_key(second_time, correlation)
        other_target = uuid4()
        other_binding = binding.model_copy(update={
            "gateway_profile_id": other_target, "row_key": other_row,
            "usage_id": canonical_usage_id_v2(
                other_target, binding.service_id, "managed", correlation,
            ),
        })
        physical = [
            LedgerReservation(
                other_row, correlation, 1200, second_time, stream_binding=other_binding,
            ),
            LedgerReservation(exact_row, correlation, 1200, created, stream_binding=binding),
        ]
        repository.register_budget_reservations([
            BudgetReservationAdmission(
                scope_type=scope.scope_type, scope_id=scope.scope_id,
                correlation_id=proof.admission_key(stamp),
                created_at=stamp, reserved_tokens=1200, stream_binding=proof,
            )
            for proof, stamp in ((binding, created), (other_binding, second_time))
        ])
        now = created + timedelta(hours=1)
        assert service._recover_verified_stream_reservations(
            scope.scope_type, scope.scope_id, scope.period_start, physical, now,
        ) == 1
        assert service._recover_verified_stream_reservations(
            scope.scope_type, scope.scope_id, scope.period_start, physical[::-1], now,
        ) == 0
        next_month = (scope.period_start + timedelta(days=32)).replace(day=1)
        assert repository.verified_stream_reservation_projection(
            scope.scope_type, scope.scope_id, scope.period_start, next_month, partition,
        ) == (400, {exact_row})


def test_same_caller_does_not_bind_another_streams_measurements_or_router_cost(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, _receipts = ingestion_case
    memory = InMemoryRepository()
    target = repository.get_apim_target(GATEWAY_ID)
    deployment_id = gateway_deployment_id_for(GATEWAY_ID, "managed")
    deployment = repository.get_gateway_deployment(deployment_id)
    assert target is not None and deployment is not None
    memory.apim_targets[GATEWAY_ID] = target
    memory.gateway_deployments[deployment_id] = deployment
    failed = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.failed", responses_status="failed",
        responses_error="rate_limit_exceeded",
    )
    other = uuid4().hex
    completed = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        correlation_id=other,
        usage_id=canonical_usage_id_v2(GATEWAY_ID, row["apim_service_id"], "managed", other),
        responses_event="response.completed", responses_status="completed",
        responses_input=12, responses_output=5, responses_total=17, responses_cache_read=0,
    )
    for store in (repository, memory):
        processor = UsageProcessor(store, CoefficientResolver({}))
        assert processor.process(completed) and processor.process(failed)
    memory.save_model_router_invocation(
        failed["id"], uuid4(), "Unit router", 1, UUID(row["model_id"]), "Unit",
        [{"request_id": row["request_id"], "usage_id": failed["id"], "total_tokens": 17,
          "estimated_cost": 0.5, "model_id": row["model_id"], "outcome": "succeeded"}],
    )
    moment = UsageEvent.model_validate(failed).ts
    filters = UsageFilters(user_id=row["user_id"])
    for store in (repository, memory):
        counts = store.usage_request_counts(moment, moment + timedelta(seconds=1), filters)
        assert tuple(counts[key] for key in (
            "total_requests", "failed_requests", "success_requests",
        )) == (2, 1, 1)
        detail = store.get_usage_request(failed["id"])
        assert detail is not None
        assert detail["provider_outcome"] == "failed"
        assert detail["usage_available"] is False and detail["cost_available"] is False
        other_detail = store.get_usage_request(completed["id"])
        assert other_detail is not None and other_detail["total_tokens"] == 17
    for order in (memory.usage_records, list(reversed(memory.usage_records))):
        memory.usage_records = order
        detail = memory.get_usage_request(failed["id"])
        assert detail is not None
        attempt, = detail["router_attempts"]
        assert attempt["outcome"] == "failed"
        assert attempt["total_tokens"] is None and attempt["estimated_cost"] is None


def test_bound_chat_and_unbound_legacy_router_remain_distinct(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, _receipts = ingestion_case
    router_id, owner_id = uuid4(), uuid4()
    with repository._connection() as connection:
        connection.execute("INSERT INTO app_user (id, email) VALUES (%s, %s)",
                           (owner_id, row["user_id"]))
        connection.execute(
            """INSERT INTO model_router (id, owner_id, name, draft_config, created_by, updated_by)
               VALUES (%s, %s, 'Bound Chat', '{}', 'unit', 'unit')""",
            (router_id, owner_id),
        )
    projector = RouterTableProjector("https://unit.table.core.windows.net", "Ledger")
    memory = InMemoryRepository()
    target = repository.get_apim_target(GATEWAY_ID)
    deployment_id = gateway_deployment_id_for(GATEWAY_ID, "managed")
    deployment = repository.get_gateway_deployment(deployment_id)
    assert target is not None and deployment is not None
    memory.apim_targets[GATEWAY_ID] = target
    memory.gateway_deployments[deployment_id] = deployment
    caller, usage_id, model_id = row["request_id"], row["usage_id"], row["model_id"]
    correlation = uuid4().hex
    other_id = canonical_usage_id_v2(GATEWAY_ID, row["apim_service_id"], "managed", correlation)
    chat = schema_two_event(
        id=usage_id, usage_id=usage_id, request_id=caller, correlation_id=row["correlation_id"],
        ts=row["timestamp"], user_id=row["user_id"], model_id=model_id, status_code=200,
    )
    other = {**chat, "id": other_id, "usage_id": other_id, "correlation_id": correlation}
    decision = {
        "request_id": caller, "router_id": str(router_id), "router_name": "Bound Chat",
        "router_version": 1, "selected_model_id": model_id, "selected_model_name": "Unit",
        "native_usage_recorded": True,
    }
    attempt = {
        "sequence": 1, "request_id": caller, "model_id": model_id, "outcome": "succeeded",
    }
    legacy_attempt = {**attempt, "status_code": 500, "outcome": "failed"}
    bound = {
        **decision, "parent_usage_id": usage_id, "gateway_profile_id": str(GATEWAY_ID),
        "apim_service_id": row["apim_service_id"], "native_gateway_id": "managed",
        "correlation_id": row["correlation_id"], "final_attempt_sequence": 2,
        "attempts": [
            {**attempt, "request_id": other_id, "attempt_role": "routing_decision"},
            {**attempt, "sequence": 2, "usage_id": usage_id},
        ],
    }
    metadata = SimpleNamespace(id="unit", name="Unit")
    for store in (repository, memory):
        processor = UsageProcessor(store, CoefficientResolver({}))
        assert processor.process(chat) and processor.process(other)
        normal = processor.normalize(chat)
        assert normal is not None
        # A persisted legacy sidecar may use a caller ID that looks exactly like a canonical ID.
        store.save_model_router_invocation(
            other_id, router_id, "Legacy", 1, UUID(model_id), "Unit",
            [{**legacy_attempt, "attempt_number": 1, "request_id": other_id}],
        )
        store.save_model_router_invocation(
            usage_id, router_id, "Legacy", 1, UUID(model_id), "Unit",
            [{**legacy_attempt, "attempt_number": 1, "request_id": usage_id, "status_code": 429}],
        )
        for key, document in (
            (usage_id, bound),
            (caller, {**decision, "router_name": "Legacy", "attempts": [legacy_attempt]}),
            (usage_id, {**decision, "request_id": usage_id, "router_name": "Legacy",
                        "attempts": [{**legacy_attempt, "request_id": usage_id}]}),
        ):
            assert projector._sync_entity_doc(
                key, json.dumps(document), store, default_org=metadata, default_dept=metadata,
                default_proj=metadata, default_agent=metadata, default_provider="Unit",
                default_runtime="Unit",
            )
        start, end = normal.ts, datetime.now(UTC) + timedelta(seconds=1)
        rows, counts = store.usage_request_page(
            start, end, UsageFilters(model_id=model_id), 10, None,
        )
        observations = [item for item in rows if item["unbound_router_observation"]]
        assert {item["trace_id"] for item in rows if not item["unbound_router_observation"]} == {
            usage_id, other_id,
        }
        assert {item["request_id"] for item in observations} == {caller, other_id, usage_id}
        assert sorted(item["status_code"] for item in observations) == [429, 500, 500, 500]
        assert tuple(counts[key] for key in (
            "total_requests", "success_requests", "failed_requests",
        )) == (2, 2, 0)
        for selector in (usage_id, normal.correlation_id):
            detail = store.get_usage_request(selector)
            assert detail is not None and detail["router_name"] == "Bound Chat"
            routing, candidate = detail["router_attempts"]
            assert routing.get("total_tokens") is None
            assert candidate["usage_id"] == usage_id
            assert detail["total_tokens"] == normal.observed_total_tokens
        independent = store.get_usage_request(other_id)
        assert independent is not None and independent["router_attempts"] == []
        shared = store.get_usage_request(caller)
        assert shared is not None and shared["trace_id"] in {usage_id, other_id}
        for item in observations:
            observation = store.get_usage_request(item["trace_id"])
            assert observation is not None and observation["unbound_router_observation"]
            assert observation["correlation_id"] is None and observation["router_attempts"] == []
        historical = store.get_usage_request(ROUTER_OBSERVATION_PREFIX + usage_id)
        assert historical is not None and historical["status_code"] == 429


def test_table_only_stream_completion_projects_a_verified_switch_balance(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    first = receipts[0]
    admitted = first.identity.admitted_at
    repository.register_budget_dispatch(LedgerDispatch(
        owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
        state="dispatching", counting_basis={"responses_stream": True},
        expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
    ))
    scope = first.identity.scope
    state, attempt = reserve_ledger(
        summary(limit=10000, scope=scope, epoch=first.epoch, budget_mode=first.budget_mode,
                usd_limit=Decimal("1") if first.budget_mode == "usd" else None),
        first.identity, first.reserved_tokens, datetime.now(UTC),
        reserved_usd=first.reserved_usd, price_snapshot=first.price_snapshot,
    )
    evidence = {
        "source": "observer", "observed_at": datetime.now(UTC).isoformat(),
        "input_tokens": 100, "cached_tokens": 0, "cache_write_tokens": 0,
        "output_tokens": 0, "total_tokens": 100,
    }
    state, attempt = complete_ledger(
        state, attempt, first, evidence, datetime.now(UTC), stream_phase="prepare",
    )
    _state, applied = complete_ledger(
        state, attempt, first, evidence, datetime.now(UTC), stream_phase="apply",
    )
    repository.record_stream_completion(first, applied)
    repository.record_stream_completion(first, applied)
    with repository._connection() as connection:
        connection.execute("""UPDATE budget_execution_scope
            SET budget_mode = 'tokens', desired_usd_limit = NULL, policy_revision = 9
            WHERE scope_type = %s AND scope_id = %s AND period_start = %s""",
            (scope.scope_type, scope.scope_id, scope.period_start),
        )
    update = LedgerPolicyUpdate(
        scope=scope, epoch=first.epoch, revision=9, token_limit=10000, enforce=True, enabled=True,
    )
    expected = {
        "tokens": 100, "usd": Decimal("0.001") if first.budget_mode == "usd" else None,
    }
    assert repository.budget_switch_usage(update) == expected
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(observer_event(
        row, api_format="openai_responses", response_code=200,
        responses_event="response.completed", responses_status="completed",
    ))
    assert repository.budget_switch_usage(update) == expected
    assert processor.process(observer_event(
        row, api_format="openai_responses", response_code=200,
        responses_event="response.completed", responses_status="completed",
        responses_input=100, responses_output=0, responses_total=100,
        responses_cache_read=0, responses_cache_write=0,
    ))
    assert repository.budget_switch_usage(update) == expected


@pytest.mark.parametrize("placeholder_first", [False, True])
def test_stream_requested_but_json_settled_allows_unit_switch(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    placeholder_first: bool,
) -> None:
    repository, row, receipts = ingestion_case
    admitted = receipts[0].identity.admitted_at
    repository.register_budget_dispatch(LedgerDispatch(
        owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
        state="dispatching", counting_basis={"responses_stream": True},
        expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
    ))
    raw = observer_event(
        row, api_format="openai_responses", response_code=200,
        response_content_type="application/json", response_status="completed",
        prompt_tokens=70, output_tokens=30, total_tokens=100,
        cache_read_tokens=0, cache_write_tokens=0,
    )
    assert raw.get("provider_outcome") is None and raw["usage_complete"]
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    if placeholder_first:
        placeholder = observer_event(row, api_format="openai_responses", response_code=200)
        assert processor.process({**placeholder, "usage_event_source": "apim"})
    assert processor.process(raw)
    for _ in receipts:
        task = repository.claim_budget_settlement(usage_id=row["usage_id"])
        assert task is not None
        assert repository.complete_budget_settlement(task)
    for receipt in receipts:
        scope = receipt.identity.scope
        with repository._connection() as connection:
            connection.execute("""UPDATE budget_execution_scope
                SET budget_mode = 'tokens', desired_usd_limit = NULL, policy_revision = 9
                WHERE scope_type = %s AND scope_id = %s AND period_start = %s""",
                (scope.scope_type, scope.scope_id, scope.period_start),
            )
        update = LedgerPolicyUpdate(
            scope=scope, epoch=receipt.epoch, revision=9,
            token_limit=10000, enforce=True, enabled=True,
        )
        assert repository.budget_switch_usage(update) is not None


def test_zero_cost_pg_candidate_cannot_enter_opening_before_table_applies(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    first = receipts[0]
    admitted = first.identity.admitted_at
    model_id = UUID(first.identity.model_id)
    price = BudgetPriceProjection.create(model_id, ModelPrice(
        input_price_per_million=0, cached_price_per_million=0,
        cache_write_price_per_million=0, output_price_per_million=0,
    ), admitted)
    first = first.model_copy(update={
        "budget_mode": "usd", "reserved_usd": Decimal(0), "price_snapshot": price,
    })
    second = receipts[1]
    if second.budget_mode == "usd":
        second = second.model_copy(update={"price_snapshot": price})
    receipts = [first, second]
    repository.register_budget_dispatch(LedgerDispatch(
        owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
        state="dispatching", counting_basis={"responses_stream": True},
        expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
    ))
    scope = first.identity.scope
    repository.approve_budget_resolution(BudgetReservationResolutionWrite(
        id=uuid4(), receipt=first, reason="provider_result_unavailable", evidence_sha256="a" * 64,
        accepts_late_usage=True,
    ), "unit-owner")
    with repository._connection() as connection:
        connection.execute("""UPDATE budget_settlement_task
            SET applied_revision = revision, applied_at = now()
            WHERE scope_type = %s AND scope_id = %s AND period_start = %s""",
            (scope.scope_type, scope.scope_id, scope.period_start),
        )
        connection.execute("""UPDATE budget_execution_scope
            SET budget_mode = 'tokens', desired_usd_limit = NULL, policy_revision = 9
            WHERE scope_type = %s AND scope_id = %s AND period_start = %s""",
            (scope.scope_type, scope.scope_id, scope.period_start),
        )
    update = LedgerPolicyUpdate(
        scope=scope, epoch=first.epoch, revision=9, token_limit=10000, enforce=True, enabled=True,
    )
    assert repository.budget_switch_usage(update) == {"tokens": 0, "usd": Decimal(0)}
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    assert processor.process(observer_event(
        row, budget_execution=encoded_receipts(receipts), api_format="openai_responses",
        response_code=200, responses_event="response.completed", responses_status="completed",
        responses_input=100, responses_output=0, responses_total=100,
        responses_cache_read=0, responses_cache_write=0,
    ))
    with repository._connection() as connection:
        stored = connection.execute(
            "SELECT usd_cost, estimated FROM token_usage WHERE id = %s", (row["usage_id"],),
        ).fetchone()
        assert stored == {"usd_cost": Decimal(0), "estimated": False}
    assert repository.budget_switch_usage(update) is None


def test_registered_stream_evidence_survives_missing_usage_and_releases_only_its_row(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    created = receipts[0].identity.admitted_at
    correlation = row["correlation_id"]
    raw = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.completed", responses_status="completed", responses_total=400,
    )
    store = Mock()
    rows: dict[str, list[LedgerReservation]] = {}
    admissions = []
    for receipt in receipts:
        scope = receipt.identity.scope
        key = partition_key if scope.scope_type == "person" else application_partition_key
        partition = key(scope.scope_id, created.strftime("%Y-%m"))
        rows[partition] = []
        for offset, target in enumerate((uuid4(), GATEWAY_ID)):
            stamp = created + timedelta(seconds=offset)
            binding = StreamReservationBinding(
                gateway_profile_id=target, service_id=row["apim_service_id"], api_id="unit",
                usage_id=canonical_usage_id_v2(
                    target, row["apim_service_id"], "managed", correlation,
                ),
                native_gateway_id="managed", correlation_id=correlation, started_at=created,
                partition_key=partition, row_key=reservation_row_key(stamp, correlation),
            )
            rows[partition].append(LedgerReservation(
                binding.row_key, correlation, 1200, stamp, stream_binding=binding,
            ))
            admissions.append(BudgetReservationAdmission(
                scope_type=scope.scope_type, scope_id=scope.scope_id,
                correlation_id=binding.admission_key(stamp),
                created_at=stamp, reserved_tokens=1200, stream_binding=binding,
            ))
    repository.register_budget_reservations(admissions)
    processor = UsageProcessor(repository, CoefficientResolver({}))
    with (
        patch.object(repository, "write_token_usage", side_effect=RuntimeError("test row failure")),
        pytest.raises(RuntimeError, match="test row failure"),
    ):
        processor.process(raw)
    assert repository.get_usage_request(row["usage_id"]) is None
    store.list_pending_partitions.return_value = list(rows)
    store.list_reservations.side_effect = rows.__getitem__
    store.delete_reservations.side_effect = lambda _partition, keys: len(keys)
    moment = created + timedelta(hours=1)
    service = LedgerSyncService(repository, store)
    store.upsert.side_effect = RuntimeError("test C projection failure")
    with pytest.raises(RuntimeError, match="test C projection failure"):
        service._project_budgets(moment)
    store.delete_reservations.assert_not_called()
    store.upsert.side_effect = None
    service._project_budgets(moment)
    for partition, physical in rows.items():
        store.upsert.assert_any_call(partition, "C", {"ConfirmedUsed": 400})
        store.delete_reservations.assert_any_call(partition, [physical[1].row_key])
    app = UUID(receipts[1].identity.scope.scope_id)
    month = created.date().replace(day=1)
    end = (month + timedelta(days=32)).replace(day=1)
    usage = repository.gateway_application_usage(month, end, [app])[0]
    assert (usage["input_tokens"], usage["total_tokens"], usage["usd_cost"]) == (0, 400, None)
    assert usage["unpriced_usage_count"] == 1
    full = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.completed", responses_status="completed",
        responses_input=350, responses_output=50, responses_total=400,
        responses_cache_read=0, responses_cache_write=0,
    )
    assert processor.process(full) and processor.process(full)
    for receipt in receipts:
        scope = receipt.identity.scope
        assert repository.budget_scope_confirmed_tokens(
            scope.scope_type, scope.scope_id, month, end,
        ) == 400


def test_application_snapshot_does_not_override_unmatched_stream_reservation(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, receipts = ingestion_case
    raw = observer_event(
        row, budget_execution=None, api_format="openai_responses", response_code=200,
        responses_event="response.completed", responses_status="completed", responses_total=400,
    )
    assert UsageProcessor(repository, CoefficientResolver({})).process(raw)
    scope = receipts[1].identity.scope
    created = receipts[1].identity.admitted_at
    partition = application_partition_key(scope.scope_id, created.strftime("%Y-%m"))
    other_target = uuid4()
    binding = StreamReservationBinding(
        gateway_profile_id=other_target, service_id=row["apim_service_id"], api_id="unit",
        native_gateway_id="managed",
        usage_id=canonical_usage_id_v2(other_target, row["apim_service_id"], "managed",
                                       row["correlation_id"]),
        correlation_id=row["correlation_id"], started_at=created, partition_key=partition,
        row_key=reservation_row_key(created, row["correlation_id"]),
    )
    physical = LedgerReservation(
        binding.row_key, row["correlation_id"], 500, created, stream_binding=binding,
    )
    store = Mock()
    store.list_pending_partitions.return_value = [partition]
    store.list_reservations.return_value = [physical]
    store.delete_reservations.side_effect = lambda _partition, keys: len(keys)
    LedgerSyncService(repository, store)._project_budgets(created + timedelta(minutes=10))
    writes = [
        call.args[2]["ConfirmedUsed"] for call in store.upsert.call_args_list
        if call.args[:2] == (partition, "C")
    ]
    assert writes and writes == [0] * len(writes)
    store.delete_reservations.assert_any_call(partition, [])


@pytest.mark.parametrize("changes", [
    {"response_code": 400}, {"response_code": 429}, {"response_code": 500},
    {"response_code": 504, "response_flags": "UT"},
    {"output_tokens": None}, {"response_flags": "UC"},
    {"api_format": "openai_responses", "response_status": "incomplete"},
    {"api_format": "anthropic_messages", "last_event_type": "message_stop",
     "cache_write_tokens": None},
])
def test_postgres_unknown_http_stream_and_cache_usage_never_queues_a_refund(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    changes: dict[str, Any],
) -> None:
    repository, row, _receipts = ingestion_case
    raw = observer_event(row, **changes)
    assert not raw["usage_complete"]
    assert UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True).process(raw)
    with repository._connection() as connection:
        stored = connection.execute("SELECT * FROM token_usage WHERE id = %s",
                                    (row["usage_id"],)).fetchone()
        assert stored["estimated"] and stored["usd_cost"] is None
        assert stored["status_code"] == changes.get("response_code", 200)
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_settlement_task task "
            "JOIN budget_execution_attempt attempt "
            "USING(scope_type,scope_id,period_start,attempt_key) "
            "WHERE attempt.usage_id = %s", (row["usage_id"],),
        ).fetchone()["total"] == 0


@pytest.mark.parametrize("bad_first", [False, True])
def test_postgres_batch_rolls_back_retains_then_continues_and_retries(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    bad_first: bool,
) -> None:
    repository, row, receipts = ingestion_case
    bad = observer_event(row)
    bad_body = json.dumps(bad).encode()
    next_correlation = uuid4().hex
    next_receipts = [receipt.model_copy(update={"identity": receipt.identity.model_copy(update={
        "correlation_id": next_correlation,
    })}) for receipt in receipts]
    good = observer_event(row, correlation_id=next_correlation, request_id=uuid4().hex,
                          usage_id=canonical_usage_id_v2(
                              GATEWAY_ID, row["apim_service_id"], "managed", next_correlation,
                          ), budget_execution=encoded_receipts(next_receipts))
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    original_write = repository._write_execution_receipts
    original_process = processor.process
    failed_writes: list[str] = []

    def fail_after_writes(*args: Any, **kwargs: Any) -> None:
        original_write(*args, **kwargs)
        if args[1].id == bad["id"]:
            failed_writes.append(bad["id"])
            args[0].execute("SELECT 1 / 0")

    def assert_failed_event_rolled_back() -> None:
        with repository._connection() as connection:
            for table, field in (("token_usage", "id"), ("apim_usage_identity", "usage_id"),
                                 ("token_usage_gateway_attribution", "usage_id"),
                                 ("token_usage_application_attribution", "usage_id"),
                                 ("budget_execution_attempt", "usage_id")):
                assert connection.execute(
                    f"SELECT count(*) AS total FROM {table} WHERE {field} = %s", (bad["id"],),
                ).fetchone()["total"] == 0
            assert connection.execute(
                "SELECT count(*) AS total FROM budget_settlement_task WHERE attempt_key = ANY(%s)",
                ([receipt.identity.attempt_key for receipt in receipts],),
            ).fetchone()["total"] == 0

    def process_after_prior_failure(payload: dict[str, Any]) -> bool:
        if failed_writes:
            assert_failed_event_rolled_back()
            with repository._connection() as connection:
                retained = connection.execute(
                    "SELECT body, error_type, reason FROM usage_ingestion_failure "
                    "WHERE body = %s", (bad_body,),
                ).fetchall()
                assert len(retained) == 1 and retained[0]["body"] == bad_body
                assert retained[0]["error_type"] == "DivisionByZero"
                assert "division by zero" in retained[0]["reason"]
        return original_process(payload)

    batch = [bad, good] if bad_first else [good, bad]
    processing_error: psycopg.Error | None = None
    with (patch("functions.telemetry.function_app._processor", return_value=processor),
          patch.object(processor, "close"),
          patch.object(processor, "process", side_effect=process_after_prior_failure) as process,
          patch.object(repository, "_write_execution_receipts", side_effect=fail_after_writes),
          ):
        try:
            process_usage_events.build().get_user_function()([
                func.EventHubEvent(body=json.dumps(event).encode()) for event in batch
            ])
        except psycopg.Error as error:
            processing_error = error
    assert failed_writes == [bad["id"]]
    assert_failed_event_rolled_back()
    assert processing_error is None, "A retained single-event failure must not abort the batch"
    assert process.call_count == 2
    with repository._connection() as connection:
        retained = connection.execute(
            "SELECT * FROM usage_ingestion_failure WHERE body = %s", (bad_body,),
        ).fetchall()
        assert len(retained) == 1 and retained[0]["body"] == bad_body
        assert retained[0]["error_type"] == "DivisionByZero"
        assert "division by zero" in retained[0]["reason"]
        assert connection.execute("SELECT id FROM token_usage WHERE id = %s",
                                  (good["id"],)).fetchone()["id"] == good["id"]
    assert processor.process(json.loads(retained[0]["body"]))
    assert processor.process(json.loads(retained[0]["body"]))
    with repository._connection() as connection:
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_execution_attempt WHERE usage_id = %s",
            (bad["id"],),
        ).fetchone()["total"] == 2
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_settlement_task WHERE attempt_key = ANY(%s)",
            ([receipt.identity.attempt_key for receipt in receipts],),
        ).fetchone()["total"] == 2


@pytest.mark.parametrize("bad_first", [False, True])
def test_checkpoint_cannot_skip_a_failure_when_durable_retention_fails(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    bad_first: bool,
) -> None:
    repository, row, receipts = ingestion_case
    bad = observer_event(row)
    bad_body = json.dumps(bad).encode()
    correlation = uuid4().hex
    later_receipts = [receipt.model_copy(update={"identity": receipt.identity.model_copy(update={
        "correlation_id": correlation,
    })}) for receipt in receipts]
    good = observer_event(row, correlation_id=correlation, request_id=uuid4().hex,
                          usage_id=canonical_usage_id_v2(
                              GATEWAY_ID, row["apim_service_id"], "managed", correlation,
                          ), budget_execution=encoded_receipts(later_receipts))
    processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
    original_write = repository._write_execution_receipts
    original_execute = psycopg.Connection.execute
    failed_writes: list[str] = []
    retention_attempts: list[str] = []

    def fail_after_writes(*args: Any, **kwargs: Any) -> None:
        original_write(*args, **kwargs)
        if args[1].id == bad["id"]:
            failed_writes.append(bad["id"])
            args[0].execute("SELECT 1 / 0")

    def fail_durable_retention(
        connection: Any, query: Any, *args: Any, **kwargs: Any,
    ) -> Any:
        if isinstance(query, str) and "INSERT INTO usage_ingestion_failure" in query:
            retention_attempts.append(bad["id"])
            return original_execute(connection, "SELECT 'durable retention unavailable'::BIGINT")
        return original_execute(connection, query, *args, **kwargs)

    batch = [bad, good] if bad_first else [good, bad]
    processing_error: psycopg.Error | None = None
    with (patch("functions.telemetry.function_app._processor", return_value=processor),
          patch.object(processor, "close"),
          patch.object(processor, "process", wraps=processor.process) as process,
          patch.object(repository, "_write_execution_receipts", side_effect=fail_after_writes),
          patch.object(psycopg.Connection, "execute", new=fail_durable_retention)):
        try:
            process_usage_events.build().get_user_function()([
                func.EventHubEvent(body=json.dumps(event).encode()) for event in batch
            ])
        except psycopg.Error as error:
            processing_error = error
    assert failed_writes == [bad["id"]]
    assert processing_error is not None
    assert process.call_count == (1 if bad_first else 2)
    with repository._connection() as connection:
        for table, field in (("token_usage", "id"), ("apim_usage_identity", "usage_id"),
                             ("token_usage_gateway_attribution", "usage_id"),
                             ("token_usage_application_attribution", "usage_id"),
                             ("budget_execution_attempt", "usage_id")):
            assert connection.execute(
                f"SELECT count(*) AS total FROM {table} WHERE {field} = %s", (bad["id"],),
            ).fetchone()["total"] == 0
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_settlement_task WHERE attempt_key = ANY(%s)",
            ([receipt.identity.attempt_key for receipt in receipts],),
        ).fetchone()["total"] == 0
        assert bool(connection.execute("SELECT id FROM token_usage WHERE id = %s",
                                       (good["id"],)).fetchone()) is not bad_first
    retry = process_usage_events.build().get_settings_dict("retry_policy")
    assert retry is not None
    assert retry["strategy"] == "fixed_delay"
    assert int(retry["max_retry_count"]) == -1
    assert retry["delay_interval"] == "00:00:05"
    assert isinstance(processing_error, psycopg.errors.InvalidTextRepresentation)
    assert "durable retention unavailable" in str(processing_error)
    assert retention_attempts == [bad["id"]]
    with repository._connection() as connection:
        assert connection.execute(
            "SELECT id FROM usage_ingestion_failure WHERE body = %s", (bad_body,),
        ).fetchone() is None
    with (patch("functions.telemetry.function_app._processor", return_value=processor),
          patch.object(processor, "close")):
        process_usage_events.build().get_user_function()([
            func.EventHubEvent(body=json.dumps(event).encode()) for event in batch
        ])
    with repository._connection() as connection:
        assert connection.execute(
            "SELECT count(*) AS total FROM token_usage WHERE id = ANY(%s)",
            ([bad["id"], good["id"]],),
        ).fetchone()["total"] == 2


@pytest.mark.parametrize("changes", [
    {"usage_event_source": "backfill"}, {"ingest_source": "copilot_cli"},
    {"user_id": "untrusted@example.test"},
])
def test_postgres_rejects_untrusted_receipt_attribution_without_partial_writes(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
    changes: dict[str, Any],
) -> None:
    repository, row, _receipts = ingestion_case
    raw = {**observer_event(row), **changes}
    with pytest.raises(ValueError, match="trusted"):
        UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True).process(raw)
    with repository._connection() as connection:
        assert connection.execute("SELECT id FROM token_usage WHERE id = %s",
                                  (row["usage_id"],)).fetchone() is None


def test_missing_receipt_transport_usage_does_not_invent_an_admission_or_actual_cost(
    ingestion_case: tuple[PostgreSqlOpsDbProxy, dict[str, Any], list[LedgerAdmissionReceipt]],
) -> None:
    repository, row, _receipts = ingestion_case
    raw = observer_event(row, budget_execution="", response_code=0, response_flags="DC")
    assert UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True).process(raw)
    with repository._connection() as connection:
        stored = connection.execute(
            "SELECT estimated, status_code, usd_cost FROM token_usage WHERE correlation_id = %s",
            (row["correlation_id"],),
        ).fetchone()
        assert stored == {"estimated": True, "status_code": 0, "usd_cost": None}
        assert connection.execute(
            "SELECT count(*) AS total FROM budget_execution_attempt WHERE correlation_id = %s",
            (row["correlation_id"],),
        ).fetchone()["total"] == 0
