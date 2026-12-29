from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from ..domain.anomaly_engine import evaluate_anomaly_rules
from ..domain.application_access import (
    GatewayApplicationLedgerState,
    UsageApplicationAttribution,
)
from ..domain.enterprise import enterprise_catalog
from ..domain.gateway_targets import UsageGatewayAttribution
from ..domain.ledger import (
    BudgetReservationAdmission,
    BudgetReservationFinalization,
    LedgerAdmissionReceipt,
)
from ..domain.model_router import ROUTER_BOUND_PREFIX, ROUTER_OBSERVATION_PREFIX
from ..domain.models import (
    ApimCacheReadBucket,
    AuditFindingUpdate,
    ModelIdentity,
    ModelPrice,
    OptimizationEventCreate,
    ReconciledUsage,
    TokenUsageRecord,
    UsageRequestDetail,
    UsageRequestSummary,
    request_outcome,
)
from ..domain.runtime_models import PlatformInvocationAttempt, PlatformInvocationCompletion
from .in_memory_applications import InMemoryApplicationRepositoryMixin
from .in_memory_assistant import InMemoryAssistantRepositoryMixin
from .in_memory_billable_requests import InMemoryBillableRequestRepositoryMixin
from .in_memory_budgets import InMemoryBudgetRepositoryMixin
from .in_memory_gateway_targets import InMemoryGatewayTargetRepositoryMixin
from .in_memory_publications import InMemoryPublicationRepositoryMixin
from .in_memory_registry import InMemoryRegistryRepositoryMixin
from .in_memory_router import InMemoryRouterRepositoryMixin
from .repository import (
    CACHE_DIMENSION_FIELDS,
    QueryRepository,
    UsageFilters,
    apply_router_totals,
    cache_distribution_supported,
    cache_scope_for_filters,
    enrich_router_attempts,
)
from .repository_support import project_trace_admission


def _repriced(record: TokenUsageRecord, item: ReconciledUsage) -> float:
    """Reprice from the unit prices stored at ingestion, never from today's registry."""
    assert item.input_tokens is not None and item.output_tokens is not None
    if record.input_price_per_million is None or record.output_price_per_million is None:
        return record.estimated_cost
    cached_price = (
        record.cached_price_per_million
        if record.cached_price_per_million is not None
        else record.input_price_per_million
    )
    write_price = (
        record.cache_write_price_per_million
        if record.cache_write_price_per_million is not None
        else cached_price
    )
    # Missing streamed cache usage remains a zero-valued lower bound in legacy numeric columns.
    cached_tokens = record.cached_tokens if item.cached_tokens is None else item.cached_tokens
    cache_reads = max(cached_tokens - record.cache_write_tokens, 0)
    return round(
        (
            item.input_tokens * record.input_price_per_million
            + cache_reads * cached_price
            + record.cache_write_tokens * write_price
            + item.output_tokens * record.output_price_per_million
        )
        / 1_000_000,
        8,
    )


def metric(et: float, input_: int, cached: int, output: int, calls: int) -> dict[str, Any]:
    return {
        "et": et,
        "total_tokens": input_ + cached + output,
        "input_tokens": input_,
        "cached_tokens": cached,
        "cache_read_tokens": cached,
        "output_tokens": output,
        "calls": calls,
    }


class InMemoryRepository(
    InMemoryRegistryRepositoryMixin,
    InMemoryGatewayTargetRepositoryMixin,
    InMemoryApplicationRepositoryMixin,
    InMemoryPublicationRepositoryMixin,
    InMemoryAssistantRepositoryMixin,
    InMemoryBudgetRepositoryMixin,
    InMemoryBillableRequestRepositoryMixin,
    InMemoryRouterRepositoryMixin,
    QueryRepository,
):
    def begin_platform_invocation(self, attempt: PlatformInvocationAttempt) -> None:
        with self.invocation_attempt_lock:
            if attempt.request_id in self.invocation_attempts:
                raise ValueError("Platform invocation request ID has already been used")
            self.invocation_attempts[attempt.request_id] = attempt.model_copy(deep=True)

    def finish_platform_invocation(self, completion: PlatformInvocationCompletion) -> None:
        with self.invocation_attempt_lock:
            previous = self.invocation_completions.get(completion.request_id)
            if completion.request_id not in self.invocation_attempts or (
                previous is not None and previous != completion
            ):
                raise ValueError("Platform invocation completion is missing or immutable")
            self.invocation_completions[completion.request_id] = completion.model_copy(deep=True)

    def platform_request_person_recorded(self, request_id: str, user_id: str) -> bool:
        attempt = self.invocation_attempts.get(request_id)
        return (attempt is not None and attempt.metadata.user_id == user_id) or any(
            str(row.id) == request_id and row.scope_type == "person" and row.scope_id == user_id
            for row in self.billable_requests.values()
        )

    def budget_scope_confirmed_tokens(
        self, scope_type: str, scope_id: str, period_start: date, period_end: date,
    ) -> int:
        return super().budget_scope_confirmed_tokens(
            scope_type, scope_id, period_start, period_end
        ) + self._billable_budget_adjustment(scope_type, scope_id, period_start, period_end)

    def gateway_application_ledger_snapshot(
        self, period_start: date, period_end: date
    ) -> Sequence[dict[str, Any]]:
        return [{**row, "confirmed_tokens": self.budget_scope_confirmed_tokens(
            "application", str(row["application_id"]), period_start, period_end
        )} for row in super().gateway_application_ledger_snapshot(period_start, period_end)]

    def settled_reservation_correlations(
        self, correlation_ids: Sequence[str], *, scope_type: str, scope_id: str | None = None,
    ) -> set[str]:
        return super().settled_reservation_correlations(
            correlation_ids, scope_type=scope_type, scope_id=scope_id
        ) | self.settled_billable_requests(list(correlation_ids), scope_type, scope_id)

    def __init__(self) -> None:
        from ..domain.billable_requests import BillableRequestAttempt

        self.invocation_attempts: dict[str, PlatformInvocationAttempt] = {}
        self.invocation_completions: dict[str, PlatformInvocationCompletion] = {}
        self.invocation_attempt_lock = threading.RLock()
        self.billable_requests: dict[UUID, BillableRequestAttempt] = {}
        self.billable_request_lock = threading.RLock()
        self.evidence_policy_effective_at: datetime | None = None
        self.budget_reservation_admissions: dict[
            tuple[str, str, str], BudgetReservationAdmission
        ] = {}
        self.budget_evidence_conflicts: set[tuple[str, str, str, int, int]] = set()
        self.budget_evidence_received_at: dict[str, datetime] = {}
        self.reconciled_usage_ids: set[str] = set()
        now = datetime(2026, 7, 17, 8, tzinfo=UTC)
        self.reconciliation_state: dict[str, datetime] = {}
        self.apim_api_id = "turnstile-llm"
        self.apim_cache_read_buckets: dict[tuple[str, str, str, datetime], int] = {}
        self.budget_reservation_finalizations: dict[
            tuple[str, str, str, str, str, datetime], BudgetReservationFinalization
        ] = {}
        self.gateway_application_ledger_states: dict[
            tuple[date, UUID], GatewayApplicationLedgerState
        ] = {}
        self.gateway_application_ledger_finalization_states: dict[
            tuple[date, UUID], dict[str, Any]
        ] = {}
        self.application_owner_rows: list[dict[str, Any]] = []
        self.findings = [
            {
                "id": UUID("a1000000-0000-4000-8000-000000000001"),
                "created_at": now,
                "updated_at": now,
                "rule_id": "run-turn-spike",
                "severity": "critical",
                "workflow": "release-regression-check",
                "run_id": "run-foundry-loop-0717",
                "evidence": {"turns": 18, "historical_p95": 5},
                "status": "new",
                "assignee": None,
                "suggestion": "检查工具调用终止条件与重试上限",
                "resolution_note": None,
            }
        ]
        self.optimizations = [
            self._optimization(
                UUID("b1000000-0000-4000-8000-000000000001"),
                "pull-request-review",
                "裁剪 MCP 工具集",
                -62.0,
            )
        ]
        self.usage_records: list[TokenUsageRecord] = []
        self.usage_application_attributions: dict[str, UsageApplicationAttribution] = {}
        self.pinned_reports: list[dict[str, Any]] = []
        self.pinned_charts: list[dict[str, Any]] = []
        self.conversations: list[dict[str, Any]] = []
        # Mirrors the single seeded row migration 027 creates.
        self.assistant_setting: dict[str, Any] = {
            "model_id": None,
            "auto_title": True,
            "updated_at": None,
            "updated_by": None,
        }
        self.token_budgets: dict[tuple[date, str, str], dict[str, Any]] = {}
        self.budget_roll_forward: dict[date, dict[str, Any]] = {}
        self.token_budget_audit: list[dict[str, Any]] = []
        self.user_model_policies: dict[str, dict[str, Any]] = {}
        self.user_model_access_audit: list[dict[str, Any]] = []
        self.gateway_publications: list[dict[str, Any]] = []
        self.multi_target_rollouts: list[dict[str, Any]] = []
        self.multi_target_rollout_children: list[dict[str, Any]] = []
        self.apim_targets: dict[UUID, dict[str, Any]] = {}
        self.gateway_deployments: dict[UUID, dict[str, Any]] = {}
        self.gateway_instance_observations: dict[
            tuple[UUID, str], dict[str, Any]
        ] = {}
        self.gateway_deployment_inventories: dict[UUID, dict[str, Any]] = {}
        self.apim_target_route_bindings: dict[UUID, dict[str, Any]] = {}
        self.usage_gateway_attributions: dict[str, dict[str, Any]] = {}
        self.gateway_publication_audit: list[dict[str, Any]] = []
        self.gateway_publication_outbox: list[dict[str, Any]] = []
        self.gateway_publication_secrets: dict[UUID, bytes] = {}
        self.effective_gateway_releases: dict[UUID, UUID] = {}
        self.gateway_release_protections: dict[UUID, dict[str, Any]] = {}
        self.gateway_release_protection_audit: list[dict[str, Any]] = []
        self.gateway_release_operations: list[dict[str, Any]] = []
        self.gateway_release_operation_secrets: dict[UUID, bytes] = {}
        self.gateway_release_operation_audit: list[dict[str, Any]] = []
        self.gateway_release_integrity_snapshots: list[dict[str, Any]] = []
        self.gateway_release_gc_plans: list[dict[str, Any]] = []
        self.gateway_applications: list[dict[str, Any]] = []
        self.gateway_application_avatars: dict[UUID, dict[str, Any]] = {}
        self.gateway_application_subscriptions: list[dict[str, Any]] = []
        self.gateway_application_budgets: dict[tuple[date, UUID], dict[str, Any]] = {}
        self.gateway_application_model_policies: dict[UUID, dict[str, Any]] = {}
        self.gateway_application_model_access: dict[UUID, set[UUID]] = {}
        self.gateway_application_audit: list[dict[str, Any]] = []
        self.department_enforcement: dict[str, dict[str, Any]] = {
            department.id: {
                "department_id": department.id,
                "mode": "audit",
                "updated_at": datetime.now(UTC),
                "updated_by": "seed",
            }
            for department in enterprise_catalog().departments
        }
        self.department_enforcement_audit: list[dict[str, Any]] = []
        self.anomaly_rules = [
            self._anomaly_rule(
                UUID("61000000-0000-4000-8000-000000000001"),
                "错误率超过 5%",
                "error_rate_percent",
                "absolute",
                5,
                20,
                "critical",
                now,
            ),
            self._anomaly_rule(
                UUID("61000000-0000-4000-8000-000000000002"),
                "慢请求超过 2 秒",
                "request_latency_ms",
                "absolute",
                2000,
                1,
                "warning",
                now,
            ),
            self._anomaly_rule(
                UUID("61000000-0000-4000-8000-000000000003"),
                "高成本请求 P99",
                "request_cost_usd",
                "percentile",
                99,
                2,
                "warning",
                now,
            ),
            self._anomaly_rule(
                UUID("61000000-0000-4000-8000-000000000004"),
                "Agent 高频调用 P99",
                "agent_request_count",
                "percentile",
                99,
                2,
                "warning",
                now,
            ),
        ]
        self.model_routers: list[dict[str, Any]] = []
        self.model_router_revisions: list[dict[str, Any]] = []
        self.model_router_specs: list[dict[str, Any]] = []
        self.model_router_spec_revisions: list[dict[str, Any]] = []
        self.model_router_context_fields: list[dict[str, Any]] = [
            {
                "name": name,
                "version": 1,
                "value_type": value_type,
                "source": source,
                "enabled": True,
            }
            for name, value_type, source in (
                ("user_id", "string", "authenticated_identity"),
                ("task_type", "string", "client_claim"),
                ("request_parameter", "string", "server_derived"),
                ("prompt_length", "integer", "server_derived"),
                ("required_capability", "string", "server_derived"),
                ("stream", "boolean", "server_derived"),
                ("tools_present", "boolean", "server_derived"),
            )
        ]
        self.model_router_model_facts: list[dict[str, Any]] = []
        self.model_router_profiles: list[dict[str, Any]] = []
        self.model_router_evaluations: list[dict[str, Any]] = []
        self.user_model_router_policies: dict[str, dict[str, Any]] = {}
        self.user_model_router_access: dict[str, set[UUID]] = {}
        self.user_model_router_access_audit: list[dict[str, Any]] = []
        self.model_router_run_bindings: dict[
            tuple[UUID, int, str, str], dict[str, Any]
        ] = {}
        self.model_router_invocations: dict[str, dict[str, Any]] = {}
        self.gateways = [
            {
                "id": UUID("10000000-0000-4000-8000-000000000001"),
                "name": "Azure API Management",
                "implementation": "apim",
                "base_url": "https://gateway.example.test/mock-apim",
                "auth_type": "api_key",
                "credential_ciphertext": None,
                "credential_hint": None,
                "enabled": True,
                "is_default": True,
                "config": {"header_name": "Ocp-Apim-Subscription-Key"},
                "created_at": now,
                "updated_at": now,
            },
        ]
        self.providers = [
            self._provider(
                UUID("20000000-0000-4000-8000-000000000001"),
                "GitHub Copilot",
                "github",
                now,
            ),
            self._provider(
                UUID("20000000-0000-4000-8000-000000000003"),
                "Microsoft Foundry",
                "microsoft_foundry",
                now,
                auth_type="api_key",
            ),
        ]
        self.runtimes = [
            self._runtime(
                UUID("30000000-0000-4000-8000-000000000001"),
                self.providers[0],
                "GitHub Copilot CLI",
                "copilot_cli",
                now,
                is_default=True,
                config={
                    "command": "copilot",
                    "args": [
                        "-p",
                        "{prompt}",
                        "--silent",
                        "--no-color",
                        "--disable-builtin-mcps",
                        "--no-custom-instructions",
                    ],
                    "timeout_seconds": 120,
                },
            ),
            self._runtime(
                UUID("30000000-0000-4000-8000-000000000003"),
                self.providers[1],
                "Microsoft Foundry via APIM",
                "foundry",
                now,
                gateway=self.gateways[0],
                enabled=True,
                config={
                    "path": "/chat/completions",
                    "api_format": "openai_chat",
                    "backend_path": "/openai/v1/chat/completions",
                },
            ),
        ]
        self.models = [
            self._model(
                UUID("40000000-0000-4000-8000-000000000003"),
                self.providers[1],
                self.runtimes[1],
                "gpt-4.1",
                "GPT-4.1 (Foundry)",
                now,
                enabled=False,
                capabilities=["chat", "tools", "vision"],
            ),
            self._model(
                UUID("9b45b7e1-403d-4c6c-a877-5dc77775b911"),
                self.providers[1],
                self.runtimes[1],
                "gpt-5.6-luna",
                "gpt-5.6-luna",
                now,
                capabilities=["chat", "tools", "reasoning"],
                context_window=None,
                input_cost_per_million=1,
                output_cost_per_million=6,
                allowed_roles=["owner", "admin", "member", "service"],
            ),
            self._model(
                UUID("cd73c88d-9511-4e20-9bcf-d591382086fd"),
                self.providers[1],
                self.runtimes[1],
                "gpt-5.3-chat",
                "gpt-5.3-chat",
                now,
                capabilities=["chat", "tools", "reasoning"],
                context_window=None,
                input_cost_per_million=5,
                output_cost_per_million=30,
                allowed_roles=["owner", "admin", "member", "service"],
            ),
            self._model(
                UUID("81028b7f-b1ea-40c6-a0ae-1c1e29f9efba"),
                self.providers[1],
                self.runtimes[1],
                "gpt-5.4",
                "gpt-5.4",
                now,
                capabilities=["chat", "tools", "reasoning"],
                context_window=None,
                input_cost_per_million=2.5,
                output_cost_per_million=15,
                allowed_roles=["owner", "admin", "member", "service"],
            ),
            self._model(
                UUID("355eae31-4332-499e-a47e-74ab568aa52a"),
                self.providers[1],
                self.runtimes[1],
                "gpt-5.6-sol",
                "gpt-5.6-sol",
                now,
                capabilities=["chat", "tools", "reasoning"],
                context_window=None,
                input_cost_per_million=5,
                output_cost_per_million=30,
                allowed_roles=["owner", "admin", "member", "service"],
            ),
            self._model(
                UUID("a1b70d94-3012-461b-a3cd-ace46e2cb9ab"),
                self.providers[1],
                self.runtimes[1],
                "gpt-5.6-terra",
                "gpt-5.6-terra",
                now,
                capabilities=["chat", "tools", "reasoning"],
                context_window=None,
                input_cost_per_million=2.5,
                output_cost_per_million=15,
                allowed_roles=["owner", "admin", "member", "service"],
            ),
        ]

    def write_token_usage(
        self,
        record: TokenUsageRecord,
        application: UsageApplicationAttribution | None = None,
        *,
        gateway: UsageGatewayAttribution | None = None,
        terminal_observation: dict[str, Any] | None = None,
        execution_receipts: Sequence[LedgerAdmissionReceipt] = (),
        usage_complete: bool = False,
        gateway_profile_id: UUID | None = None,
        native_gateway_id: str | None = None,
        evidence_source: str = "apim",
    ) -> None:
        if execution_receipts or terminal_observation is not None:
            raise RuntimeError("Budget execution requires the durable PostgreSQL repository")
        with self.billable_request_lock:
            if gateway is not None and gateway.usage_id != record.id:
                raise ValueError("Gateway attribution must match the canonical usage ID")
            original_records = list(self.usage_records)
            original_applications = deepcopy(self.usage_application_attributions)
            original_gateways = deepcopy(self.usage_gateway_attributions)
            original_receipts = dict(self.budget_evidence_received_at)
            original_conflicts = set(self.budget_evidence_conflicts)
            try:
                usage_id = self._write_token_usage(record, application, gateway)
                if gateway is not None:
                    self.upsert_usage_gateway_attribution(gateway.model_copy(update={
                        "usage_id": usage_id,
                    }))
            except Exception:
                self.usage_records = original_records
                self.usage_application_attributions = original_applications
                self.usage_gateway_attributions = original_gateways
                self.budget_evidence_received_at = original_receipts
                self.budget_evidence_conflicts = original_conflicts
                raise

    def _write_token_usage(
        self, record: TokenUsageRecord, application: UsageApplicationAttribution | None,
        gateway: UsageGatewayAttribution | None = None,
    ) -> str:
        if record.usage_domain == "apim":
            candidates = [
                existing
                for existing in self.usage_records
                if (
                    existing.usage_domain == "apim"
                    and existing.correlation_id == record.correlation_id
                    and record.stream_started_at is None
                    and existing.stream_started_at is None
                    and (
                        gateway is None
                        or (
                            self.usage_gateway_attributions.get(existing.id, {}).get(
                                "apim_target_id"
                            )
                            == gateway.apim_target_id
                            and self.usage_gateway_attributions.get(existing.id, {}).get(
                                "native_gateway_id"
                            )
                            == gateway.native_gateway_id
                        )
                    )
                )
                or existing.id == record.id
            ]
            if len(candidates) > 1:
                raise ValueError("APIM correlation identity is ambiguous")
            if candidates:
                existing = candidates[0]
                if (
                    existing.usage_domain != "apim"
                    or existing.correlation_id != record.correlation_id
                    or existing.user_id != record.user_id
                ):
                    raise ValueError("APIM correlation identity conflicts with stored usage")
                if existing.stream_started_at is not None and gateway is None:
                    raise ValueError("Stream usage requires its verified Gateway binding")
                if existing.stream_started_at is not None or record.stream_started_at is not None:
                    retained = existing.verified_stream_total
                    if not existing.estimated and existing.ingest_error is None:
                        retained = existing.observed_total_tokens
                    incoming = record.verified_stream_total
                    if not record.estimated and record.ingest_error is None:
                        incoming = record.observed_total_tokens
                    if retained is not None and incoming is not None and retained != incoming:
                        raise ValueError("Conflicting verified stream total requires review")
                record = record.model_copy(update={"id": existing.id})
        if record.provider_outcome is not None and gateway is None:
            raise ValueError("Provider stream evidence requires verified Gateway attribution")
        attributed = self.usage_application_attributions.get(record.id)
        if (
            application is not None
            and attributed is not None
            and (
                application.model_copy(
                    update={"application_admission": None, "application_name_snapshot": ""}
                )
                != attributed.model_copy(
                    update={"application_admission": None, "application_name_snapshot": ""}
                )
            )
        ):
            raise ValueError("Usage application attribution is immutable")
        self.budget_evidence_received_at.setdefault("usage:" + record.id, datetime.now(UTC))
        for index, existing in enumerate(self.usage_records):
            if existing.id != record.id:
                continue
            if (
                record.estimated and record.status_code == 0 and existing.estimated
                and existing.id not in self.reconciled_usage_ids
                and 100 <= existing.status_code < 400
            ):
                self.usage_records[index] = existing.model_copy(update={
                    field: getattr(record, field)
                    for field in ("status", "status_code", "error_message", "ingest_error")
                })
            if existing.estimated and not record.estimated:
                original_price = (
                    ModelPrice.from_usage_snapshot(existing.model_dump())
                    if existing.price_context_snapshot is not None
                    or existing.input_price_per_million is not None
                    or existing.output_price_per_million is not None
                    else None
                )
                if original_price is not None:
                    prices = original_price.snapshot_prices(
                        record.input_tokens, record.cached_tokens,
                        record.output_tokens, record.cache_write_tokens,
                    )
                    prices["price_context_snapshot"] = existing.price_context_snapshot
                    prices["usd_cost"] = original_price.cost_decimal(
                        record.input_tokens,
                        record.cached_tokens,
                        record.output_tokens,
                        record.cache_write_tokens,
                    )
                    record = record.model_copy(update=prices)
                else:
                    record = record.model_copy(update={
                        field: getattr(existing, field) for field in (
                            "input_price_per_million", "cached_price_per_million",
                            "cache_write_price_per_million", "output_price_per_million",
                            "price_context_tier", "price_context_snapshot", "estimated_cost",
                            "usd_cost",
                            "usd_price_sha256", "usd_price_updated_at",
                        )
                    })
                self.usage_records[index] = record.model_copy(
                    update={
                        "budget_admission": record.budget_admission
                        or existing.budget_admission,
                        "model_admission": record.model_admission
                        or existing.model_admission,
                    }
                )
            elif not existing.estimated and not record.estimated:
                existing_tokens = (
                    existing.input_tokens + existing.cached_tokens + existing.output_tokens
                )
                incoming_tokens = record.input_tokens + record.cached_tokens + record.output_tokens
                if existing_tokens != incoming_tokens:
                    self.budget_evidence_conflicts.add((
                        "person", existing.user_id, existing.correlation_id,
                        existing_tokens, incoming_tokens,
                    ))
                updates = {
                    field: getattr(record, field)
                    for field in ("budget_admission", "model_admission")
                    if getattr(existing, field) is None and getattr(record, field) is not None
                }
                if record.runtime_authoritative:
                    updates["runtime"] = record.runtime
                if updates:
                    self.usage_records[index] = existing.model_copy(update=updates)
            if record.provider_outcome is not None or existing.provider_outcome is not None:
                measured = self.usage_records[index]
                outcome = existing.provider_outcome
                if record.provider_outcome is not None and (
                    outcome in {None, "unknown"} or outcome == "interrupted"
                    and record.provider_outcome in {"completed", "incomplete", "failed"}
                ):
                    outcome = record.provider_outcome
                error_code = existing.provider_error_code
                if outcome == record.provider_outcome == "failed":
                    error_code = error_code or record.provider_error_code
                total = existing.verified_stream_total
                if not measured.estimated and measured.ingest_error is None:
                    total = measured.input_tokens + measured.cached_tokens + measured.output_tokens
                elif total is None:
                    total = record.verified_stream_total
                self.usage_records[index] = measured.model_copy(update={
                    "provider_outcome": outcome, "provider_error_code": error_code,
                    "verified_stream_total": total,
                    "stream_started_at": existing.stream_started_at or record.stream_started_at,
                    "router_trace_pending": (
                        existing.router_trace_pending or record.router_trace_pending
                    ),
                    "stream_evidence_updated_at": (
                        datetime.now(UTC)
                        if measured is not existing or outcome != existing.provider_outcome
                        or error_code != existing.provider_error_code
                        or total != existing.verified_stream_total
                        or (record.router_trace_pending and not existing.router_trace_pending)
                        else existing.stream_evidence_updated_at
                    ),
                })
            if application is not None:
                self._write_usage_application_attribution(record.id, application)
            return record.id
        self.usage_records.append(record.model_copy(update={
            "stream_evidence_updated_at": datetime.now(UTC),
        }) if record.provider_outcome is not None else record)
        if application is not None:
            self._write_usage_application_attribution(record.id, application)
        return record.id

    def model_prices(self) -> dict[str, ModelPrice]:
        prices: dict[str, ModelPrice] = {}
        for model in self.models:
            price = ModelPrice.from_registry(model)
            if price is None:
                continue
            prices[str(model["id"])] = price
            prices[model["model_key"]] = price
        return prices

    def model_identities(self) -> dict[str, ModelIdentity]:
        identities: dict[str, ModelIdentity] = {}
        for publication in self.gateway_publications:
            if publication["publication_kind"] != "model_remove" or publication[
                "status"
            ] not in {"active", "superseded"}:
                continue
            for target in publication["desired_spec"].get("removed_models", []):
                model_id = str(target["model_id"])
                identity = ModelIdentity(
                    model_id=model_id,
                    display_name=str(target["display_name"]),
                )
                identities[model_id] = identity
                identities[str(target["model_key"])] = identity
        for model in self.models:
            identity = ModelIdentity(
                model_id=str(model["id"]),
                display_name=model.get("display_name") or model["model_key"],
            )
            identities[str(model["id"])] = identity
            identities[model["model_key"]] = identity
        return identities

    def reconciliation_watermark(self, source: str) -> datetime | None:
        return self.reconciliation_state.get(source)

    def oldest_unreconciled_usage(self, since: datetime) -> datetime | None:
        pending = [
            record.stream_started_at or record.ts
            for record in self.usage_records
            if record.usage_domain == "apim" and (
                record.stream_started_at is not None and record.stream_started_at >= since
                and (record.provider_outcome in {"unknown", "interrupted"} or record.estimated)
                or record.stream_started_at is None and record.estimated
                and 100 <= record.status_code < 400
                and record.id not in self.reconciled_usage_ids and record.ts >= since
            )
        ]
        measured = {record.id for record in self.usage_records if not record.estimated}
        pending.extend(
            item.stream_binding.started_at
            for item in self.budget_reservation_finalizations.values()
            if item.stream_binding is not None and item.stream_binding.started_at >= since
            and item.correlation_id not in measured
        )
        return min(pending) if pending else None

    def save_reconciliation_state(
        self, source: str, watermark: datetime, matched: int, scanned: int
    ) -> None:
        self.reconciliation_state[source] = watermark

    def apply_reconciled_usage(self, items: Sequence[ReconciledUsage]) -> int:
        by_correlation = {item.correlation_id: item for item in items
                          if item.provider_error_code is None}
        failures = {(item.correlation_id, (item.gateway_resource_id or "").casefold(),
                     (item.api_id or "").casefold()): item for item in items
                    if item.provider_error_code == "rate_limit_exceeded"}
        matched = 0
        for index, record in enumerate(self.usage_records):
            if record.usage_domain != "apim":
                continue
            if failures and 200 <= record.status_code < 300:
                gateway = self.usage_gateway_attributions.get(record.id) or {}
                target_id = gateway.get("apim_target_id")
                target = self.apim_targets.get(target_id, {}) if isinstance(target_id, UUID) else {}
                target_resource = str(target.get("arm_resource_id", "")).casefold()
                failure = failures.get((record.correlation_id, target_resource,
                                        str(target.get("api_id", "")).casefold()))
                if (
                    failure is not None and failure.observed_at is not None and target_resource
                    and gateway.get("is_managed")
                    and str(gateway.get("apim_service_id", "")).casefold()
                    in {target_resource, str(target.get("service_name", "")).casefold()}
                    and (record.estimated
                         and record.provider_outcome in {None, "unknown", "interrupted"}
                         or record.provider_outcome == "failed"
                         and record.provider_error_code is None)
                ):
                    self.usage_records[index] = record.model_copy(update={
                        "provider_outcome": "failed", "provider_error_code": "rate_limit_exceeded",
                        "stream_started_at": record.stream_started_at or failure.observed_at,
                        "stream_evidence_updated_at": datetime.now(UTC),
                    })
                    matched += 1
                    continue
            item = by_correlation.get(record.correlation_id)
            if (
                item is None
                or item.input_tokens is None or item.output_tokens is None
                or record.provider_outcome is not None
                or not record.estimated
                or not 100 <= record.status_code < 400
                or record.id in self.reconciled_usage_ids
                or (record.ingest_error == "stream_cache_usage_unavailable"
                    and record.price_context_snapshot is None)
            ):
                continue
            cache_unknown = item.cached_tokens is None
            context_prices = (
                ModelPrice.model_validate(record.price_context_snapshot).snapshot_prices(
                    item.input_tokens, item.cached_tokens,
                    item.output_tokens, record.cache_write_tokens,
                ) if record.price_context_snapshot is not None and item.cached_tokens is not None
                else {}
            )
            exact_usd_cost = None
            if not cache_unknown:
                usage_price = ModelPrice.from_usage_snapshot(record.model_dump())
                if usage_price is not None:
                    exact_usd_cost = usage_price.cost_decimal(
                        item.input_tokens,
                        item.cached_tokens or 0,
                        item.output_tokens,
                        record.cache_write_tokens,
                    )
            self.usage_records[index] = record.model_copy(
                update={
                    "input_tokens": item.input_tokens,
                    "output_tokens": item.output_tokens,
                    "cached_tokens": (
                        record.cached_tokens if cache_unknown else item.cached_tokens
                    ),
                    "estimated_cost": _repriced(record, item),
                    "usd_cost": exact_usd_cost,
                    "estimated": cache_unknown,
                    "ingest_error": (
                        "stream_cache_usage_unavailable" if cache_unknown else None
                    ),
                    **context_prices,
                }
            )
            if record.price_context_snapshot is None or not cache_unknown:
                self.reconciled_usage_ids.add(record.id)
            self.budget_evidence_received_at.setdefault(
                "reconciled:" + record.id, datetime.now(UTC)
            )
            matched += 1
        return matched

    def upsert_apim_cache_read_buckets(
        self,
        api_id: str,
        window_start: datetime,
        window_end: datetime,
        items: Sequence[ApimCacheReadBucket],
    ) -> int:
        for item in items:
            self.apim_cache_read_buckets[
                (
                    item.api_id,
                    item.dimension_type,
                    item.dimension_value,
                    item.bucket_start,
                )
            ] = item.cache_read_tokens
        return len(items)

    def apim_cache_read_totals(
        self,
        from_: datetime,
        to: datetime,
        dimension_type: str,
        dimension_values: Sequence[str] | None = None,
    ) -> dict[str, int]:
        if dimension_type != "global" or (
            dimension_values is not None and tuple(dimension_values) != ("all",)
        ):
            return {}
        allowed = None if dimension_values is None else set(dimension_values)
        totals: dict[str, int] = {}
        for (
            api_id,
            item_dimension_type,
            dimension_value,
            bucket_start,
        ), value in self.apim_cache_read_buckets.items():
            if (
                api_id != self.apim_api_id
                or item_dimension_type != dimension_type
                or not from_ <= bucket_start < to
                or (allowed is not None and dimension_value not in allowed)
            ):
                continue
            totals[dimension_value] = totals.get(dimension_value, 0) + value
        return totals

    def _apply_metric_cache(
        self,
        totals: dict[str, Any],
        records: Sequence[TokenUsageRecord],
        from_: datetime,
        to: datetime,
        dimension_type: str,
        dimension_values: Sequence[str],
    ) -> None:
        by_hour: dict[datetime, list[TokenUsageRecord]] = {}
        for record in records:
            hour = record.ts.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
            by_hour.setdefault(hour, []).append(record)
        dimension_field = (
            dimension_type if dimension_type == "runtime" else f"{dimension_type}_id"
        )
        database_cache = int(totals.get("cache_read_tokens", 0))
        extra_cache = 0
        for (api_id, kind, dimension_value, hour), value in self.apim_cache_read_buckets.items():
            if (api_id != self.apim_api_id or kind != dimension_type
                    or dimension_value not in dimension_values or not from_ <= hour < to):
                continue
            hourly = by_hour.get(hour, [])
            if any(item.provider_outcome is not None for item in hourly):
                continue
            observed = sum(
                max(record.cached_tokens - record.cache_write_tokens, 0)
                for record in hourly
                if record.ingest_source == "eventhub"
                and (
                    dimension_type == "global"
                    or str(getattr(record, dimension_field)) == dimension_value
                )
            )
            extra_cache += max(value - observed, 0)
        corrected = database_cache + extra_cache
        totals["cache_read_tokens"] = corrected
        totals["total_tokens"] = max(
            int(totals["total_tokens"]) + corrected - database_cache, 0
        )

    def _matches(self, record: TokenUsageRecord, filters: UsageFilters) -> bool:
        if record.usage_domain != "apim":
            return False
        if (
            record.ingest_error == "budget_pre_dispatch_denial"
            and record.budget_admission == "budget_protocol_fenced"
            and record.user_id == "unattributed"
            and record.model_id == "unattributed"
            and record.request_source == "unattributed"
        ):
            return False
        for field, value in (
            ("organization_id", filters.organization_id),
            ("department_id", filters.department_id),
            ("project_id", filters.project_id),
            ("agent_id", filters.agent_id),
            ("model_id", filters.model_id),
            ("user_id", filters.user_id),
            ("runtime", filters.runtime),
            ("status_code", filters.status_code),
        ):
            if value is None:
                continue
            actual = getattr(record, field)
            if isinstance(value, tuple):
                if value and actual not in value:
                    return False
                continue
            if actual != value:
                return False
        gateway = self.usage_gateway_attributions.get(record.id)
        if filters.apim_target_id is not None and (
            gateway is None or gateway["apim_target_id"] != filters.apim_target_id
        ):
            return False
        return not (
            filters.gateway_deployment_id is not None
            and (
                gateway is None
                or gateway["gateway_deployment_id"]
                != filters.gateway_deployment_id
            )
        )

    def _usage_between(
        self, from_: datetime, to: datetime, filters: UsageFilters
    ) -> list[TokenUsageRecord]:
        return [
            record
            for record in self.usage_records
            if from_ <= record.ts < to and self._matches(record, filters)
        ]

    @staticmethod
    def _percentile_cont(values: Sequence[float], fraction: float) -> float:
        """Linear interpolation between ordered values, matching PostgreSQL `percentile_cont`.

        The two repositories back the same API, so a test that passes against this one must
        mean the same thing against PostgreSQL. A discrete percentile would drift from the
        deployed behaviour on small samples, which is exactly where tests live.
        """
        if not values:
            return 0.0
        ordered = sorted(values)
        if len(ordered) == 1:
            return float(ordered[0])
        position = fraction * (len(ordered) - 1)
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        weight = position - lower
        return float(ordered[lower] * (1 - weight) + ordered[upper] * weight)

    @staticmethod
    def _executive_totals(records: Sequence[TokenUsageRecord]) -> dict[str, Any]:
        count = len(records)
        latencies = [float(record.latency_ms) for record in records]

        def in_band(low: float, high: float | None) -> int:
            return sum(
                1
                for value in latencies
                if value >= low and (high is None or value < high)
            )

        return {
            "total_tokens": sum(record.observed_total_tokens for record in records),
            "cache_read_tokens": sum(
                max(record.cached_tokens - record.cache_write_tokens, 0)
                for record in records
            ),
            "total_requests": count,
            "estimated_cost": round(sum(record.observed_estimated_cost for record in records), 8),
            "average_latency_ms": (
                sum(record.latency_ms for record in records) / count if count else 0
            ),
            "error_rate": (
                100 * sum(request_outcome(record.status_code, record.provider_outcome)
                          == "failed" for record in records) / count
                if count
                else 0
            ),
            "p50_latency_ms": InMemoryRepository._percentile_cont(latencies, 0.5),
            "p95_latency_ms": InMemoryRepository._percentile_cont(latencies, 0.95),
            "p99_latency_ms": InMemoryRepository._percentile_cont(latencies, 0.99),
            "success_requests": sum(request_outcome(record.status_code, record.provider_outcome)
                                    == "success" for record in records),
            "failed_requests": sum(request_outcome(record.status_code, record.provider_outcome)
                                   == "failed" for record in records),
            "cost_unavailable_requests": sum(
                record.provider_outcome is not None
                and (record.estimated or record.usd_cost is None)
                for record in records
            ),
            "usage_unavailable_requests": sum(
                record.provider_outcome is not None and record.verified_stream_total is None
                for record in records
            ),
            "client_error_requests": sum(
                400 <= record.status_code < 500 for record in records
            ),
            "server_error_requests": sum(
                record.status_code == 0 or record.status_code >= 500 for record in records
            ),
            "latency_under_1s": in_band(0, 1000),
            "latency_1_to_2s": in_band(1000, 2000),
            "latency_2_to_5s": in_band(2000, 5000),
            "latency_over_5s": in_band(5000, None),
        }

    @staticmethod
    def _change(current: float, previous: float) -> float | None:
        return None if previous == 0 else round((current - previous) / previous * 100, 2)

    def executive_overview(
        self,
        from_: datetime,
        to: datetime,
        filters: UsageFilters,
        previous_window: tuple[datetime, datetime] | None = None,
    ) -> dict[str, Any]:
        previous_from, previous_to = previous_window or (from_ - (to - from_), from_)
        current_records = self._usage_between(from_, to, filters)
        previous_records = self._usage_between(previous_from, previous_to, filters)
        current = self._executive_totals(current_records)
        previous = self._executive_totals(previous_records)
        scope = cache_scope_for_filters(filters)
        if scope is not None:
            dimension_type, dimension_values = scope
            for totals, records, start, end in (
                (current, current_records, from_, to),
                (previous, previous_records, previous_from, previous_to),
            ):
                self._apply_metric_cache(
                    totals,
                    records,
                    start,
                    end,
                    dimension_type,
                    dimension_values,
                )
        return {
            "from": from_,
            "to": to,
            "previous_from": previous_from,
            "generated_at": datetime.now(UTC),
            "totals": current,
            "changes_percent": {
                key: self._change(float(current[key]), float(previous[key]))
                for key in current
            },
        }

    def distribution(
        self,
        from_: datetime,
        to: datetime,
        dimension: str,
        filters: UsageFilters,
        limit: int,
        split_by: str | None = None,
    ) -> list[dict[str, Any]]:
        fields = {
            "organization": ("organization_id", "organization"),
            "department": ("department_id", "department"),
            "project": ("project_id", "project"),
            "agent": ("agent_id", "agent"),
            "model": ("model_id", "model"),
            "user": ("user_id", "user"),
            # Runtime has no separate id in telemetry, so the name is its own key.
            "runtime": ("runtime", "runtime"),
        }

        def group_key(
            record: TokenUsageRecord, identity_field: str, label_field: str
        ) -> tuple[str, str]:
            identity = str(getattr(record, identity_field))
            label = str(getattr(record, label_field))
            if identity_field == "model_id":
                identity = record.model_id or ""
                label = (
                    label or identity or "unattributed"
                    if identity in {"", "unattributed", "unknown"}
                    else ""
                )
            return identity, label

        def display_name(values: list[TokenUsageRecord], label_field: str) -> str:
            if label_field != "model":
                return str(getattr(values[0], label_field))
            latest = max(
                values, key=lambda record: (bool(record.model), record.ts, record.model)
            )
            return latest.model or latest.model_id or "unattributed"

        id_field, name_field = fields[dimension]
        grouped: dict[tuple[str, str], list[TokenUsageRecord]] = {}
        records = self._usage_between(from_, to, filters)
        for record in records:
            key = group_key(record, id_field, name_field)
            grouped.setdefault(key, []).append(record)
        total_cost = sum(record.estimated_cost for record in records)
        items = []
        for (id_, name), values in grouped.items():
            name = display_name(values, name_field)
            totals = self._executive_totals(values)
            if cache_distribution_supported(dimension, filters):
                self._apply_metric_cache(
                    totals, values, from_, to, dimension, (id_,)
                )
            cost = float(totals["estimated_cost"])
            breakdown: list[dict[str, Any]] = []
            if split_by is not None:
                split_id, split_name = fields[split_by]
                children: dict[tuple[str, str], list[TokenUsageRecord]] = {}
                for record in values:
                    child_key = group_key(record, split_id, split_name)
                    children.setdefault(child_key, []).append(record)
                breakdown = sorted(
                    (
                        {
                            "id": child_id,
                            "name": display_name(child_values, split_name),
                            "total_tokens": sum(
                                item.input_tokens + item.cached_tokens + item.output_tokens
                                for item in child_values
                            ),
                            "total_requests": len(child_values),
                        }
                        for (child_id, _child_name), child_values in children.items()
                    ),
                    key=lambda entry: -int(entry["total_tokens"]),
                )
            items.append(
                {
                    "id": id_,
                    "name": name,
                    **totals,
                    "share_percent": round(100 * cost / total_cost, 2) if total_cost else 0,
                    "breakdown": breakdown,
                }
            )
        return sorted(
            items,
            key=lambda item: (-int(item["total_tokens"]), str(item["name"])),
        )[:limit]

    def _platform_usage(self, attempt: PlatformInvocationAttempt) -> TokenUsageRecord | None:
        completion = self.invocation_completions.get(attempt.request_id)
        if completion is None or completion.gateway_correlation_id is None:
            return None
        candidates = []
        for record in self.usage_records:
            if (
                record.request_id != attempt.request_id
                or record.usage_domain != "apim"
                or record.user_id != attempt.metadata.user_id
                or record.model_id != str(attempt.model_id)
                or (
                    completion is not None
                    and completion.gateway_correlation_id is not None
                    and completion.gateway_correlation_id != record.correlation_id
                )
            ):
                continue
            gateway = self.usage_gateway_attributions.get(record.id)
            if gateway is None:
                if attempt.gateway_deployment_id is not None:
                    continue
            elif (
                gateway["apim_target_id"] != attempt.apim_target_id
                or gateway["gateway_deployment_id"] != attempt.gateway_deployment_id
                or gateway["native_gateway_id"] != attempt.native_gateway_id
                or str(gateway["apim_service_id"]).casefold()
                != str(attempt.apim_service_id).casefold()
            ):
                continue
            application = self.usage_application_attributions.get(record.id)
            if attempt.application_id is not None and (
                application is None or application.application_id != attempt.application_id
            ):
                continue
            candidates.append(record)
        return candidates[0] if len(candidates) == 1 else None

    def _unmatched_invocation(self, attempt: PlatformInvocationAttempt) -> dict[str, Any]:
        completion = self.invocation_completions.get(attempt.request_id)
        metadata = attempt.metadata
        detail = UsageRequestDetail(
            request_id=attempt.request_id,
            trace_id="platform:" + attempt.request_id,
            correlation_id=completion.gateway_correlation_id if completion else None,
            timestamp=attempt.started_at,
            organization_id=metadata.organization_id,
            organization_name=metadata.organization,
            department_id=metadata.department_id,
            department_name=metadata.department,
            project_id=metadata.project_id,
            project_name=metadata.project,
            agent_id=metadata.agent_id,
            agent_name=metadata.agent,
            user_id=metadata.user_id,
            user_name=metadata.user,
            model_id=str(attempt.model_id),
            model_name=attempt.model_name,
            request_source=metadata.request_source,
            runtime=attempt.runtime_name,
            apim_target_id=attempt.apim_target_id,
            gateway_deployment_id=attempt.gateway_deployment_id,
            native_gateway_id=attempt.native_gateway_id,
            gateway_is_managed=attempt.native_gateway_id == "managed"
            if attempt.native_gateway_id
            else None,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            cached_tokens=0,
            latency_ms=completion.latency_ms if completion else 0,
            status_code=completion.status_code if completion else None,
            estimated_cost=0,
            cost_available=False,
            usage_available=False,
            platform_outcome=completion.outcome if completion else "dispatched",
            upstream_request_id=completion.upstream_request_id if completion else None,
            error_message="Platform invocation " + str(completion.failure_kind)
            if completion and completion.outcome == "failed"
            else None,
            provider=attempt.provider_name,
            workflow=metadata.workflow,
            run_id=metadata.run_id,
            turn_index=metadata.turn_index,
            estimated=True,
            ingest_source="platform",
            ingest_error="platform_usage_unavailable",
        ).model_dump()
        decision = self._platform_router_decision(attempt.request_id)
        if decision:
            attempts = enrich_router_attempts(decision.get("router_attempts", []), {})
            detail.update(
                {
                    key: value
                    for key, value in decision.items()
                    if key not in {"router_attempts", "created_at"}
                }
            )
            detail["router_attempts"] = attempts
            apply_router_totals(detail, attempts)
        return detail

    @staticmethod
    def _matches_trace(row: Mapping[str, Any], filters: UsageFilters) -> bool:
        for field, value in vars(filters).items():
            if value is None or value == ():
                continue
            if isinstance(value, tuple):
                if row[field] not in value:
                    return False
            elif row[field] != value:
                return False
        return True

    def _request_summary(self, record: TokenUsageRecord) -> dict[str, Any]:
        gateway = self.usage_gateway_attributions.get(record.id) or {}
        application = self.usage_application_attributions.get(record.id)
        attempt = self.invocation_attempts.get(record.request_id)
        if attempt is not None:
            matched = self._platform_usage(attempt)
            if matched is None or matched.id != record.id:
                attempt = None
        completion = self.invocation_completions.get(record.request_id) if attempt else None
        stream_unmeasured = record.provider_outcome is not None and record.estimated
        return {
            "request_id": record.request_id,
            "correlation_id": record.correlation_id,
            "trace_id": "platform:" + attempt.request_id if attempt else record.id,
            "usage_available": not record.estimated
            or record.verified_stream_total is not None or record.observed_total_tokens > 0,
            "usage_breakdown_available": (
                not record.estimated if record.provider_outcome is not None else None
            ),
            "provider_outcome": record.provider_outcome,
            "provider_error_code": record.provider_error_code,
            "evidence_updated_at": record.stream_evidence_updated_at,
            "unbound_router_observation": record.ingest_source == "router_trace",
            "platform_outcome": completion.outcome
            if completion
            else "dispatched"
            if attempt
            else None,
            "gateway_status_code": record.status_code or None,
            "application_admission": application.application_admission if application else None,
            "budget_admission": record.budget_admission,
            "model_admission": record.model_admission,
            "ingest_source": record.ingest_source,
            "ingest_error": record.ingest_error,
            "upstream_request_id": completion.upstream_request_id if completion else None,
            "timestamp": record.ts,
            "organization_id": record.organization_id,
            "organization_name": record.organization,
            "department_id": record.department_id,
            "department_name": record.department,
            "project_id": record.project_id,
            "project_name": record.project,
            "agent_id": record.agent_id,
            "agent_name": record.agent,
            "user_id": record.user_id,
            "user_name": record.user,
            "model_id": record.model_id,
            "model_name": record.model,
            "request_source": record.request_source,
            "runtime": record.runtime,
            "apim_target_id": gateway.get("apim_target_id"),
            "gateway_deployment_id": gateway.get("gateway_deployment_id"),
            "native_gateway_id": gateway.get("native_gateway_id"),
            "native_gateway_instance_id": gateway.get("native_instance_id"),
            "gateway_is_managed": gateway.get("is_managed"),
            "apim_region": gateway.get("apim_region"),
            "api_revision": gateway.get("api_revision"),
            "prompt_tokens": 0 if stream_unmeasured else record.input_tokens,
            "completion_tokens": 0 if stream_unmeasured else record.output_tokens,
            "total_tokens": record.observed_total_tokens,
            "latency_ms": completion.latency_ms if completion else record.latency_ms,
            "status_code": completion.status_code if completion else record.status_code or None,
            "estimated_cost": record.observed_estimated_cost,
            "cost_available": not stream_unmeasured and (
                not record.estimated
                or record.input_tokens + record.cached_tokens + record.output_tokens > 0
            ) and (
                record.estimated_cost > 0 or (
                    record.input_price_per_million is not None
                    and record.output_price_per_million is not None
                )
            ),
            "error_message": "Platform invocation " + str(completion.failure_kind)
            if completion and completion.outcome == "failed"
            else record.error_message,
        }

    def list_usage_requests(
        self,
        from_: datetime,
        to: datetime,
        filters: UsageFilters,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> list[dict[str, Any]]:
        records = sorted(
            self._usage_between(from_, to, UsageFilters()),
            key=lambda record: record.ts,
            reverse=True,
        )
        intermediate_request_ids = {
            str(attempt["request_id"])
            for logical_request_id in self.invocation_attempts
            for attempt in self._platform_router_decision(logical_request_id).get(
                "router_attempts", [],
            )
            if (attempt.get("request_id") in self.invocation_attempts
                and attempt["request_id"] != logical_request_id)
        }
        raw_usage = self._router_trace_usage()
        summaries: list[dict[str, Any]] = []
        for record in records:
            summary = self._request_summary(record)
            if summary.get("platform_outcome") and record.request_id in intermediate_request_ids:
                continue
            attempts = self._apply_router_trace(record, summary, raw_usage)
            apply_router_totals(summary, attempts)
            summaries.append(project_trace_admission(summary, summary=True))
        for attempt in self.invocation_attempts.values():
            if (
                from_ <= attempt.started_at < to and self._platform_usage(attempt) is None
                and attempt.request_id not in intermediate_request_ids
            ):
                detail = self._unmatched_invocation(attempt)
                summaries.append(
                    {
                        key: value
                        for key, value in detail.items()
                        if key in UsageRequestSummary.model_fields
                    }
                )
        for key, decision in self.model_router_invocations.items():
            if from_ <= decision["created_at"] < to:
                observation = self._legacy_router_observation(key, decision)
                if observation is not None:
                    summaries.append({
                        key: observation[key] for key in UsageRequestSummary.model_fields
                    })
        return sorted(
            (
                row for row in summaries
                if self._matches_trace(row, filters)
                and (
                    after is None
                    or (row["timestamp"], row["trace_id"]) < after
                )
            ),
            key=lambda row: (row["timestamp"], row["trace_id"]),
            reverse=True,
        )[:limit]

    def usage_request_counts(
        self, from_: datetime, to: datetime, filters: UsageFilters,
    ) -> dict[str, Any]:
        rows = self.list_usage_requests(
            from_, to, filters,
            len(self.usage_records) + len(self.invocation_attempts)
            + len(self.model_router_invocations),
        )
        counts = {
            "total_requests": 0, "success_requests": 0,
            "client_error_requests": 0, "server_error_requests": 0,
            "failed_requests": 0, "http_4xx_requests": 0, "http_5xx_requests": 0,
        }
        for row in rows:
            if row.get("unbound_router_observation"):
                continue
            counts["total_requests"] += 1
            status = row["status_code"] or 0
            if 400 <= status < 500:
                counts["client_error_requests"] += 1
            elif status >= 500 or row.get("platform_outcome") == "failed":
                counts["server_error_requests"] += 1
            actual_status = row.get("gateway_status_code") or row["status_code"]
            if actual_status is not None:
                counts["http_4xx_requests"] += int(400 <= actual_status <= 499)
                counts["http_5xx_requests"] += int(500 <= actual_status <= 599)
            outcome = request_outcome(
                actual_status, row.get("provider_outcome"), row.get("platform_outcome"),
            )
            if outcome == "success":
                counts["success_requests"] += 1
            elif outcome == "failed":
                counts["failed_requests"] += 1
        return counts

    def get_usage_request(self, request_id: str) -> dict[str, Any] | None:
        if request_id.startswith(ROUTER_OBSERVATION_PREFIX):
            key = request_id.removeprefix(ROUTER_OBSERVATION_PREFIX)
            if (decision := self.model_router_invocations.get(key)) is not None:
                observation = self._legacy_router_observation(key, decision)
                if observation is not None:
                    return observation
        platform = self.invocation_attempts.get(request_id.removeprefix("platform:"))
        if platform is not None and self._platform_usage(platform) is None:
            return self._unmatched_invocation(platform)
        records = [
            record
            for record in self.usage_records
            if record.usage_domain == "apim"
            and (
                record.id == request_id
                or (
                    record.ingest_source != "router_trace"
                    and (
                        (platform is not None and record == self._platform_usage(platform))
                        or record.correlation_id == request_id
                        or record.request_id == request_id
                    )
                )
            )
        ]
        exact = [record for record in records if record.id == request_id]
        if not exact:
            exact = [record for record in records if record.correlation_id == request_id]
        record = max(exact or records, key=lambda item: item.ts, default=None)
        if record is None:
            return None
        result = {
            **self._request_summary(record),
            "provider": record.provider,
            "workflow": record.workflow,
            "run_id": record.run_id,
            "turn_index": record.turn_index,
            "cached_tokens": record.cached_tokens,
            "cache_write_tokens": record.cache_write_tokens,
            "input_price_per_million": record.input_price_per_million,
            "cached_price_per_million": record.cached_price_per_million,
            "cache_write_price_per_million": record.cache_write_price_per_million,
            "output_price_per_million": record.output_price_per_million,
            "price_context_tier": record.price_context_tier,
            "price_context_snapshot": deepcopy(record.price_context_snapshot),
            "estimated": record.estimated,
        }
        attempts = self._apply_router_trace(record, result, self._router_trace_usage())
        result["router_attempts"] = attempts
        apply_router_totals(result, attempts)
        return project_trace_admission(result, summary=False)

    def _router_trace_usage(self) -> dict[str, dict[str, Any]]:
        usage_by_id = {
            usage.id: {
                "input_tokens": usage.input_tokens, "cached_tokens": usage.cached_tokens,
                "cache_write_tokens": usage.cache_write_tokens,
                "output_tokens": usage.output_tokens,
                "total_tokens": usage.observed_total_tokens,
                "provider_outcome": usage.provider_outcome,
                "estimated_cost": usage.estimated_cost if not usage.estimated else None,
                "breakdown_unknown": usage.provider_outcome is not None and usage.estimated,
                "usage_available": not usage.estimated or usage.verified_stream_total is not None,
                "input_price_per_million": usage.input_price_per_million,
                "cached_price_per_million": usage.cached_price_per_million,
                "cache_write_price_per_million": usage.cache_write_price_per_million,
                "output_price_per_million": usage.output_price_per_million,
                "price_context_tier": usage.price_context_tier,
                "price_context_snapshot": usage.price_context_snapshot,
            }
            for usage in self.usage_records if usage.usage_domain == "apim"
        }
        for attempt in self.invocation_attempts.values():
            usage = self._platform_usage(attempt)
            if usage is not None:
                usage_by_id[attempt.request_id] = usage_by_id[usage.id]
        return usage_by_id

    def _apply_router_trace(
        self, record: TokenUsageRecord, row: dict[str, Any],
        usage_by_id: Mapping[str, Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        if row["unbound_router_observation"]:
            return []
        decision = self.model_router_invocations.get(ROUTER_BOUND_PREFIX + record.id)
        if decision is None:
            decision = self.model_router_invocations.get(record.id, {})
        bound = row["apim_target_id"] is not None and self._bound_router_decision(
            record.id, decision,
        )
        if not bound:
            decision = (
                self._platform_router_decision(record.request_id) if row["platform_outcome"] else {}
            )
        if not decision:
            return []
        row.update({
            name: value for name, value in decision.items()
            if name not in {"router_attempts", "created_at"}
        })
        if "router_pending" in row:
            row["router_pending"] = False
        return enrich_router_attempts(
            decision.get("router_attempts", []), usage_by_id,
            bound_stream=record.provider_outcome is not None,
            platform_bound=not bound,
        )

    @staticmethod
    def _bound_router_decision(key: str, decision: Mapping[str, Any]) -> bool:
        usage_id = key.removeprefix(ROUTER_BOUND_PREFIX)
        attempts = decision.get("router_attempts", [])
        return bool(
            usage_id.startswith("turnstile-v2-") and attempts
            and attempts[-1].get("usage_id") == usage_id
        )

    def _platform_router_decision(self, key: str) -> dict[str, Any]:
        decision = self.model_router_invocations.get(key, {})
        attempts = decision.get("router_attempts", [])
        return decision if attempts and "attempt_number" not in attempts[-1] else {}

    @classmethod
    def _legacy_router_observation(
        cls, key: str, decision: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        attempts = decision["router_attempts"]
        if not attempts or "attempt_number" not in attempts[-1] or cls._bound_router_decision(
            key, decision,
        ):
            return None
        status = str(attempts[-1].get("status_code"))
        return UsageRequestDetail(
            request_id=key.removeprefix(ROUTER_OBSERVATION_PREFIX),
            correlation_id=None, trace_id=ROUTER_OBSERVATION_PREFIX + key,
            timestamp=decision["created_at"], unbound_router_observation=True,
            model_id=str(decision["selected_model_id"]), model_name=decision["selected_model_name"],
            organization_id="", organization_name="", department_id="", department_name="",
            project_id="", project_name="", agent_id="", agent_name="", user_id="", user_name="",
            request_source="", runtime="", provider="", workflow="", run_id="", turn_index=1,
            estimated=True, usage_available=False, cost_available=False, latency_ms=0,
            prompt_tokens=0, completion_tokens=0, total_tokens=0, cached_tokens=0, estimated_cost=0,
            status_code=int(status) if status.isascii() and status.isdigit() and len(status) == 3
            and 100 <= int(status) <= 599 else None,
            ingest_source="router_trace", error_message=None,
        ).model_dump()

    def observed_users(self) -> list[dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for record in sorted(self.usage_records, key=lambda item: item.ts):
            if record.user_id == "unattributed" or record.usage_domain != "apim":
                continue
            latest[record.user_id] = {
                "user_id": record.user_id,
                "user_ref": record.user,
                "department_id": record.department_id,
            }
        return list(latest.values())

    def application_owners(self) -> list[dict[str, Any]]:
        return list(self.application_owner_rows)

    def list_usage_anomalies(
        self, from_: datetime, to: datetime, filters: UsageFilters, limit: int
    ) -> list[dict[str, Any]]:
        records = self._usage_between(from_, to, filters)
        return evaluate_anomaly_rules(records, self.anomaly_rules, to, limit)

    @staticmethod
    def _anomaly_rule(
        id_: UUID,
        name: str,
        metric_name: str,
        threshold_mode: str,
        threshold_value: float,
        minimum_sample_size: int,
        severity: str,
        now: datetime,
    ) -> dict[str, Any]:
        return {
            "id": id_,
            "name": name,
            "description": "",
            "metric": metric_name,
            "threshold_mode": threshold_mode,
            "threshold_value": threshold_value,
            "minimum_sample_size": minimum_sample_size,
            "severity": severity,
            "scope_type": "global",
            "scope_id": None,
            "enabled": True,
            "created_at": now,
            "updated_at": now,
            "updated_by": "system",
        }

    def list_anomaly_rules(self) -> list[dict[str, Any]]:
        return sorted(self.anomaly_rules, key=lambda item: (item["created_at"], str(item["id"])))

    def create_anomaly_rule(self, values: Mapping[str, Any]) -> dict[str, Any]:
        now = datetime.now(UTC)
        rule = {"id": uuid4(), "created_at": now, "updated_at": now, **values}
        self.anomaly_rules.append(rule)
        return rule

    def update_anomaly_rule(
        self, rule_id: UUID, values: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        rule = next((item for item in self.anomaly_rules if item["id"] == rule_id), None)
        if rule is not None:
            rule.update(values, updated_at=datetime.now(UTC))
        return rule

    def delete_anomaly_rule(self, rule_id: UUID) -> bool:
        before = len(self.anomaly_rules)
        self.anomaly_rules = [item for item in self.anomaly_rules if item["id"] != rule_id]
        return len(self.anomaly_rules) < before

    @staticmethod
    def _provider(
        id_: UUID,
        name: str,
        provider_kind: str,
        now: datetime,
        auth_type: str = "none",
    ) -> dict[str, Any]:
        return {
            "id": id_,
            "name": name,
            "provider_kind": provider_kind,
            "endpoint_url": None,
            "auth_type": auth_type,
            "credential_ciphertext": None,
            "credential_hint": None,
            "enabled": True,
            "brand_key": (
                "github"
                if provider_kind == "github"
                else "anthropic"
                if provider_kind == "anthropic"
                else "microsoft_foundry"
                if provider_kind == "microsoft_foundry"
                else "generic"
            ),
            "config": {},
            "created_at": now,
            "updated_at": now,
        }

    @staticmethod
    def _runtime(
        id_: UUID,
        provider: dict[str, Any],
        name: str,
        runtime_kind: str,
        now: datetime,
        *,
        gateway: dict[str, Any] | None = None,
        enabled: bool = True,
        is_default: bool = False,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "id": id_,
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "gateway_profile_id": gateway["id"] if gateway else None,
            "gateway_name": gateway["name"] if gateway else None,
            "name": name,
            "runtime_kind": runtime_kind,
            "enabled": enabled,
            "is_default": is_default,
            "brand_key": provider.get("brand_key", "generic"),
            "config": config or {},
            "allowed_roles": ["owner", "admin", "member"],
            "health_status": "unknown",
            "health_message": None,
            "last_checked_at": None,
            "created_at": now,
            "updated_at": now,
        }

    @staticmethod
    def _model(
        id_: UUID,
        provider: dict[str, Any],
        runtime: dict[str, Any],
        model_key: str,
        display_name: str,
        now: datetime,
        *,
        enabled: bool = True,
        is_default: bool = False,
        capabilities: list[str] | None = None,
        context_window: int | None = 128000,
        input_cost_per_million: float | None = None,
        output_cost_per_million: float | None = None,
        cached_cost_per_million: float | None = None,
        cache_write_cost_per_million: float | None = None,
        allowed_roles: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "id": id_,
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "runtime_id": runtime["id"],
            "runtime_name": runtime["name"],
            "model_key": model_key,
            "display_name": display_name,
            "family_key": (
                "claude"
                if "claude" in f"{model_key} {display_name}".lower()
                else "copilot"
                if "copilot" in f"{model_key} {display_name}".lower()
                else "openai"
                if any(
                    value in f"{model_key} {display_name}".lower()
                    for value in ("gpt", "openai")
                )
                else "generic"
            ),
            "upstream_model_id": model_key,
            "assignment_required": False,
            "publication_id": None,
            "enabled": enabled,
            "is_default": is_default,
            "capabilities": capabilities or ["chat"],
            "context_window": context_window,
            "input_cost_per_million": input_cost_per_million,
            "output_cost_per_million": output_cost_per_million,
            "cached_cost_per_million": cached_cost_per_million,
            "cache_write_cost_per_million": cache_write_cost_per_million,
            "allowed_roles": allowed_roles or ["owner", "admin", "member"],
            "created_at": now,
            "updated_at": now,
        }

    def overview(self, timezone: str) -> dict[str, Any]:
        now = datetime(2026, 7, 17, 8, tzinfo=UTC)
        top = [
            ("release-regression-check", 824600, 29),
            ("pull-request-review", 612300, 21.6),
            ("support-triage", 387900, 13.7),
        ]
        return {
            "as_of": now,
            "timezone": timezone,
            "today": {
                "from": now - timedelta(hours=16),
                "to": now,
                "totals": metric(188420, 92380, 28600, 14420, 61),
                "comparison_percent": -8.4,
            },
            "month": {
                "from": datetime(2026, 6, 30, 16, tzinfo=UTC),
                "to": now,
                "totals": metric(2840630, 1324100, 411000, 265400, 927),
                "comparison_percent": 12.7,
            },
            "top_workflows": [
                {
                    "workflow": name,
                    "totals": metric(et, 100000, 30000, 25000, 100),
                    "share_percent": share,
                }
                for name, et, share in top
            ],
            "unattributed_percent": 7.8,
            "estimated_percent": 3.2,
        }

    def trends(
        self,
        from_: datetime,
        to: datetime,
        interval: str,
        group_by: str,
        timezone: str,
        filters: UsageFilters,
    ) -> dict[str, Any]:
        fields = {
            "organization": ("organization_id", "organization"),
            "department": ("department_id", "department"),
            "project": ("project_id", "project"),
            "agent": ("agent_id", "agent"),
            "user": ("user_id", "user"),
            "model": ("model_id", "model"),
            "runtime": ("runtime", "runtime"),
            "workflow": ("workflow", "workflow"),
            "team": ("team", "team"),
        }
        id_field, name_field = fields[group_by] if group_by != "none" else (None, None)
        grouped: dict[tuple[datetime, str, str], list[TokenUsageRecord]] = {}
        for record in self._usage_between(from_, to, filters):
            if interval == "hour":
                bucket = record.ts.replace(minute=0, second=0, microsecond=0)
            elif interval == "week":
                start = record.ts - timedelta(days=record.ts.weekday())
                bucket = start.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                bucket = record.ts.replace(hour=0, minute=0, second=0, microsecond=0)
            key = "all" if id_field is None else str(getattr(record, id_field))
            label = "all" if name_field is None else str(getattr(record, name_field))
            grouped.setdefault((bucket, key, label), []).append(record)
        points: list[dict[str, Any]] = []
        for (bucket, key, label), records in sorted(grouped.items()):
            points.append(
                {
                    "bucket_start": bucket,
                    "key": key,
                    "label": label,
                    "totals": {
                        "et": sum(record.et for record in records),
                        "total_tokens": sum(record.observed_total_tokens for record in records),
                        "input_tokens": sum(record.input_tokens for record in records),
                        "cached_tokens": sum(record.cached_tokens for record in records),
                        "cache_read_tokens": sum(
                            max(record.cached_tokens - record.cache_write_tokens, 0)
                            for record in records
                        ),
                        "cache_write_tokens": sum(
                            record.cache_write_tokens for record in records
                        ),
                        "output_tokens": sum(record.output_tokens for record in records),
                        "calls": len(records),
                        "estimated_cost": sum(record.observed_estimated_cost for record in records),
                        "p95_latency_ms": InMemoryRepository._percentile_cont(
                            [float(record.latency_ms) for record in records], 0.95
                        ),
                        "failed_calls": sum(
                            request_outcome(record.status_code, record.provider_outcome) == "failed"
                            for record in records
                        ),
                    },
                }
            )
        cache_dimension: str | None = None
        cache_values: tuple[str, ...] | None = None
        if group_by in CACHE_DIMENSION_FIELDS and cache_distribution_supported(
            group_by, filters
        ):
            cache_dimension = group_by
            cache_values = tuple(sorted({str(point["key"]) for point in points}))
        elif group_by == "none":
            scope = cache_scope_for_filters(filters)
            if scope is not None:
                cache_dimension, cache_values = scope
        if cache_dimension is not None:
            for point in points:
                bucket = point["bucket_start"]
                key = str(point["key"])
                assert isinstance(bucket, datetime)
                end = (
                    bucket + timedelta(hours=1)
                    if interval == "hour"
                    else bucket + timedelta(days=7 if interval == "week" else 1)
                )
                records = grouped[(bucket, key, str(point["label"]))]
                totals = point["totals"]
                assert isinstance(totals, dict)
                self._apply_metric_cache(
                    totals,
                    records,
                    bucket,
                    end,
                    cache_dimension,
                    (key,) if group_by != "none" else cache_values or (key,),
                )
        return {
            "from": from_,
            "to": to,
            "timezone": timezone,
            "interval": interval,
            "group_by": group_by,
            "points": points,
        }

    def _run(self, turns: int) -> dict[str, Any]:
        abnormal = turns > 10
        started = datetime(2026, 7, 17, 2 if not abnormal else 4, tzinfo=UTC)
        rows: list[dict[str, Any]] = []
        for index in range(turns):
            growth = 1 + index * 0.12 if abnormal else 1
            input_ = round((4100 if abnormal else 2200) * growth)
            cached = round(input_ * (0.18 if abnormal else 0.46))
            output = round((1200 if abnormal else 520) * growth)
            rows.append(
                {
                    "usage_id": f"usage-{turns}-{index + 1}",
                    "turn_index": index + 1,
                    "ts": started + timedelta(minutes=index * 2),
                    "model": "gpt-5.6-sol" if abnormal else "gpt-4.1-mini",
                    "input_tokens": input_,
                    "cached_tokens": cached,
                    "output_tokens": output,
                    "et": input_ + cached * 0.1 + output * 4,
                    "et_coeff_m": 1 if abnormal else 0.35,
                    "latency_ms": round((3300 if abnormal else 1450) * growth),
                    "status": "success",
                    "estimated": abnormal and index > 14,
                    "ingest_source": "eventhub",
                }
            )
        total_input = sum(int(row["input_tokens"]) for row in rows)
        total_cached = sum(int(row["cached_tokens"]) for row in rows)
        total_output = sum(int(row["output_tokens"]) for row in rows)
        return {
            "run_id": "run-foundry-loop-0717" if abnormal else "run-foundry-normal-0717",
            "started_at": started,
            "ended_at": rows[-1]["ts"],
            "team": "commerce-platform" if abnormal else "developer-experience",
            "user": "release-bot@turnstile.local" if abnormal else "operator@turnstile.local",
            "agent": "release-steward" if abnormal else "delivery-engineer",
            "workflow": "release-regression-check" if abnormal else "pull-request-review",
            "provider": "microsoft_foundry",
            "models": [rows[0]["model"]],
            "turn_count": turns,
            "totals": metric(
                sum(float(row["et"]) for row in rows),
                total_input,
                total_cached,
                total_output,
                turns,
            ),
            "latency_ms": sum(int(row["latency_ms"]) for row in rows),
            "estimated": any(bool(row["estimated"]) for row in rows),
            "turns": rows,
        }

    def list_runs(self, from_: datetime, to: datetime, limit: int) -> list[dict[str, Any]]:
        del from_, to
        return [self._run(4), self._run(18)][:limit]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return next(
            (
                run
                for run in self.list_runs(
                    datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC), 2
                )
                if run["run_id"] == run_id
            ),
            None,
        )

    def list_findings(self, from_: datetime, to: datetime, limit: int) -> list[dict[str, Any]]:
        del from_, to
        return self.findings[:limit]

    def update_finding(self, finding_id: UUID, update: AuditFindingUpdate) -> dict[str, Any] | None:
        finding = next((item for item in self.findings if item["id"] == finding_id), None)
        if finding is not None:
            finding.update(
                status=update.status.value,
                assignee=update.assignee,
                resolution_note=update.resolution_note,
                updated_at=datetime.now(UTC),
            )
        return finding

    def _optimization(self, id_: UUID, workflow: str, label: str, change: float) -> dict[str, Any]:
        now = datetime(2026, 7, 12, 8, tzinfo=UTC)
        return {
            "id": id_,
            "created_at": now,
            "workflow": workflow,
            "occurred_at": now - timedelta(days=2),
            "label": label,
            "notes": "从 28 个工具缩减为任务相关的 9 个",
            "comparison": {
                "window_days": 7,
                "before": metric(622400, 390000, 90000, 55850, 310),
                "after": metric(236500, 151000, 62000, 19825, 294),
                "et_change_percent": change,
                "token_change_percent": -59.4,
            },
        }

    def list_optimizations(self, limit: int) -> list[dict[str, Any]]:
        return self.optimizations[:limit]

    def create_optimization(self, create: OptimizationEventCreate) -> dict[str, Any]:
        item = self._optimization(uuid4(), create.workflow, create.label, -41.2)
        item["notes"] = create.notes
        item["occurred_at"] = create.occurred_at
        item["comparison"]["window_days"] = create.comparison_window_days
        self.optimizations.insert(0, item)
        return item
