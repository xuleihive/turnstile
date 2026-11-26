CREATE TABLE client_gateway_signing_key (
    id UUID PRIMARY KEY,
    private_key_cipher BYTEA NOT NULL,
    public_key JSONB NOT NULL CHECK (jsonb_typeof(public_key) = 'object'),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX client_gateway_one_active_signing_key
ON client_gateway_signing_key (active) WHERE active;

CREATE TABLE client_gateway_binding (
    grant_id UUID PRIMARY KEY REFERENCES client_user_grant(id),
    application_id UUID NOT NULL,
    source_subscription_id UUID NOT NULL,
    authorization_kind TEXT NOT NULL DEFAULT 'application_owner'
        CHECK (authorization_kind IN ('application_owner', 'platform_default', 'owner')),
    subscription_id UUID NOT NULL UNIQUE,
    gateway_profile_id UUID NOT NULL,
    apim_subscription_id TEXT NOT NULL UNIQUE
        CHECK (apim_subscription_id ~ '^turnstile-user-[a-f0-9]{32}$'),
    primary_key_cipher BYTEA NOT NULL,
    secondary_key_cipher BYTEA NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'provisioning', 'active', 'revoked', 'failed')),
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX client_gateway_binding_status ON client_gateway_binding(status, updated_at);