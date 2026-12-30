-- A verified provider total is billable once the token ledger has applied it.
-- A subsequent breakdown replaces this projection with ordinary measured usage.
CREATE VIEW budget_execution_stream_totals AS
SELECT e.scope_type, e.scope_id, e.period_start, e.admitted_at, e.usage_id,
       task.total_tokens, task.evidence_key, task.applied_at,
       bound.organization_id, bound.department_id, bound.correlation_id,
       bound.request_key, bound.attempt_id, strict_budget_evidence(bound.admitted_at) AS strict
FROM budget_execution_attempt e
JOIN budget_settlement_task task USING (scope_type, scope_id, period_start, attempt_key)
JOIN budget_usage_evidence bound USING (scope_type, scope_id, usage_id)
JOIN token_usage usage ON usage.id = e.usage_id
WHERE task.evidence_key = 'stream-total:' || e.usage_id
  AND task.applied_revision = task.revision AND usage.estimated
  AND NOT EXISTS (
      SELECT 1 FROM budget_reservation_finalization legacy
      WHERE legacy.scope_type = e.scope_type AND legacy.scope_id = e.scope_id
        AND legacy.correlation_id = e.usage_id AND legacy.stream_binding IS NOT NULL
  );

-- Use the same request key as an acknowledgement, so only the stronger proof wins.
CREATE OR REPLACE VIEW budget_evidence_selected AS
SELECT DISTINCT ON (scope_type, scope_id, request_key) * FROM (
    SELECT * FROM budget_evidence_candidates
    UNION ALL
    SELECT scope_type, scope_id, request_key, admitted_at, period_start,
           total_tokens, 3, applied_at, 0::bigint, evidence_key,
           usage_id, organization_id, department_id, correlation_id
    FROM budget_execution_stream_totals WHERE strict
) candidates
ORDER BY scope_type, scope_id, request_key, evidence_rank DESC, received_at, evidence_order, evidence_key;

-- Before cutover, confirmed balances already include the caller's effective charge.
-- Only legacy reservations have physical rows that can be retired by projection.
ALTER VIEW budget_verified_stream_projection RENAME TO budget_legacy_stream_projection;
CREATE VIEW budget_verified_stream_projection AS
SELECT * FROM budget_legacy_stream_projection
UNION ALL
SELECT t.scope_type, t.scope_id, t.period_start, t.admitted_at,
       NULL::text, NULL::text, t.usage_id, t.total_tokens, NULL::numeric, TRUE,
       t.organization_id, t.department_id, t.total_tokens - COALESCE(prior.effective_tokens, 0)
FROM budget_execution_stream_totals t
LEFT JOIN billable_request_effective_v1 prior ON prior.id = t.attempt_id
    AND prior.period_start = t.period_start AND NOT strict_budget_evidence(prior.created_at)
WHERE NOT t.strict;
