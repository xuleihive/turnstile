ALTER TABLE app_user
    ADD COLUMN client_authorization_revision BIGINT NOT NULL DEFAULT 1
    CHECK (client_authorization_revision > 0);

ALTER TABLE client_user_grant
    ADD COLUMN gateway_revision BIGINT NOT NULL DEFAULT 1
    CHECK (gateway_revision > 0);

CREATE FUNCTION advance_client_user_authorization_revision()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.enabled, NEW.role) IS DISTINCT FROM ROW(OLD.enabled, OLD.role) THEN
        NEW.client_authorization_revision := OLD.client_authorization_revision + 1;
    ELSE
        NEW.client_authorization_revision := OLD.client_authorization_revision;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER app_user_client_authorization_revision
BEFORE UPDATE ON app_user
FOR EACH ROW EXECUTE FUNCTION advance_client_user_authorization_revision();

CREATE FUNCTION advance_client_gateway_revision()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.user_id, NEW.installation_id, NEW.revoked, NEW.selection, NEW.activated,
           NEW.expires_at, NEW.refresh_expires_at)
       IS DISTINCT FROM
       ROW(OLD.user_id, OLD.installation_id, OLD.revoked, OLD.selection, OLD.activated,
           OLD.expires_at, OLD.refresh_expires_at) THEN
        NEW.gateway_revision := OLD.gateway_revision + 1;
    ELSE
        NEW.gateway_revision := OLD.gateway_revision;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER client_grant_gateway_revision
BEFORE UPDATE ON client_user_grant
FOR EACH ROW EXECUTE FUNCTION advance_client_gateway_revision();