from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest

from tests.backend.persistence.test_price_sync_concurrency import pricing_postgres_cluster
from tests.backend.telemetry.test_atomic_ledger import summary
from tests.backend.telemetry.test_failed_usage_ingestion import (
    _ingestion_case,
    encoded_receipts,
    observer_event,
)
from turnstile_core.domain.ledger import (
    LedgerDispatch,
    LedgerPolicyUpdate,
    complete_ledger,
    reserve_ledger,
    settle_ledger,
)
from turnstile_core.domain.models import ModelPrice
from turnstile_core.ingestion.processor import CoefficientResolver, UsageProcessor


@pytest.mark.parametrize("strict", [False, True])
def test_cross_month_stream_budget_follows_admission_until_and_after_pricing(strict: bool) -> None:
    with (
        pricing_postgres_cluster() as (info, _),
        _ingestion_case(info, "tokens", age_hours=0) as case,
    ):
        repo, row, receipts = case
        month = receipts[0].identity.scope.period_start
        next_month = (month + timedelta(days=32)).replace(day=1)
        end = (next_month + timedelta(days=32)).replace(day=1)
        midnight = datetime.combine(next_month, time.min, tzinfo=UTC)
        admitted = midnight - timedelta(seconds=2)
        observed = midnight + timedelta(seconds=1)
        if strict:
            with psycopg.connect(info, autocommit=True) as connection:
                connection.execute(
                    "UPDATE budget_evidence_policy SET effective_at = clock_timestamp() "
                    "+ interval '5 milliseconds' WHERE version = 2"
                )
                connection.execute("SELECT pg_sleep(0.01)")
        receipts = [r.model_copy(update={
            "identity": r.identity.model_copy(update={"admitted_at": admitted}),
        }) for r in receipts]
        repo.register_budget_dispatch(LedgerDispatch(
            owner=uuid4(), receipts=receipts, caller_request_id=row["request_id"],
            state="dispatching", counting_basis={"responses_stream": True},
            expires_at=admitted + timedelta(seconds=45), updated_at=admitted,
        ))
        app = UUID(receipts[1].identity.scope.scope_id)
        person = receipts[0].identity.scope.scope_id
        processor = UsageProcessor(repo, CoefficientResolver({}), execution_enabled=True)
        event = observer_event(
            row, timestamp=observed.isoformat(), budget_execution=encoded_receipts(receipts),
            organization_id="unit-org", department_id="unit-dept", api_format="openai_responses",
            response_code=200, responses_event="response.completed", responses_status="completed",
            responses_total=400,
        )
        assert processor.process({**event, "provider_outcome": "unknown",
                                  "verified_stream_total": None})
        unpriced, = repo.gateway_application_usage(month, next_month, [app])
        assert unpriced["unpriced_usage_count"] == 1 and unpriced["total_tokens"] == 0
        assert processor.process(event)
        states = {}
        for r in receipts:
            assert repo.record_budget_completion(r, None, checked_stream=True)
        for _ in receipts:
            task = repo.claim_budget_settlement(usage_id=row["usage_id"])
            assert task is not None
            scope = task.charge.identity.scope
            state, attempt = reserve_ledger(
                summary(limit=10000, scope=scope, epoch=task.charge.epoch),
                task.charge.identity, 2000, admitted,
            )
            states[scope.scope_type] = settle_ledger(state, attempt, task.charge, observed)
            assert repo.complete_budget_settlement(task)

        def check(cost: Decimal | None) -> None:
            for r in receipts:
                scope = r.identity.scope
                status = repo.budget_execution_status(scope)
                assert status is not None
                update = LedgerPolicyUpdate(
                    scope=scope, epoch=r.epoch, revision=status["policy_revision"],
                    token_limit=10000, enforce=True, enabled=True,
                )
                assert repo.budget_switch_usage(update) == {"tokens": 400, "usd": cost}
                assert repo.budget_scope_confirmed_tokens(
                    scope.scope_type, scope.scope_id, month, next_month,
                ) == 400
                assert repo.budget_scope_confirmed_tokens(
                    scope.scope_type, scope.scope_id, next_month, end,
                ) == 0
                with repo._connection() as c:
                    balance = c.execute(
                        "SELECT budget_scope_confirmed_usd(%s, %s, %s) AS cost",
                        (scope.scope_type, scope.scope_id, month),
                    ).fetchone()
                    assert balance["cost"] == cost
            usage, = repo.gateway_application_usage(month, next_month, [app])
            assert usage["total_tokens"] == 400 and usage["last_request_at"] == observed
            assert usage["unpriced_usage_count"] == int(cost is None)
            assert usage["usd_cost"] == cost
            assert not repo.gateway_application_usage(next_month, end, [app])
            activity, = repo.gateway_application_usage_activity(
                app, midnight, midnight + timedelta(seconds=5), "day", "UTC",
            )
            assert activity["totals"]["total_tokens"] == 400
            by_scope = repo.token_usage_by_budget_scope(
                datetime.combine(month, time.min, tzinfo=UTC), midnight,
            )
            assert {
                r["scope_id"]: (r["used_tokens"], r["unpriced_usage_count"], r["used_usd"])
                for r in by_scope
            } == {k: (400, int(cost is None), cost or Decimal(0))
                  for k in ("unit-org", "unit-dept", person)}
            assert not repo.token_usage_by_budget_scope(
                midnight, datetime.combine(end, time.min, tzinfo=UTC),
            )

        check(None)
        price = ModelPrice(input_price_per_million=10, cached_price_per_million=1,
                           cache_write_price_per_million=20, output_price_per_million=30)
        with patch.object(repo, "model_prices", return_value={row["model_id"]: price}):
            priced = UsageProcessor(repo, CoefficientResolver({}), execution_enabled=True)
            full = {**event, "input_tokens": 300, "cached_tokens": 0, "cache_write_tokens": 0,
                    "output_tokens": 100, "tokens_consumed": 400, "usage_complete": True,
                    "estimated": False, "ingest_error": None}
            assert priced.process(full) and priced.process(full)
        evidence = {
            "source": "observer", "observed_at": observed.isoformat(), "input_tokens": 300,
            "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 100, "total_tokens": 400,
        }
        for r in receipts:
            state, attempt = states[r.identity.scope.scope_type]
            for phase in ("prepare", "apply"):
                state, attempt = complete_ledger(
                    state, attempt, r, evidence, observed, stream_phase=phase,
                )
            assert state.confirmed_tokens == 400
            repo.record_stream_completion(r, attempt)
        check(Decimal("0.006"))
