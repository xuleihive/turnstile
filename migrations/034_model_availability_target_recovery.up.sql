CREATE FUNCTION model_availability_inventory_digests()
RETURNS TABLE (target_id UUID, inventory_digest TEXT, topology_digest TEXT)
LANGUAGE sql STABLE AS $$
    WITH topology AS (
        SELECT gateway.id, jsonb_build_object(
            'gateway', jsonb_build_object('id', gateway.id, 'base_url', gateway.base_url,
                'enabled', gateway.enabled),
            'target', jsonb_build_object('arm_id', target.arm_resource_id,
                'api_id', target.api_id, 'api_path', target.api_path,
                'tenant_id', target.tenant_id, 'principal_id', target.principal_id),
            'deployments', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'id', deployment.id, 'native_id', deployment.native_gateway_id,
                'endpoint', deployment.endpoint_url, 'kind', deployment.kind,
                'retired_at', deployment.retired_at) ORDER BY deployment.id)
                FROM gateway_deployment deployment WHERE deployment.apim_target_id = gateway.id),
                '[]'::JSONB),
            'node_enrollments', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'id', enrollment.enrollment_id, 'deployment_id', enrollment.deployment_id,
                'revision', enrollment.revision, 'enrollment', enrollment.enrollment)
                ORDER BY enrollment.deployment_id, enrollment.revision)
                FROM model_availability_node_enrollment enrollment
                WHERE enrollment.target_id = gateway.id), '[]'::JSONB)
        ) AS document
        FROM gateway_profile gateway
        LEFT JOIN apim_target_metadata target ON target.gateway_profile_id = gateway.id
        WHERE gateway.implementation = 'apim' AND (
            target.gateway_profile_id IS NOT NULL OR gateway.base_url IS NOT NULL
            OR EXISTS (SELECT 1 FROM gateway_deployment deployment
                WHERE deployment.apim_target_id = gateway.id)
            OR EXISTS (SELECT 1 FROM apim_target_route_binding binding
                WHERE binding.apim_target_id = gateway.id)
            OR EXISTS (SELECT 1 FROM gateway_publication publication
                WHERE publication.gateway_profile_id = gateway.id)
        )
    )
    SELECT topology.id, encode(sha256(convert_to((topology.document || jsonb_build_object(
        'bindings', COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'id', binding.id, 'model_id', binding.logical_model_id,
            'runtime_id', binding.runtime_id, 'enabled', binding.enabled,
            'scope', binding.deployment_scope_mode, 'publication', binding.current_publication_id)
            ORDER BY binding.id)
            FROM apim_target_route_binding binding WHERE binding.apim_target_id = topology.id),
            '[]'::JSONB),
        'publications', COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'id', publication.id, 'revision', publication.apim_revision,
            'status', publication.status, 'spec', publication.desired_spec)
            ORDER BY publication.id)
            FROM gateway_publication publication WHERE publication.gateway_profile_id = topology.id),
            '[]'::JSONB)
    ))::TEXT, 'UTF8')), 'hex'),
        encode(sha256(convert_to(topology.document::TEXT, 'UTF8')), 'hex')
    FROM topology;
$$;

CREATE OR REPLACE FUNCTION model_availability_inventory()
RETURNS TABLE (target_id UUID, inventory_digest TEXT) LANGUAGE sql STABLE AS $$
    SELECT target_id, inventory_digest FROM model_availability_inventory_digests();
$$;

ALTER TABLE model_availability_capability ADD COLUMN topology_digest TEXT;
UPDATE model_availability_capability capability SET topology_digest = inventory.topology_digest
FROM model_availability_inventory_digests() inventory
WHERE capability.target_id = inventory.target_id
    AND capability.coverage->>'inventory_digest' = inventory.inventory_digest;

CREATE VIEW model_availability_target_binding AS
SELECT logical_model_id AS model_id, apim_target_id AS target_id
FROM apim_target_route_binding WHERE current_publication_id IS NOT NULL
UNION
SELECT model.id, runtime.gateway_profile_id
FROM managed_model model JOIN model_runtime runtime ON runtime.id = model.runtime_id
WHERE runtime.gateway_profile_id IS NOT NULL
UNION
SELECT identity.model_id, publication.gateway_profile_id
FROM model_availability_identity identity
JOIN gateway_publication publication ON publication.id = identity.staged_publication_id
WHERE identity.lifecycle = 'staged'
UNION
SELECT identity.model_id, publication.gateway_profile_id
FROM model_availability_identity identity
JOIN gateway_publication publication
    ON publication.desired_spec #>> '{removed_models,0,model_id}' = identity.model_id::text
WHERE identity.lifecycle = 'deleted' AND publication.publication_kind = 'model_remove'
    AND publication.status IN ('active', 'superseded');

CREATE VIEW model_availability_parked_projection AS
SELECT task.model_id, task.revision, binding.target_id
FROM model_availability_task task
JOIN model_availability_identity identity USING (model_id)
JOIN model_availability_target_binding binding USING (model_id)
JOIN gateway_profile gateway ON gateway.id = binding.target_id
WHERE task.status = 'failed' AND task.operation_id IS NULL AND task.lease_owner IS NULL
    AND task.revision = identity.revision AND identity.lifecycle IN ('active', 'deleted')
    AND gateway.implementation = 'apim' AND (gateway.enabled OR EXISTS (
        SELECT 1 FROM gateway_deployment
        WHERE apim_target_id = gateway.id AND retired_at IS NULL
    ));

CREATE TABLE model_availability_target_recovery (
    target_id UUID PRIMARY KEY REFERENCES gateway_profile(id) ON DELETE CASCADE,
    available_at TIMESTAMPTZ NOT NULL,
    dispatched BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE FUNCTION enqueue_model_availability_target_recovery() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO model_availability_target_recovery (target_id, available_at)
    SELECT target_id, now() + interval '5 minutes'
    FROM model_availability_parked_projection WHERE model_id = NEW.model_id
    ORDER BY target_id
    ON CONFLICT (target_id) DO NOTHING;
    IF FOUND THEN PERFORM pg_notify('turnstile_publisher_work', ''); END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER publisher_recover_automatic_availability
    AFTER UPDATE OF status ON model_availability_task
    FOR EACH ROW WHEN (NEW.status = 'failed' AND NEW.operation_id IS NULL)
    EXECUTE FUNCTION enqueue_model_availability_target_recovery();

-- Only pending projections (and unclaimed leases) belong in the per-model relay.
DROP TRIGGER publisher_deliver_availability ON model_availability_task;
CREATE TRIGGER publisher_deliver_availability
    AFTER INSERT OR UPDATE OF status, available_at ON model_availability_task
    FOR EACH ROW WHEN (NEW.status = 'pending')
    EXECUTE FUNCTION enqueue_publisher_work_delivery();

DELETE FROM publisher_work_delivery delivery USING model_availability_task task
WHERE delivery.kind = 'availability' AND delivery.work_id = task.model_id
    AND task.status = 'failed' AND task.operation_id IS NULL;

INSERT INTO model_availability_target_recovery (target_id, available_at)
SELECT DISTINCT target_id, now() + interval '5 minutes' FROM model_availability_parked_projection;
SELECT pg_notify('turnstile_publisher_work', '');
