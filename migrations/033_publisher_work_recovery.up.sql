ALTER TABLE publisher_work_delivery
    DROP CONSTRAINT publisher_work_delivery_kind_check,
    ADD CONSTRAINT publisher_work_delivery_kind_check
        CHECK (kind IN ('publication', 'availability', 'release', 'native_gateway', 'bootstrap'));

CREATE OR REPLACE FUNCTION enqueue_publisher_work_delivery() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    work_kind TEXT;
    subject UUID;
    due TIMESTAMPTZ := now();
BEGIN
    CASE TG_TABLE_NAME
        WHEN 'gateway_publication_outbox' THEN
            IF NEW.status <> 'queued' THEN RETURN NEW; END IF;
            work_kind := 'publication';
            subject := NEW.publication_id;
            due := NEW.available_at;
        WHEN 'model_availability_task' THEN
            IF NEW.status <> 'pending' AND NOT (
                NEW.status = 'failed' AND NEW.operation_id IS NULL AND EXISTS (
                    SELECT 1 FROM model_availability_identity identity
                    WHERE identity.model_id = NEW.model_id AND identity.revision = NEW.revision
                      AND identity.lifecycle IN ('active', 'deleted')
                )
            ) THEN RETURN NEW; END IF;
            work_kind := 'availability';
            subject := NEW.model_id;
            due := NEW.available_at;
        WHEN 'gateway_release_operation' THEN
            IF NEW.status IN ('succeeded', 'failed', 'restored') OR NEW.lease_owner IS NOT NULL
            THEN RETURN NEW; END IF;
            work_kind := 'release';
            subject := NEW.id;
            IF TG_OP = 'UPDATE' AND NEW.status = OLD.status AND OLD.lease_owner IS NOT NULL
                AND (
                    NEW.operation_kind = 'rollback' AND NEW.status = 'validating_dependencies'
                    AND NEW.error_code IS NULL
                    AND NEW.checkpoint -> 'route_integrity_attempt' = to_jsonb(NEW.attempt_count)
                    AND (NEW.checkpoint -> 'route_integrity_attempt')
                        IS DISTINCT FROM (OLD.checkpoint -> 'route_integrity_attempt')
                ) IS NOT TRUE
            THEN
                due := due + interval '30 seconds';
            END IF;
        WHEN 'model_availability_node_enrollment' THEN
            work_kind := 'native_gateway';
            subject := NEW.deployment_id;
        WHEN 'gateway_deployment' THEN
            IF TG_OP = 'UPDATE' AND ROW(NEW.apim_target_id, NEW.kind, NEW.native_gateway_id,
                    NEW.endpoint_url, NEW.declared_state, NEW.retired_at)
                IS NOT DISTINCT FROM ROW(OLD.apim_target_id, OLD.kind, OLD.native_gateway_id,
                    OLD.endpoint_url, OLD.declared_state, OLD.retired_at)
                AND NOT (NEW.reachability_state = 'reachable'
                         AND NEW.last_probe_at IS DISTINCT FROM OLD.last_probe_at)
            THEN RETURN NEW; END IF;
            work_kind := 'native_gateway';
            subject := NEW.id;
        ELSE
            RAISE EXCEPTION 'Unknown Publisher work source';
    END CASE;
    INSERT INTO publisher_work_delivery (kind, work_id, available_at)
    VALUES (work_kind, subject, due)
    ON CONFLICT (kind, work_id) DO UPDATE SET available_at = EXCLUDED.available_at;
    PERFORM pg_notify('turnstile_publisher_work', '');
    RETURN NEW;
END;
$$;

DROP TRIGGER publisher_deliver_native_binding ON gateway_deployment;
CREATE TRIGGER publisher_deliver_native_binding
    AFTER INSERT OR UPDATE OF apim_target_id, kind, native_gateway_id, endpoint_url,
                              declared_state, retired_at, reachability_state, last_probe_at
    ON gateway_deployment
    FOR EACH ROW WHEN (NEW.kind = 'self_hosted' AND NEW.retired_at IS NULL
        AND NEW.declared_state = 'present' AND NEW.endpoint_url IS NOT NULL
        AND NEW.native_gateway_id IS NOT NULL)
    EXECUTE FUNCTION enqueue_publisher_work_delivery();

INSERT INTO publisher_work_delivery (kind, work_id, available_at)
SELECT 'availability', task.model_id, task.available_at
FROM model_availability_task task JOIN model_availability_identity identity USING (model_id)
WHERE task.status = 'failed' AND task.operation_id IS NULL
    AND identity.revision = task.revision AND identity.lifecycle IN ('active', 'deleted')
ON CONFLICT (kind, work_id) DO NOTHING;
SELECT pg_notify('turnstile_publisher_work', '');
