CREATE TABLE publisher_work_delivery (
    kind TEXT NOT NULL CHECK (kind IN ('publication', 'availability', 'release', 'native_gateway')),
    work_id UUID NOT NULL,
    available_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (kind, work_id)
);

CREATE FUNCTION enqueue_publisher_work_delivery() RETURNS TRIGGER LANGUAGE plpgsql AS $$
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
            IF NEW.status <> 'pending' THEN RETURN NEW; END IF;
            work_kind := 'availability';
            subject := NEW.model_id;
            due := NEW.available_at;
        WHEN 'gateway_release_operation' THEN
            IF NEW.status IN ('succeeded', 'failed', 'restored') OR NEW.lease_owner IS NOT NULL
            THEN RETURN NEW; END IF;
            work_kind := 'release';
            subject := NEW.id;
            IF TG_OP = 'UPDATE' AND NEW.status = OLD.status AND OLD.lease_owner IS NOT NULL THEN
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

CREATE FUNCTION enqueue_publisher_native_gateways() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    target UUID;
BEGIN
    IF TG_TABLE_NAME = 'gateway_profile' THEN
        target := NEW.id;
    ELSE
        target := NEW.gateway_profile_id;
    END IF;
    INSERT INTO publisher_work_delivery (kind, work_id, available_at)
    SELECT 'native_gateway', deployment.id, now()
    FROM gateway_deployment deployment
    WHERE deployment.apim_target_id = target AND deployment.kind = 'self_hosted'
            AND deployment.retired_at IS NULL AND deployment.declared_state = 'present'
            AND deployment.endpoint_url IS NOT NULL AND deployment.native_gateway_id IS NOT NULL
    ON CONFLICT (kind, work_id) DO UPDATE SET available_at = EXCLUDED.available_at;
    IF FOUND THEN PERFORM pg_notify('turnstile_publisher_work', ''); END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION defer_unclaimed_publisher_work(work_kind TEXT, subject UUID)
RETURNS VOID LANGUAGE plpgsql AS $$
DECLARE
    due TIMESTAMPTZ;
BEGIN
    CASE work_kind
        WHEN 'publication' THEN
            SELECT GREATEST(available_at, lease_expires_at) INTO due
            FROM gateway_publication_outbox WHERE publication_id = subject
              AND status IN ('queued', 'leased') FOR UPDATE;
        WHEN 'availability' THEN
            SELECT GREATEST(available_at, lease_expires_at) INTO due
            FROM model_availability_task WHERE model_id = subject
              AND status IN ('pending', 'leased') FOR UPDATE;
        WHEN 'release' THEN
            SELECT COALESCE(lease_expires_at, now()) INTO due
            FROM gateway_release_operation WHERE id = subject
              AND status NOT IN ('succeeded', 'failed', 'restored') FOR UPDATE;
        ELSE
            RAISE EXCEPTION 'Unknown deferred Publisher work source';
    END CASE;
    IF due IS NOT NULL THEN
        INSERT INTO publisher_work_delivery (kind, work_id, available_at)
        VALUES (work_kind, subject, GREATEST(due + interval '1 second',
                                            clock_timestamp() + interval '1 second'))
        ON CONFLICT (kind, work_id) DO NOTHING;
        IF FOUND THEN PERFORM pg_notify('turnstile_publisher_work', ''); END IF;
    END IF;
END;
$$;

CREATE TRIGGER publisher_deliver_publication
    AFTER INSERT OR UPDATE OF status, available_at ON gateway_publication_outbox
    FOR EACH ROW EXECUTE FUNCTION enqueue_publisher_work_delivery();
CREATE TRIGGER publisher_deliver_availability
    AFTER INSERT OR UPDATE OF status, available_at ON model_availability_task
    FOR EACH ROW EXECUTE FUNCTION enqueue_publisher_work_delivery();
CREATE TRIGGER publisher_deliver_release
    AFTER INSERT OR UPDATE OF status, lease_owner ON gateway_release_operation
    FOR EACH ROW EXECUTE FUNCTION enqueue_publisher_work_delivery();
CREATE TRIGGER publisher_deliver_native_gateway
    AFTER INSERT ON model_availability_node_enrollment
    FOR EACH ROW EXECUTE FUNCTION enqueue_publisher_work_delivery();
CREATE TRIGGER publisher_deliver_native_binding
    AFTER INSERT OR UPDATE OF apim_target_id, kind, native_gateway_id, endpoint_url,
                              declared_state, retired_at ON gateway_deployment
    FOR EACH ROW WHEN (NEW.kind = 'self_hosted' AND NEW.retired_at IS NULL
        AND NEW.declared_state = 'present' AND NEW.endpoint_url IS NOT NULL
        AND NEW.native_gateway_id IS NOT NULL)
    EXECUTE FUNCTION enqueue_publisher_work_delivery();
CREATE TRIGGER publisher_deliver_gateway_program_upgrade
    AFTER UPDATE OF config, enabled ON gateway_profile
    FOR EACH ROW WHEN (NEW.enabled AND (NOT OLD.enabled
        OR (OLD.config -> 'fixed_route_program_upgrade')
            IS DISTINCT FROM (NEW.config -> 'fixed_route_program_upgrade')
        OR (OLD.config -> 'managed_route_program_initialization')
            IS DISTINCT FROM (NEW.config -> 'managed_route_program_initialization')))
    EXECUTE FUNCTION enqueue_publisher_native_gateways();
CREATE TRIGGER publisher_deliver_gateway_activation
    AFTER INSERT OR UPDATE OF publication_id ON effective_gateway_release
    FOR EACH ROW EXECUTE FUNCTION enqueue_publisher_native_gateways();

INSERT INTO publisher_work_delivery (kind, work_id, available_at)
SELECT 'publication', publication_id, GREATEST(available_at, lease_expires_at)
FROM gateway_publication_outbox WHERE status IN ('queued', 'leased')
UNION ALL
SELECT 'availability', model_id, GREATEST(available_at, lease_expires_at)
FROM model_availability_task WHERE status IN ('pending', 'leased')
UNION ALL
SELECT 'release', id, COALESCE(lease_expires_at, now())
FROM gateway_release_operation WHERE status NOT IN ('succeeded', 'failed', 'restored')
UNION ALL
SELECT 'native_gateway', deployment.id, now()
FROM gateway_deployment deployment
WHERE deployment.kind = 'self_hosted' AND deployment.retired_at IS NULL
    AND deployment.declared_state = 'present' AND deployment.endpoint_url IS NOT NULL
    AND deployment.native_gateway_id IS NOT NULL
ON CONFLICT (kind, work_id) DO NOTHING;
SELECT pg_notify('turnstile_publisher_work', '');