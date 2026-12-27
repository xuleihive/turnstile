ALTER TABLE budget_reservation_admission ADD COLUMN stream_binding JSONB
    CHECK (stream_binding IS NULL OR (
        jsonb_typeof(stream_binding) = 'object'
        AND (stream_binding->>'usage_id' || ':' || to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM'))
            IS NOT DISTINCT FROM correlation_id
        AND stream_binding->>'operation_id' IS NOT DISTINCT FROM 'responses'
    ));

CREATE INDEX budget_stream_admission_usage_id
    ON budget_reservation_admission ((stream_binding->>'usage_id')) WHERE stream_binding IS NOT NULL;

ALTER TABLE budget_reservation_finalization ADD COLUMN stream_binding JSONB;

ALTER TABLE budget_reservation_finalization
    DROP CONSTRAINT budget_reservation_finalization_finalization_kind_check,
    DROP CONSTRAINT budget_reservation_finalization_source_check,
    DROP CONSTRAINT budget_reservation_finalization_check1,
    ADD CONSTRAINT budget_reservation_finalization_evidence_check CHECK (
        (stream_binding IS NULL AND (
            (finalization_kind = 'exact_usage' AND source = 'apim_gateway_llm_log'
                AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL
                AND total_tokens = input_tokens + output_tokens)
            OR (finalization_kind = 'terminal_zero' AND source = 'apim_gateway_log'
                AND input_tokens IS NOT NULL AND input_tokens = 0
                AND output_tokens IS NOT NULL AND output_tokens = 0 AND total_tokens = 0
                AND status_code IS NOT NULL AND status_code >= 400)
            OR (finalization_kind = 'unverified_upper_bound' AND source = 'reservation_timeout'
                AND input_tokens IS NULL AND output_tokens IS NULL AND status_code IS NULL
                AND total_tokens = reservation_tokens)
        ))
        OR (stream_binding IS NOT NULL AND jsonb_typeof(stream_binding) = 'object'
            AND finalization_kind = 'verified_stream_total'
            AND source IN ('observer_stream', 'verified_json_response')
            AND input_tokens IS NULL AND output_tokens IS NULL
            AND stream_binding->>'usage_id' IS NOT DISTINCT FROM correlation_id)
    );

CREATE UNIQUE INDEX budget_verified_stream_reservation_key
    ON budget_reservation_finalization (scope_type, scope_id, period_start, correlation_id)
    WHERE stream_binding IS NOT NULL;

CREATE OR REPLACE VIEW budget_reservation_finalization_effective AS
WITH candidates AS (
    SELECT id, scope_type, scope_id, period_start, correlation_id,
        reservation_created_at, reservation_tokens, evidence_at,
        status_code, input_tokens, output_tokens, total_tokens,
        finalization_kind, source, finalized_at
    FROM budget_reservation_finalization WHERE stream_binding IS NULL
    UNION ALL
    SELECT 0::BIGINT AS id, 'application'::TEXT AS scope_type,
        recovery.application_id::TEXT AS scope_id,
        recovery.period_start, recovery.correlation_id,
        recovery.occurred_at AS reservation_created_at,
        recovery.total_tokens AS reservation_tokens,
        recovery.evidence_at, recovery.status_code,
        recovery.input_tokens, recovery.output_tokens, recovery.total_tokens,
        recovery.recovery_kind AS finalization_kind, recovery.source, recovery.recovered_at
    FROM gateway_application_usage_recovery recovery
)
SELECT DISTINCT ON (scope_type, scope_id, correlation_id)
    scope_type, scope_id, period_start, correlation_id,
    reservation_created_at, reservation_tokens, evidence_at,
    status_code, input_tokens, output_tokens, total_tokens,
    finalization_kind, source, finalized_at
FROM candidates
ORDER BY scope_type, scope_id, correlation_id,
    CASE finalization_kind WHEN 'exact_usage' THEN 3 WHEN 'terminal_zero' THEN 2 ELSE 1 END DESC,
    evidence_at DESC, id DESC;

CREATE VIEW budget_bound_stream_admission AS
SELECT scope_type, scope_id, usage_id, created_at, stream_binding
FROM (
    SELECT admission.scope_type, admission.scope_id, usage.id AS usage_id,
           admission.created_at, admission.stream_binding,
           count(*) OVER (PARTITION BY admission.scope_type, admission.scope_id, usage.id) AS bindings
    FROM budget_reservation_admission admission
    JOIN token_usage usage ON usage.id = admission.stream_binding->>'usage_id'
      AND usage.correlation_id = admission.stream_binding->>'correlation_id'
      AND usage.usage_domain = 'apim'
    JOIN token_usage_gateway_attribution gateway ON gateway.usage_id = usage.id
      AND gateway.apim_target_id::text = admission.stream_binding->>'gateway_profile_id'
      AND gateway.native_gateway_id = admission.stream_binding->>'native_gateway_id'
      AND lower(gateway.apim_service_id) = lower(admission.stream_binding->>'service_id')
      AND gateway.attribution_source IN ('eventhub', 'observer')
    JOIN apim_target_metadata target ON target.gateway_profile_id = gateway.apim_target_id
      AND lower(target.api_id) = lower(admission.stream_binding->>'api_id')
      AND lower(gateway.apim_service_id) IN (lower(target.arm_resource_id), lower(target.service_name))
    WHERE COALESCE(usage.stream_started_at, usage.ts) BETWEEN
          (admission.stream_binding->>'started_at')::timestamptz - interval '1 minute'
      AND (admission.stream_binding->>'started_at')::timestamptz + interval '20 minutes'
      AND ((admission.scope_type = 'person' AND usage.user_id = admission.scope_id)
        OR (admission.scope_type = 'application' AND EXISTS (
          SELECT 1 FROM token_usage_application_attribution attribution
          WHERE attribution.usage_id = usage.id AND attribution.application_id::text = admission.scope_id
        )))
) bound
WHERE bindings = 1;

CREATE OR REPLACE VIEW budget_usage_evidence AS
SELECT scope.scope_type, scope.scope_id, usage.id AS usage_id, usage.correlation_id,
       COALESCE(attempt.id::text, bound.usage_id, usage.correlation_id) AS request_key,
       attempt.id AS attempt_id,
       COALESCE(bound.created_at, attempt.created_at, admission.created_at,
                recovery.reservation_created_at, usage.ts) AS admitted_at,
       COALESCE(date_trunc('month', bound.created_at AT TIME ZONE 'UTC')::date,
           attempt.period_start, date_trunc('month', COALESCE(
               admission.created_at, recovery.reservation_created_at, usage.ts
           ) AT TIME ZONE 'UTC')::date) AS period_start,
       usage.ts, usage.organization_id, usage.department_id,
       (usage.input_tokens + usage.cached_tokens + usage.output_tokens)::BIGINT AS total_tokens,
       CASE WHEN usage.reconciled_at IS NOT NULL AND usage.ingest_error = 'stream_cache_usage_unavailable'
         THEN usage.input_tokens + usage.output_tokens
         ELSE usage.input_tokens + usage.cached_tokens + usage.output_tokens
       END::BIGINT AS measured_total_tokens,
       CASE WHEN usage.input_tokens >= 0 AND usage.cached_tokens >= 0 AND usage.output_tokens >= 0
                  AND usage.cache_write_tokens BETWEEN 0 AND usage.cached_tokens
                  AND length(btrim(usage.correlation_id)) > 0
            THEN CASE
                WHEN NOT usage.estimated AND usage.ingest_error IS NULL
                    AND (usage.provider_outcome IS NULL OR usage.verified_stream_total IS NOT NULL) THEN 3
                WHEN usage.provider_outcome IS NULL AND usage.reconciled_at IS NOT NULL
                    AND usage.ingest_error = 'stream_cache_usage_unavailable' THEN 1
            END
       END AS evidence_rank,
       COALESCE(usage.reconciled_at, identity.first_received_at, usage.ts) AS received_at
FROM token_usage usage
LEFT JOIN token_usage_application_attribution attribution ON attribution.usage_id = usage.id
LEFT JOIN billable_request_attempt system_attempt ON system_attempt.id::text = usage.request_id
 AND system_attempt.scope_type = 'system' AND system_attempt.correlation_id = usage.correlation_id
 AND system_attempt.model_id = usage.model_id AND usage.request_source = 'gateway-publication-probe'
CROSS JOIN LATERAL (VALUES ('person'::text, usage.user_id),
    ('application'::text, attribution.application_id::text), ('system'::text, system_attempt.scope_id)
) scope(scope_type, scope_id)
LEFT JOIN budget_bound_stream_admission bound ON bound.usage_id = usage.id
 AND bound.scope_type = scope.scope_type AND bound.scope_id = scope.scope_id
LEFT JOIN billable_request_attempt attempt ON attempt.id::text = usage.request_id
 AND attempt.scope_type = scope.scope_type AND attempt.scope_id = scope.scope_id
 AND attempt.correlation_id = usage.correlation_id AND attempt.model_id = usage.model_id
LEFT JOIN budget_reservation_admission admission ON admission.scope_type = scope.scope_type
 AND admission.scope_id = scope.scope_id AND admission.stream_binding IS NULL
 AND admission.correlation_id = COALESCE(attempt.id::text, usage.correlation_id)
LEFT JOIN budget_reservation_finalization_effective recovery ON recovery.scope_type = scope.scope_type
 AND recovery.scope_id = scope.scope_id
 AND recovery.correlation_id = COALESCE(attempt.id::text, usage.correlation_id)
LEFT JOIN apim_usage_identity identity ON identity.correlation_id = usage.correlation_id
WHERE usage.usage_domain = 'apim' AND scope.scope_id IS NOT NULL;

CREATE OR REPLACE VIEW budget_scope_usage AS
SELECT scope.scope_type, scope.scope_id, usage.correlation_id, usage.ts AS occurred_at,
    usage.input_tokens, usage.cached_tokens, usage.cache_write_tokens, usage.output_tokens,
    (usage.input_tokens + usage.cached_tokens + usage.output_tokens)::BIGINT AS total_tokens,
    usage.status_code, usage.estimated_cost, FALSE AS recovered, usage.et, usage.latency_ms
FROM token_usage usage
LEFT JOIN token_usage_application_attribution attribution ON attribution.usage_id = usage.id
CROSS JOIN LATERAL (
    VALUES ('person'::TEXT, usage.user_id), ('application'::TEXT, attribution.application_id::TEXT)
) scope(scope_type, scope_id)
WHERE usage.usage_domain = 'apim' AND scope.scope_id IS NOT NULL
AND (usage.provider_outcome IS NULL OR NOT usage.estimated AND usage.verified_stream_total IS NOT NULL)
AND NOT EXISTS (
    SELECT 1 FROM budget_reservation_recovery recovery
    WHERE recovery.scope_type = scope.scope_type AND recovery.scope_id = scope.scope_id
        AND recovery.correlation_id = usage.correlation_id
)
UNION ALL
SELECT recovery.scope_type, recovery.scope_id, recovery.correlation_id,
    recovery.reservation_created_at, recovery.input_tokens, 0::BIGINT, 0::BIGINT,
    recovery.output_tokens, recovery.total_tokens, COALESCE(recovery.status_code, 0),
    0::NUMERIC, TRUE, 0::DOUBLE PRECISION, NULL::INTEGER
FROM budget_reservation_recovery recovery;

CREATE OR REPLACE FUNCTION settled_budget_reservations(
    requested_scope_type TEXT, requested_scope_id TEXT, wanted TEXT[]
) RETURNS TABLE(correlation_id TEXT) LANGUAGE sql STABLE AS $$
SELECT DISTINCT evidence.correlation_id FROM budget_usage_evidence evidence
JOIN token_usage usage ON usage.id = evidence.usage_id
WHERE evidence.scope_type = requested_scope_type AND evidence.scope_id = requested_scope_id
  AND evidence.correlation_id = ANY(wanted) AND NOT strict_budget_evidence(evidence.admitted_at)
  AND (evidence.evidence_rank = 3 OR (usage.provider_outcome IS NULL AND (
       NOT usage.estimated OR usage.status_code >= 400
       OR (usage.reconciled_at IS NOT NULL AND usage.ingest_error = 'stream_cache_usage_unavailable')
  )))
UNION
SELECT evidence.correlation_id FROM budget_reservation_finalization_effective evidence
WHERE evidence.scope_type = requested_scope_type AND evidence.scope_id = requested_scope_id
  AND evidence.correlation_id = ANY(wanted) AND evidence.finalization_kind <> 'unverified_upper_bound'
  AND NOT strict_budget_evidence(evidence.reservation_created_at)
UNION
SELECT chosen.request_key FROM budget_evidence_selected chosen
WHERE chosen.scope_type = requested_scope_type AND chosen.scope_id = requested_scope_id
  AND chosen.request_key = ANY(wanted)
UNION
SELECT candidate.correlation_id FROM budget_evidence_candidates candidate
JOIN budget_evidence_selected chosen USING (scope_type, scope_id, request_key)
WHERE candidate.scope_type = requested_scope_type AND candidate.scope_id = requested_scope_id
  AND candidate.correlation_id = ANY(wanted);
$$;

CREATE VIEW budget_verified_stream_projection AS
SELECT proof.scope_type, proof.scope_id, proof.period_start, proof.reservation_created_at,
       proof.stream_binding->>'partition_key' AS partition_key,
       proof.stream_binding->>'row_key' AS row_key,
       proof.correlation_id AS usage_id,
       proof.total_tokens,
       usage.usd_cost,
       usage.id IS NOT NULL AS has_usage,
       usage.organization_id, usage.department_id,
       CASE WHEN usage.id IS NOT NULL AND NOT usage.estimated
                 AND (usage.provider_outcome IS NULL OR usage.verified_stream_total IS NOT NULL)
                THEN 0
            WHEN selected.evidence_rank >= 2 THEN 0
            ELSE proof.total_tokens - COALESCE(selected.total_tokens, ordinary.total_tokens, 0)
       END::BIGINT AS additional_tokens
FROM budget_reservation_finalization proof
LEFT JOIN token_usage usage ON usage.id = proof.correlation_id AND usage.usage_domain = 'apim'
    AND ((proof.scope_type = 'person' AND usage.user_id = proof.scope_id)
      OR (proof.scope_type = 'application' AND EXISTS (
        SELECT 1 FROM token_usage_application_attribution attribution
        WHERE attribution.usage_id = usage.id AND attribution.application_id::TEXT = proof.scope_id
      )))
LEFT JOIN LATERAL (
    SELECT SUM(item.total_tokens) AS total_tokens FROM budget_legacy_usage item
    WHERE item.scope_type = proof.scope_type AND item.scope_id = proof.scope_id
      AND item.correlation_id = usage.correlation_id AND item.occurred_at = usage.ts
) ordinary ON TRUE
LEFT JOIN LATERAL (
    SELECT item.evidence_rank, item.total_tokens FROM budget_evidence_selected item
    WHERE item.scope_type = proof.scope_type AND item.scope_id = proof.scope_id
      AND item.period_start = proof.period_start AND item.usage_id = proof.correlation_id
    ORDER BY item.evidence_rank DESC, item.received_at, item.evidence_key LIMIT 1
) selected ON TRUE
WHERE proof.stream_binding IS NOT NULL;

CREATE OR REPLACE FUNCTION budget_scope_confirmed_tokens(
    requested_scope_type TEXT, requested_scope_id TEXT,
    requested_period_start DATE, requested_period_end DATE
) RETURNS BIGINT LANGUAGE sql STABLE AS $$
SELECT COALESCE((SELECT SUM(total_tokens) FROM budget_legacy_usage
    WHERE scope_type = requested_scope_type AND scope_id = requested_scope_id
      AND occurred_at >= requested_period_start::timestamp AT TIME ZONE 'UTC'
      AND occurred_at < requested_period_end::timestamp AT TIME ZONE 'UTC'), 0)::BIGINT
  + COALESCE((SELECT SUM(effective_tokens) FROM billable_request_effective_v1
    WHERE scope_type = requested_scope_type AND scope_id = requested_scope_id
      AND period_start >= requested_period_start AND period_start < requested_period_end
      AND effective_state = 'exact' AND NOT strict_budget_evidence(created_at)), 0)::BIGINT
  + COALESCE((SELECT SUM(total_tokens) FROM budget_evidence_selected
    WHERE scope_type = requested_scope_type AND scope_id = requested_scope_id
      AND period_start >= requested_period_start AND period_start < requested_period_end), 0)::BIGINT
  + COALESCE((SELECT SUM(additional_tokens) FROM budget_verified_stream_projection
    WHERE scope_type = requested_scope_type AND scope_id = requested_scope_id
      AND period_start >= requested_period_start AND period_start < requested_period_end), 0)::BIGINT;
$$;

CREATE OR REPLACE FUNCTION budget_scope_confirmed_usd(kind TEXT, identity TEXT, month DATE)
RETURNS NUMERIC(30,14) LANGUAGE sql STABLE AS $$
WITH measured AS (
    SELECT usage.*, budget_usage_usd_cost(
        usage.usd_cost, usage.estimated, usage.input_tokens, usage.cached_tokens,
        usage.cache_write_tokens, usage.output_tokens, usage.input_price_per_million,
        usage.cached_price_per_million, usage.cache_write_price_per_million,
        usage.output_price_per_million
    ) AS cost
    FROM token_usage usage
    WHERE usage.usage_domain = 'apim'
      AND usage.ts >= month::timestamp AT TIME ZONE 'UTC'
      AND usage.ts < (month + interval '1 month')::timestamp AT TIME ZONE 'UTC'
      AND ((kind = 'person' AND usage.user_id = identity) OR
           (kind = 'application' AND EXISTS (
             SELECT 1 FROM token_usage_application_attribution attribution
             WHERE attribution.usage_id = usage.id AND attribution.application_id::text = identity
           )))
), booked AS (
    SELECT * FROM budget_stream_accounting
    WHERE scope_type = kind AND scope_id = identity AND period_start = month
), priced AS (
    SELECT cost FROM measured WHERE NOT EXISTS (
        SELECT 1 FROM booked WHERE booked.usage_id = measured.id
    )
    UNION ALL
    SELECT COALESCE(booked.actual_usd, measured.cost)
    FROM booked LEFT JOIN measured ON measured.id = booked.usage_id AND NOT measured.estimated
      AND (measured.input_tokens, measured.cached_tokens, measured.cache_write_tokens, measured.output_tokens)
        = ((booked.stream_completion->>'input_tokens')::bigint,
           (booked.stream_completion->>'cached_tokens')::bigint,
           (booked.stream_completion->>'cache_write_tokens')::bigint,
           (booked.stream_completion->>'output_tokens')::bigint)
    WHERE NOT booked.deferred
    UNION ALL
    SELECT NULL::NUMERIC FROM budget_verified_stream_projection
    WHERE scope_type = kind AND scope_id = identity AND period_start = month AND NOT has_usage
)
SELECT CASE WHEN count(*) FILTER (WHERE cost IS NULL) > 0 THEN NULL
    ELSE COALESCE(sum(cost), 0)::NUMERIC(30,14) END FROM priced;
$$;
