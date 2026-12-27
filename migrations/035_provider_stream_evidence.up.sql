ALTER TABLE token_usage
    ADD COLUMN provider_outcome TEXT CHECK (
        provider_outcome IN ('unknown', 'completed', 'incomplete', 'failed', 'interrupted')
    ),
    ADD COLUMN provider_error_code TEXT CHECK (
        provider_error_code IS NULL OR (provider_outcome IS NOT DISTINCT FROM 'failed'
            AND provider_error_code ~ '^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$')
    ),
    ADD COLUMN stream_started_at TIMESTAMPTZ,
    ADD COLUMN verified_stream_total BIGINT CHECK (
        verified_stream_total BETWEEN 0 AND 9007199254740991
    ),
    ADD COLUMN stream_evidence_updated_at TIMESTAMPTZ,
    ADD COLUMN router_trace_pending BOOLEAN NOT NULL DEFAULT FALSE;

DROP TRIGGER token_usage_apim_identity ON token_usage;
CREATE TRIGGER token_usage_apim_identity
BEFORE INSERT ON token_usage FOR EACH ROW
WHEN (NEW.stream_started_at IS NULL OR NEW.id !~ '^turnstile-v2-[0-9a-f]{64}$')
EXECUTE FUNCTION guard_apim_usage_identity();
CREATE TRIGGER token_usage_apim_identity_update
BEFORE UPDATE ON token_usage FOR EACH ROW EXECUTE FUNCTION guard_apim_usage_identity();

ALTER TABLE budget_execution_attempt
    ADD COLUMN deferred_stream_accounting_at TIMESTAMPTZ,
    ADD COLUMN stream_coordinated BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE budget_execution_evidence ADD COLUMN stream_completion JSONB;

CREATE VIEW budget_stream_accounting AS
SELECT execution.scope_type, execution.scope_id, execution.period_start,
       execution.epoch, execution.usage_id, task.total_tokens, task.actual_usd,
       evidence.stream_completion, execution.deferred_stream_accounting_at IS NOT NULL AS deferred
FROM budget_execution_attempt execution
LEFT JOIN budget_settlement_task task USING (scope_type, scope_id, period_start, attempt_key)
LEFT JOIN budget_execution_evidence evidence ON evidence.id = task.selected_evidence_id
WHERE execution.stream_coordinated
  AND (execution.deferred_stream_accounting_at IS NOT NULL
       OR (task.evidence_rank = 3 AND task.applied_revision = task.revision
           AND evidence.stream_completion IS NOT NULL));

CREATE OR REPLACE FUNCTION budget_execution_ack_matches(
    execution budget_execution_attempt, acknowledgement billable_request_attempt
) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
    SELECT NOT (execution).stream_coordinated
        AND (acknowledgement).state = 'exact' AND (acknowledgement).actual_tokens IS NOT NULL
        AND (execution).model_id = (acknowledgement).model_id
        AND (execution).correlation_id = (acknowledgement).correlation_id
        AND (execution).caller_request_id = (acknowledgement).id::text
        AND (execution).gateway_profile_id::text = (acknowledgement).evidence->>'gateway_profile_id'
        AND (execution).native_gateway_id = (acknowledgement).evidence->>'native_gateway_id'
        AND (((execution).scope_type = (acknowledgement).scope_type
              AND (execution).scope_id = (acknowledgement).scope_id)
            OR ((acknowledgement).evidence->>'admission_authority' = 'apim_execution' AND EXISTS (
                SELECT 1 FROM budget_execution_dispatch dispatch
                JOIN budget_execution_attempt anchor ON anchor.dispatch_id = dispatch.id
                WHERE dispatch.id = (execution).dispatch_id
                    AND dispatch.caller_request_id = (execution).caller_request_id
                    AND anchor.scope_type = (acknowledgement).scope_type
                    AND anchor.scope_id = (acknowledgement).scope_id
                    AND anchor.period_start = (execution).period_start
                    AND anchor.admitted_at = (execution).admitted_at
                    AND anchor.model_id = (execution).model_id
                    AND anchor.caller_request_id = (execution).caller_request_id
                    AND anchor.gateway_profile_id = (execution).gateway_profile_id
                    AND anchor.native_gateway_id = (execution).native_gateway_id
                    AND anchor.correlation_id = (execution).correlation_id
                    AND dispatch.receipts @> jsonb_build_array(jsonb_build_object(
                        'identity', (execution).identity, 'epoch', (execution).epoch::text,
                        'reserved_tokens', (execution).reserved_tokens))
                    AND dispatch.receipts @> jsonb_build_array(jsonb_build_object(
                        'identity', anchor.identity, 'epoch', anchor.epoch::text,
                        'reserved_tokens', anchor.reserved_tokens))
            )));
$$;

CREATE INDEX token_usage_stream_reconciliation_idx
    ON token_usage (stream_started_at)
    WHERE stream_started_at IS NOT NULL AND (provider_outcome = 'unknown' OR estimated);

CREATE OR REPLACE VIEW invocation_request_trace AS
SELECT usage.id, usage.request_id, usage.correlation_id, usage.ts,
    usage.organization_id, usage.organization, usage.department_id, usage.department,
    usage.project_id, usage.project, usage.agent_id, usage.agent,
    usage.user_id, usage.user_ref, usage.model_id, usage.model, usage.request_source,
    usage.runtime, usage.provider, usage.workflow, usage.run_id, usage.turn_index,
    usage.input_tokens, usage.cached_tokens, usage.cache_write_tokens, usage.output_tokens,
    COALESCE((attempt.completion->>'latency_ms')::BIGINT, usage.latency_ms) AS latency_ms,
    COALESCE((attempt.completion->>'status_code')::INTEGER, usage.status_code) AS status_code,
    usage.estimated_cost, usage.input_price_per_million, usage.cached_price_per_million,
    usage.cache_write_price_per_million, usage.output_price_per_million,
    usage.price_context_tier, usage.price_context_snapshot,
    CASE WHEN attempt.completion->>'outcome' = 'failed'
        THEN 'Platform invocation ' || (attempt.completion->>'failure_kind')
        ELSE usage.error_message END AS error_message,
    usage.estimated, usage.ingest_source, usage.ingest_error, usage.reconciled_at,
    usage.budget_admission, usage.model_admission, usage.usage_domain,
    gateway.apim_target_id, gateway.gateway_deployment_id, gateway.native_gateway_id,
    COALESCE('platform:' || attempt.request_id, usage.id) AS trace_id,
    (NOT usage.estimated OR usage.verified_stream_total IS NOT NULL
        OR (usage.provider_outcome IS NULL
            AND usage.input_tokens + usage.cached_tokens + usage.output_tokens > 0))
        AS usage_available,
    CASE WHEN attempt.request_id IS NOT NULL
        THEN COALESCE(attempt.completion->>'outcome', 'dispatched') END AS platform_outcome,
    usage.status_code AS gateway_status_code,
    attempt.completion->>'upstream_request_id' AS upstream_request_id,
    gateway.native_instance_id, gateway.is_managed, gateway.apim_region, gateway.api_revision,
    usage.provider_outcome, usage.provider_error_code, usage.verified_stream_total,
    usage.stream_started_at, usage.stream_evidence_updated_at, usage.router_trace_pending
FROM token_usage usage
LEFT JOIN token_usage_gateway_attribution gateway ON gateway.usage_id = usage.id
LEFT JOIN platform_invocation_usage_match matched ON matched.usage_id = usage.id
LEFT JOIN platform_invocation_attempt attempt ON attempt.request_id = matched.request_id
UNION ALL
SELECT 'platform:' || attempt.request_id, attempt.request_id,
    attempt.completion->>'gateway_correlation_id', attempt.started_at,
    attempt.snapshot->'metadata'->>'organization_id', attempt.snapshot->'metadata'->>'organization',
    attempt.snapshot->'metadata'->>'department_id', attempt.snapshot->'metadata'->>'department',
    attempt.snapshot->'metadata'->>'project_id', attempt.snapshot->'metadata'->>'project',
    attempt.snapshot->'metadata'->>'agent_id', attempt.snapshot->'metadata'->>'agent',
    attempt.snapshot->'metadata'->>'user_id', attempt.snapshot->'metadata'->>'user',
    attempt.snapshot->'metadata'->>'model_id', attempt.snapshot->'metadata'->>'model_name',
    attempt.snapshot->'metadata'->>'request_source', attempt.snapshot->>'runtime_name',
    attempt.snapshot->>'provider_name', attempt.snapshot->'metadata'->>'workflow',
    attempt.snapshot->'metadata'->>'run_id', (attempt.snapshot->'metadata'->>'turn_index')::integer,
    0::BIGINT, 0::BIGINT, 0::BIGINT, 0::BIGINT,
    COALESCE((attempt.completion->>'latency_ms')::BIGINT, 0),
    (attempt.completion->>'status_code')::INTEGER,
    0::NUMERIC, NULL::NUMERIC, NULL::NUMERIC, NULL::NUMERIC, NULL::NUMERIC,
    NULL::TEXT, NULL::JSONB,
    CASE WHEN attempt.completion->>'outcome' = 'failed'
        THEN 'Platform invocation ' || (attempt.completion->>'failure_kind') END,
    TRUE, 'platform', 'platform_usage_unavailable', NULL::TIMESTAMPTZ,
    NULL::TEXT, NULL::TEXT, 'apim',
    (attempt.snapshot->>'apim_target_id')::UUID,
    (attempt.snapshot->>'gateway_deployment_id')::UUID,
    attempt.snapshot->>'native_gateway_id',
    'platform:' || attempt.request_id, FALSE,
    COALESCE(attempt.completion->>'outcome', 'dispatched'), NULL::INTEGER,
    attempt.completion->>'upstream_request_id', NULL::TEXT,
    CASE WHEN attempt.snapshot->>'native_gateway_id' IS NOT NULL
        THEN attempt.snapshot->>'native_gateway_id' = 'managed' END,
    NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::BIGINT,
    NULL::TIMESTAMPTZ, NULL::TIMESTAMPTZ, FALSE
FROM platform_invocation_attempt attempt
WHERE NOT EXISTS (
    SELECT 1 FROM platform_invocation_usage_match matched
    WHERE matched.request_id = attempt.request_id
)
UNION ALL
-- Legacy Table sidecars have their own identity and no attributable usage.
SELECT 'router-observation#' || router.request_id,
    CASE WHEN starts_with(router.request_id, 'router-observation#')
        THEN substr(router.request_id, length('router-observation#') + 1)
        ELSE router.request_id END,
    NULL::TEXT, router.created_at,
    '', '', '', '', '', '', '', '', '', '',
    router.selected_model_id::TEXT, router.selected_model_name, '', '', '', '', '', 1,
    0::BIGINT, 0::BIGINT, 0::BIGINT, 0::BIGINT, 0::BIGINT,
    CASE WHEN router.attempts->-1->>'status_code' ~ '^[1-5][0-9]{2}$'
        THEN (router.attempts->-1->>'status_code')::INTEGER END,
    0::NUMERIC, NULL::NUMERIC, NULL::NUMERIC, NULL::NUMERIC, NULL::NUMERIC,
    NULL::TEXT, NULL::JSONB, NULL::TEXT, TRUE, 'router_trace', NULL::TEXT, NULL::TIMESTAMPTZ,
    NULL::TEXT, NULL::TEXT, 'apim', NULL::UUID, NULL::UUID, NULL::TEXT,
    'router-observation#' || router.request_id, FALSE,
    NULL::TEXT, NULL::INTEGER, NULL::TEXT, NULL::TEXT, NULL::BOOLEAN, NULL::TEXT, NULL::TEXT,
    NULL::TEXT, NULL::TEXT, NULL::BIGINT, NULL::TIMESTAMPTZ, NULL::TIMESTAMPTZ, FALSE
FROM model_router_invocation router
WHERE router.attempts->-1 ? 'attempt_number'
    AND NOT COALESCE(starts_with(router.attempts->-1->>'usage_id', 'turnstile-v2-')
        AND router.request_id IN (router.attempts->-1->>'usage_id',
            'router-bound#' || (router.attempts->-1->>'usage_id')), FALSE);
