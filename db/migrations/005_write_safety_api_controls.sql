-- Write safety (activities/write_safety.py): atomic reservations, fencing tokens, durable pre-write
-- intents, operator controls and explicit production authorizations. API (api/security.py): scoped
-- idempotency and an audit trail. Idempotent: safe to apply more than once.

CREATE SEQUENCE IF NOT EXISTS write_fencing_seq;

-- One row per resource being written: url:<site>:<canonical url> and site:<site>. A lease is taken
-- with INSERT .. ON CONFLICT DO UPDATE .. WHERE expires_at < now(), so two writers can never hold it.
CREATE TABLE IF NOT EXISTS write_leases (
    resource_key text PRIMARY KEY,
    holder text NOT NULL,
    fencing_token bigint NOT NULL,
    acquired_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

-- The durable record of every write before it is attempted. A write is only ever attempted from
-- RESERVED by the holder of the current fencing token; anything left in WRITING or AMBIGUOUS is
-- reconciled by reading WordPress, never by writing again.
CREATE TABLE IF NOT EXISTS write_intents (
    mutation_id text PRIMARY KEY,
    workflow_id text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('STAGING', 'PRODUCTION_APPROVED')),
    site_id text NOT NULL,
    site_key text NOT NULL,
    canonical_url text NOT NULL,
    target_url text NOT NULL,
    post_id bigint NOT NULL,
    post_type text NOT NULL,
    field text NOT NULL CHECK (field IN ('title', 'content')),
    before_sha256 text NOT NULL,
    intended_sha256 text NOT NULL,
    fencing_token bigint NOT NULL,
    authorization_id bigint,
    state text NOT NULL CHECK (state IN (
        'RESERVED', 'WRITING', 'APPLIED', 'NOT_APPLIED', 'AMBIGUOUS', 'CONFLICT',
        'VALIDATED', 'VALIDATION_FAILED', 'ROLLED_BACK', 'ROLLBACK_CONFLICT', 'ROLLBACK_FAILED',
        'RELEASED'
    )),
    backup_path text,
    detail text,
    attempts integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS write_intents_url_state_idx
    ON write_intents(site_key, canonical_url, state);
CREATE INDEX IF NOT EXISTS write_intents_state_updated_idx
    ON write_intents(state, updated_at);

-- Operator controls read at reservation and again immediately before every write.
-- scope: 'global' (kill switch) or 'site:<site key>'.
CREATE TABLE IF NOT EXISTS control_flags (
    scope text PRIMARY KEY CHECK (scope = 'global' OR scope LIKE 'site:%'),
    paused boolean NOT NULL,
    reason text NOT NULL,
    set_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Explicit production authorizations: a bounded, expiring budget of production mutations for one
-- site (optionally one URL prefix). A PRODUCTION_APPROVED reservation consumes one atomically.
CREATE TABLE IF NOT EXISTS write_authorizations (
    id bigserial PRIMARY KEY,
    site_key text NOT NULL,
    url_prefix text,
    mutation_types text[] NOT NULL DEFAULT ARRAY['TITLE', 'CONTENT'],
    max_mutations integer NOT NULL CHECK (max_mutations BETWEEN 1 AND 100),
    used_mutations integer NOT NULL DEFAULT 0 CHECK (used_mutations >= 0),
    expires_at timestamptz NOT NULL,
    created_by text NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    CHECK (used_mutations <= max_mutations)
);

CREATE INDEX IF NOT EXISTS write_authorizations_site_idx
    ON write_authorizations(site_key, expires_at) WHERE revoked_at IS NULL;

-- API idempotency, scoped to principal + route + client key, with the request hash so a reused key
-- with a different body is rejected instead of silently returning the first answer.
CREATE TABLE IF NOT EXISTS api_idempotency (
    scope_key text PRIMARY KEY,
    request_sha256 text NOT NULL,
    status_code integer NOT NULL,
    response_json jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_audit_log (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    request_id text NOT NULL,
    principal text,
    method text NOT NULL,
    route text NOT NULL,
    status_code integer NOT NULL,
    client_ip text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS api_audit_log_at_idx ON api_audit_log(at DESC);

-- Identical analysis inputs reuse the finished result instead of calling the models again.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS input_fingerprint text;
CREATE INDEX IF NOT EXISTS runs_input_fingerprint_idx
    ON runs(input_fingerprint, completed_at DESC) WHERE input_fingerprint IS NOT NULL;

-- Provider spend, only when MODEL_PRICING_JSON prices the model (NULL = unpriced, never 0).
ALTER TABLE agent_results ADD COLUMN IF NOT EXISTS cost_usd numeric(14, 6);
