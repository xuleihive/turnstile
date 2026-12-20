ALTER TABLE client_gateway_binding
    DROP CONSTRAINT client_gateway_binding_status_check,
    ADD CONSTRAINT client_gateway_binding_status_check
        CHECK (status IN ('pending', 'provisioning', 'active', 'retiring', 'revoked', 'failed'));

CREATE OR REPLACE FUNCTION schedule_directory_publisher_work(
    work_kind TEXT, subject UUID, after_seconds INTEGER DEFAULT 0
) RETURNS VOID LANGUAGE plpgsql AS $$
DECLARE
    due TIMESTAMPTZ;
    current_state RECORD;
    saved RECORD;
    pending RECORD;
BEGIN
    SELECT * INTO current_state FROM directory_control_state;
    IF current_state.source <> 'database'
       OR current_state.phase NOT IN ('active', 'fresh_empty_ready') THEN
        DELETE FROM publisher_work_delivery WHERE kind = work_kind AND work_id = subject;
        RETURN;
    END IF;
    CASE work_kind
        WHEN 'directory_sync' THEN
            SELECT * INTO saved FROM directory_connection WHERE id = subject;
            IF FOUND AND current_state.publisher_directory_sync_enabled
               AND saved.enabled AND saved.validated_revision = saved.revision THEN
                SELECT * INTO pending FROM directory_sync_job
                WHERE connection_id = subject
                    AND status IN ('queued', 'running', 'applying', 'awaiting_review')
                ORDER BY created_at, id LIMIT 1;
                IF FOUND THEN
                    IF pending.status <> 'awaiting_review' THEN
                        due := GREATEST(clock_timestamp() + make_interval(secs => after_seconds),
                                        pending.lease_expires_at);
                    END IF;
                ELSE
                    SELECT max(created_at) INTO due FROM directory_sync_job
                    WHERE connection_id = subject;
                    due := GREATEST(
                        clock_timestamp() + make_interval(secs => after_seconds),
                        saved.last_success_at + make_interval(mins => saved.sync_interval_minutes),
                        due + make_interval(mins => saved.sync_interval_minutes)
                    );
                END IF;
            END IF;
        WHEN 'directory_projection' THEN
            IF subject = current_state.instance_id
                    AND current_state.publisher_directory_projection_enabled THEN
                SELECT min(GREATEST(available_at, lease_expires_at)) INTO due
                FROM directory_projection_run WHERE status IN ('queued', 'running', 'failed');
                IF due IS NULL THEN
                    SELECT min(GREATEST(available_at, lease_expires_at)) INTO due
                    FROM directory_outbox WHERE status IN ('queued', 'leased', 'failed');
                END IF;
                IF due IS NULL THEN
                    IF current_state.projected_version < current_state.active_version
                       OR current_state.projected_at IS NULL THEN
                        due := clock_timestamp();
                    ELSIF current_state.person_admission_mode = 'identity_v1' AND (
                        EXISTS (SELECT 1 FROM directory_external_binding WHERE object_type = 'user')
                        OR EXISTS (SELECT 1 FROM app_user_external_identity)
                    ) THEN
                        due := current_state.projected_at + interval '120 seconds';
                    END IF;
                END IF;
                IF due IS NOT NULL THEN
                    due := GREATEST(due, clock_timestamp() + make_interval(secs => after_seconds));
                END IF;
            END IF;
        WHEN 'user_gateway' THEN
            SELECT binding.*, account.enabled AS account_enabled,
                   grant_row.activated, grant_row.revoked, grant_row.expires_at,
                   grant_row.refresh_expires_at
            INTO saved FROM client_gateway_binding binding
            JOIN client_user_grant grant_row ON grant_row.id = binding.grant_id
            JOIN app_user account ON account.id = grant_row.user_id
            WHERE binding.grant_id = subject;
            IF FOUND AND saved.status <> 'revoked' THEN
                IF current_state.publisher_user_gateway_enabled
                   AND saved.account_enabled AND saved.activated AND NOT saved.revoked
                   AND saved.expires_at > clock_timestamp()
                   AND saved.refresh_expires_at > clock_timestamp()
                   AND saved.status IN ('pending', 'provisioning', 'active') THEN
                    IF saved.status IN ('pending', 'provisioning') THEN
                        due := GREATEST(clock_timestamp() + make_interval(secs => after_seconds),
                                        saved.lease_expires_at);
                    ELSE
                        due := LEAST(saved.expires_at, saved.refresh_expires_at);
                        IF saved.projection_refresh_until > clock_timestamp() THEN
                            due := LEAST(due, saved.projection_refresh_until,
                                         clock_timestamp()
                                         + make_interval(secs => GREATEST(after_seconds, 20)));
                        END IF;
                    END IF;
                ELSE
                    due := clock_timestamp() + make_interval(secs => after_seconds);
                END IF;
                SELECT LEAST(due, available_at) INTO due
                FROM (SELECT min(available_at) AS available_at
                      FROM publisher_work_delivery
                      WHERE kind = work_kind AND work_id = subject) existing;
            END IF;
        ELSE
            RAISE EXCEPTION 'Unknown directory Publisher work kind';
    END CASE;
    IF due IS NULL THEN
        DELETE FROM publisher_work_delivery WHERE kind = work_kind AND work_id = subject;
        RETURN;
    END IF;
    INSERT INTO publisher_work_delivery AS existing (kind, work_id, available_at)
    VALUES (work_kind, subject, due)
    ON CONFLICT (kind, work_id) DO UPDATE SET available_at = EXCLUDED.available_at
        WHERE existing.available_at IS DISTINCT FROM EXCLUDED.available_at;
    IF FOUND THEN PERFORM pg_notify('turnstile_publisher_work', ''); END IF;
END;
$$;

CREATE OR REPLACE FUNCTION enqueue_directory_publisher_work() RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    directory_id UUID;
    subject UUID;
BEGIN
    IF TG_TABLE_NAME = 'directory_connection' THEN
        PERFORM schedule_directory_publisher_work('directory_sync', NEW.id);
    ELSIF TG_TABLE_NAME = 'directory_sync_job' THEN
        PERFORM schedule_directory_publisher_work('directory_sync', NEW.connection_id);
    ELSIF TG_TABLE_NAME = 'client_gateway_binding' THEN
        PERFORM schedule_directory_publisher_work('user_gateway', NEW.grant_id);
    ELSIF TG_TABLE_NAME = 'client_user_grant' THEN
        PERFORM schedule_directory_publisher_work('user_gateway', NEW.id);
    ELSIF TG_TABLE_NAME = 'app_user' THEN
        FOR subject IN SELECT binding.grant_id FROM client_gateway_binding binding
            JOIN client_user_grant grant_row ON grant_row.id = binding.grant_id
            WHERE grant_row.user_id = NEW.id
        LOOP
            PERFORM schedule_directory_publisher_work('user_gateway', subject);
        END LOOP;
    ELSE
        SELECT instance_id INTO directory_id FROM directory_control_state;
        PERFORM schedule_directory_publisher_work('directory_projection', directory_id);
        IF TG_TABLE_NAME = 'directory_control_state' THEN
            IF ROW(NEW.source, NEW.phase, NEW.publisher_directory_sync_enabled)
                IS DISTINCT FROM ROW(OLD.source, OLD.phase, OLD.publisher_directory_sync_enabled)
            THEN
                FOR subject IN SELECT id FROM directory_connection WHERE enabled
                LOOP
                    PERFORM schedule_directory_publisher_work('directory_sync', subject);
                END LOOP;
            END IF;
            IF ROW(NEW.source, NEW.phase, NEW.active_version, NEW.permission_revision,
                   NEW.publisher_user_gateway_enabled)
               IS DISTINCT FROM ROW(OLD.source, OLD.phase, OLD.active_version,
                                    OLD.permission_revision, OLD.publisher_user_gateway_enabled)
            THEN
                FOR subject IN SELECT grant_id FROM client_gateway_binding
                    WHERE status IN ('pending', 'provisioning')
                       OR projection_refresh_until > clock_timestamp()
                       OR (NEW.publisher_user_gateway_enabled
                           IS DISTINCT FROM OLD.publisher_user_gateway_enabled
                           AND status <> 'revoked')
                LOOP
                    PERFORM schedule_directory_publisher_work('user_gateway', subject);
                END LOOP;
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION seed_directory_publisher_work() RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    PERFORM schedule_directory_publisher_work('directory_projection', instance_id)
    FROM directory_control_state;
    PERFORM schedule_directory_publisher_work('directory_sync', id)
    FROM directory_connection WHERE enabled AND validated_revision = revision;
    PERFORM schedule_directory_publisher_work('user_gateway', grant_id)
    FROM client_gateway_binding WHERE status <> 'revoked';
END;
$$;

SELECT seed_directory_publisher_work();
