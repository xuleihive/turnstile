-- Owner grants are append-only. The most recent grant applies to one scope and UTC
-- month. A zero cap revokes it. Replacing a grant never resets the amount released.
CREATE TABLE budget_stream_recovery_approval (
    revision BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id UUID NOT NULL UNIQUE,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    period_start DATE NOT NULL,
    epoch UUID NOT NULL,
    admitted_from TIMESTAMPTZ NOT NULL,
    max_tokens BIGINT NOT NULL CHECK (max_tokens >= 0),
    actor TEXT NOT NULL CHECK (length(btrim(actor)) BETWEEN 1 AND 255),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    accepts_late_usage BOOLEAN NOT NULL CHECK (accepts_late_usage),
    CHECK (date_trunc('month', admitted_from AT TIME ZONE 'UTC')::date = period_start),
    FOREIGN KEY (scope_type, scope_id, period_start, epoch)
        REFERENCES budget_execution_scope(scope_type, scope_id, period_start, epoch)
);
CREATE TRIGGER budget_stream_recovery_approval_immutable
BEFORE UPDATE OR DELETE ON budget_stream_recovery_approval
FOR EACH ROW EXECUTE FUNCTION reject_budget_reservation_finalization_mutation();

ALTER TABLE budget_execution_resolution
    ADD COLUMN recovery_id UUID REFERENCES budget_stream_recovery_approval(id);

CREATE VIEW budget_stream_recovery_candidate AS
WITH latest AS (
    SELECT DISTINCT ON (scope_type, scope_id, period_start, epoch) *
    FROM budget_stream_recovery_approval
    ORDER BY scope_type, scope_id, period_start, epoch, revision DESC
), remaining AS MATERIALIZED (
    SELECT g.*, g.max_tokens - COALESCE((
        SELECT sum((r.document #>> '{receipt,reserved_tokens}')::bigint)
        FROM budget_execution_resolution r
        WHERE (r.scope_type, r.scope_id, r.period_start) = (g.scope_type, g.scope_id, g.period_start)
          AND r.recovery_id IS NOT NULL
    ), 0) AS available
    FROM latest g WHERE g.max_tokens > 0
)
SELECT g.id AS recovery_id, g.actor, e.scope_type, e.scope_id, e.period_start,
       e.attempt_key, e.identity, e.epoch, e.reserved_tokens, e.completion_checked_at,
       e.admitted_at, e.dispatch_id, u.provider_outcome, u.provider_error_code, u.status_code
FROM remaining g
JOIN budget_execution_scope s USING (scope_type, scope_id, period_start, epoch)
JOIN budget_execution_attempt e USING (scope_type, scope_id, period_start, epoch)
JOIN token_usage u ON u.id = e.usage_id
JOIN token_usage_gateway_attribution a ON a.usage_id = u.id
    AND a.apim_target_id = e.gateway_profile_id AND a.native_gateway_id = e.native_gateway_id
WHERE s.state = 'active' AND s.budget_mode = 'tokens' AND e.budget_mode = 'tokens'
  AND e.admitted_at >= g.admitted_from AND e.admitted_at <= now() - interval '1 hour'
  AND e.reserved_tokens <= g.available AND NOT e.usage_complete
  AND e.deferred_stream_accounting_at IS NULL
  AND u.usage_domain = 'apim' AND u.correlation_id = e.correlation_id AND u.model_id = e.model_id
  AND u.estimated AND u.verified_stream_total IS NULL AND u.reconciled_at IS NULL
  AND u.input_tokens = 0 AND u.cached_tokens = 0 AND u.output_tokens = 0
  AND COALESCE(u.stream_started_at, u.ts) BETWEEN e.admitted_at - interval '1 minute'
                                             AND e.admitted_at + interval '20 minutes'
  -- APIM emits an unknown placeholder before a stream finishes. Only an Observer
  -- access record with no final frame proves that this stream already ended.
  AND (u.provider_outcome = 'interrupted'
       OR (u.provider_outcome = 'unknown' AND a.attribution_source = 'observer')
       OR (u.provider_outcome = 'failed' AND u.provider_error_code = 'rate_limit_exceeded')
       OR (u.provider_outcome IS NULL AND u.status_code = 0))
  AND NOT EXISTS (
      SELECT 1 FROM budget_settlement_task t
      WHERE (t.scope_type, t.scope_id, t.period_start, t.attempt_key)
          = (e.scope_type, e.scope_id, e.period_start, e.attempt_key)
  )
  AND NOT EXISTS (
      SELECT 1 FROM budget_execution_observation o
      WHERE (o.scope_type, o.scope_id, o.period_start, o.attempt_key)
          = (e.scope_type, e.scope_id, e.period_start, e.attempt_key)
  );

-- A stream belongs to its UTC admission month even when the Observer first sees
-- it after midnight. The two scopes of a dispatch share one immutable admission.
-- Keep the original event timestamp for activity, latency and trace queries.
CREATE VIEW budget_period_usage AS
SELECT u.*, COALESCE(admission.admitted_at, u.ts) AS budget_ts
FROM token_usage u
LEFT JOIN (
    SELECT usage_id, min(admitted_at) AS admitted_at
    FROM budget_execution_attempt
    WHERE stream_coordinated AND usage_id IS NOT NULL
    GROUP BY usage_id HAVING min(admitted_at) = max(admitted_at)
) admission ON admission.usage_id = u.id
    AND date_trunc('month', u.ts AT TIME ZONE 'UTC')
        <> date_trunc('month', admission.admitted_at AT TIME ZONE 'UTC');

CREATE OR REPLACE VIEW budget_usage_evidence AS
SELECT scope.scope_type, scope.scope_id, usage.id AS usage_id, usage.correlation_id,
       COALESCE(attempt.id::text, bound.usage_id, usage.correlation_id) AS request_key,
       attempt.id AS attempt_id,
       COALESCE(bound.created_at, attempt.created_at, admission.created_at,
                recovery.reservation_created_at, usage.budget_ts) AS admitted_at,
       COALESCE(date_trunc('month', bound.created_at AT TIME ZONE 'UTC')::date,
           attempt.period_start, date_trunc('month', COALESCE(
               admission.created_at, recovery.reservation_created_at, usage.budget_ts
           ) AT TIME ZONE 'UTC')::date) AS period_start,
       usage.budget_ts AS ts, usage.organization_id, usage.department_id,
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
FROM budget_period_usage usage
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
SELECT scope.scope_type, scope.scope_id, usage.correlation_id, usage.budget_ts AS occurred_at,
    usage.input_tokens, usage.cached_tokens, usage.cache_write_tokens, usage.output_tokens,
    (usage.input_tokens + usage.cached_tokens + usage.output_tokens)::BIGINT AS total_tokens,
    usage.status_code, usage.estimated_cost, FALSE AS recovered, usage.et, usage.latency_ms
FROM budget_period_usage usage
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

CREATE OR REPLACE FUNCTION budget_scope_confirmed_usd(kind TEXT, identity TEXT, month DATE)
RETURNS NUMERIC(30,14) LANGUAGE sql STABLE AS $$
WITH measured AS (
    SELECT usage.*, budget_usage_usd_cost(
        usage.usd_cost, usage.estimated, usage.input_tokens, usage.cached_tokens,
        usage.cache_write_tokens, usage.output_tokens, usage.input_price_per_million,
        usage.cached_price_per_million, usage.cache_write_price_per_million,
        usage.output_price_per_million
    ) AS cost
    FROM budget_period_usage usage
    WHERE usage.usage_domain = 'apim'
      AND usage.budget_ts >= month::timestamp AT TIME ZONE 'UTC'
      AND usage.budget_ts < (month + interval '1 month')::timestamp AT TIME ZONE 'UTC'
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
