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
                   grant_row.refresh_expires_at, grant_row.expected_generation,
                   installation.generation
            INTO saved FROM client_gateway_binding binding
            JOIN client_user_grant grant_row ON grant_row.id = binding.grant_id
            JOIN app_user account ON account.id = grant_row.user_id
            LEFT JOIN client_user_installation installation
                ON installation.user_id = grant_row.user_id
                AND installation.installation_id = grant_row.installation_id
            WHERE binding.grant_id = subject;
            IF FOUND AND saved.status <> 'revoked' THEN
                IF current_state.publisher_user_gateway_enabled
                   AND saved.account_enabled
                   AND (saved.activated OR (saved.credential_version = 2
                        AND saved.expected_generation = saved.generation))
                   AND NOT saved.revoked
                   AND saved.expires_at > clock_timestamp()
                   AND saved.refresh_expires_at > clock_timestamp()
                   AND saved.status IN ('pending', 'provisioning', 'ready', 'active') THEN
                    IF saved.status IN ('pending', 'provisioning') THEN
                        due := GREATEST(clock_timestamp() + make_interval(secs => after_seconds),
                                        saved.lease_expires_at);
                    ELSE
                        due := LEAST(saved.expires_at, saved.refresh_expires_at);
                        IF saved.activated
                           AND saved.projection_refresh_until > clock_timestamp() THEN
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

SELECT seed_directory_publisher_work();
