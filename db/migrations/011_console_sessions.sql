-- Operator console sessions (api/security.py, api/web.py). Additive only.
-- A browser signs in once with an API token; the server keeps only the SHA-256 of the random
-- 32-byte session id (the cookie value is never stored). token_ref binds the session to the
-- configured token digest it was opened with, so rotating or removing that token in
-- API_TOKENS_JSON ends the session. Sessions expire 12 hours after sign-in, or when revoked.
CREATE TABLE IF NOT EXISTS console_sessions (
    id_sha256    text PRIMARY KEY,
    principal    text NOT NULL,
    scopes       text[] NOT NULL,
    csrf_token   text NOT NULL,
    token_ref    text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    CONSTRAINT console_sessions_id_sha256 CHECK (id_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT console_sessions_expiry CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS console_sessions_expires_idx ON console_sessions(expires_at);
