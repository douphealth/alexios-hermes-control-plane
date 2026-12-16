-- API hardening (additive).
-- * Idempotency keys are claimed (PENDING) before any work, in one statement, so two concurrent
--   requests with the same key cannot both dispatch; existing rows are completed responses.
-- * Rate limits live in the database, so every API replica shares one budget per principal.
ALTER TABLE api_idempotency ADD COLUMN IF NOT EXISTS state text NOT NULL DEFAULT 'DONE';
ALTER TABLE api_idempotency ADD COLUMN IF NOT EXISTS claimed_at timestamptz NOT NULL DEFAULT now();
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'api_idempotency_state_check'
    ) THEN
        ALTER TABLE api_idempotency
            ADD CONSTRAINT api_idempotency_state_check CHECK (state IN ('PENDING', 'DONE'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS api_idempotency_created_idx ON api_idempotency(created_at);

CREATE TABLE IF NOT EXISTS api_rate_limits (
    bucket text NOT NULL,
    window_start timestamptz NOT NULL,
    hits integer NOT NULL,
    PRIMARY KEY (bucket, window_start)
);
CREATE INDEX IF NOT EXISTS api_rate_limits_window_idx ON api_rate_limits(window_start);
CREATE INDEX IF NOT EXISTS api_audit_log_at_idx ON api_audit_log(at);
