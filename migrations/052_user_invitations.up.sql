CREATE TABLE directory_user_invitation (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    person_id UUID NOT NULL UNIQUE REFERENCES directory_person(id) ON DELETE RESTRICT,
    email TEXT NOT NULL UNIQUE
        CHECK (length(email) BETWEEN 3 AND 255 AND email = lower(btrim(email))),
    token_sha256 TEXT NOT NULL UNIQUE CHECK (token_sha256 ~ '^[a-f0-9]{64}$'),
    invited_by UUID NOT NULL REFERENCES app_user(id) ON DELETE RESTRICT,
    invited_by_label TEXT NOT NULL,
    invited_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    mail_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (mail_status IN ('pending', 'sent', 'failed')),
    sent_at TIMESTAMPTZ,
    code_nonce UUID,
    code_digest TEXT CHECK (code_digest ~ '^[a-f0-9]{64}$'),
    code_issued_at TIMESTAMPTZ,
    code_expires_at TIMESTAMPTZ,
    code_attempts INTEGER NOT NULL DEFAULT 0 CHECK (code_attempts BETWEEN 0 AND 5),
    code_window_at TIMESTAMPTZ,
    code_request_count INTEGER NOT NULL DEFAULT 0 CHECK (code_request_count BETWEEN 0 AND 5),
    consumed_at TIMESTAMPTZ,
    CHECK (expires_at > invited_at),
    CHECK (
        (code_nonce IS NULL AND code_digest IS NULL AND code_expires_at IS NULL)
        OR (code_nonce IS NOT NULL AND code_digest IS NOT NULL AND code_expires_at IS NOT NULL)
    )
);
