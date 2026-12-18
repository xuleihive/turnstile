ALTER TABLE client_device_authorization
    ADD COLUMN credential_version SMALLINT NOT NULL DEFAULT 1
        CHECK (credential_version IN (1, 2));

ALTER TABLE client_user_grant
    ADD COLUMN credential_version SMALLINT NOT NULL DEFAULT 1
        CHECK (credential_version IN (1, 2));

ALTER TABLE client_user_installation
    ADD COLUMN credential_version_floor SMALLINT NOT NULL DEFAULT 1
        CHECK (credential_version_floor IN (1, 2));

ALTER TABLE client_gateway_binding
    ADD COLUMN credential_version SMALLINT NOT NULL DEFAULT 1
        CHECK (credential_version IN (1, 2)),
    ADD COLUMN jwt_gateway_url TEXT,
    ADD COLUMN jwt_program_digest TEXT CHECK (jwt_program_digest ~ '^[a-f0-9]{64}$'),
    ADD COLUMN jwt_source_program_digest TEXT CHECK (jwt_source_program_digest ~ '^[a-f0-9]{64}$'),
    ADD COLUMN jwt_signing_key_id UUID,
    ADD COLUMN jwt_router_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    ALTER COLUMN primary_key_cipher DROP NOT NULL,
    ALTER COLUMN secondary_key_cipher DROP NOT NULL,
    ADD CONSTRAINT client_gateway_credential_mode_check CHECK (
        (credential_version = 1 AND primary_key_cipher IS NOT NULL
            AND secondary_key_cipher IS NOT NULL AND jwt_gateway_url IS NULL
            AND jwt_program_digest IS NULL AND jwt_source_program_digest IS NULL
            AND jwt_signing_key_id IS NULL AND NOT jwt_router_enabled)
        OR (credential_version = 2 AND primary_key_cipher IS NULL AND secondary_key_cipher IS NULL)
    );

ALTER TABLE client_gateway_binding
    DROP CONSTRAINT client_gateway_binding_status_check,
    ADD CONSTRAINT client_gateway_binding_status_check
        CHECK (status IN ('pending', 'provisioning', 'ready', 'active', 'retiring', 'revoked', 'failed')),
    ADD CONSTRAINT client_jwt_ready_check CHECK (
        credential_version <> 2 OR status NOT IN ('ready', 'active')
        OR (jwt_gateway_url IS NOT NULL AND jwt_program_digest IS NOT NULL
            AND jwt_source_program_digest IS NOT NULL AND jwt_signing_key_id IS NOT NULL)
    );

CREATE FUNCTION protect_client_credential_version() RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.credential_version IS DISTINCT FROM OLD.credential_version THEN
        RAISE EXCEPTION 'Client credential contract is immutable; reauthorize the installation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER client_grant_credential_version
BEFORE UPDATE ON client_user_grant
FOR EACH ROW EXECUTE FUNCTION protect_client_credential_version();

CREATE TRIGGER client_binding_credential_version
BEFORE UPDATE ON client_gateway_binding
FOR EACH ROW EXECUTE FUNCTION protect_client_credential_version();
