CREATE OR REPLACE FUNCTION advance_client_user_authorization_revision()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.enabled, NEW.role, NEW.password_hash)
       IS DISTINCT FROM ROW(OLD.enabled, OLD.role, OLD.password_hash) THEN
        NEW.client_authorization_revision := OLD.client_authorization_revision + 1;
    ELSE
        NEW.client_authorization_revision := OLD.client_authorization_revision;
    END IF;
    IF NEW.password_hash IS DISTINCT FROM OLD.password_hash THEN
        UPDATE client_user_grant
        SET revoked = TRUE, refresh_result_cipher = NULL, refresh_result_until = NULL
        WHERE user_id = OLD.id;
        UPDATE client_device_authorization
        SET state = CASE WHEN state IN ('pending', 'approved') THEN 'denied' ELSE state END,
            result_cipher = NULL, result_until = NULL
        WHERE user_id = OLD.id;
        UPDATE client_user_installation
        SET active_grant = NULL, generation = generation + 1, updated_at = now()
        WHERE user_id = OLD.id;
    END IF;
    RETURN NEW;
END;
$$;
