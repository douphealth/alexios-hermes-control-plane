-- Inference gateway: every model call is reserved against its budgets before it is made, and
-- recorded afterwards (services/inference.py). Additive only.

CREATE TABLE IF NOT EXISTS inference_attempts (
    attempt_id        uuid PRIMARY KEY,
    run_id            text,
    role              text NOT NULL,
    tier              text NOT NULL,
    provider          text NOT NULL,
    model             text NOT NULL,
    fingerprint       text NOT NULL,
    state             text NOT NULL,
    reason            text,
    reserved_usd      numeric(12, 6),
    reserved_tokens   integer NOT NULL DEFAULT 0,
    input_tokens      integer,
    cached_input_tokens integer,
    output_tokens     integer,
    total_tokens      integer,
    cost_usd          numeric(12, 6),
    cost_basis        text,
    latency_ms        integer,
    provider_request_id text,
    error_class       text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    CONSTRAINT inference_attempts_state CHECK (
        state IN (
            'RESERVED', 'SUCCEEDED', 'FAILED', 'REFUSED', 'CACHE_HIT', 'SHARED_HIT', 'SKIPPED',
            'ABANDONED'
        )
    )
);

CREATE INDEX IF NOT EXISTS inference_attempts_created ON inference_attempts (created_at);
CREATE INDEX IF NOT EXISTS inference_attempts_run ON inference_attempts (run_id);
CREATE INDEX IF NOT EXISTS inference_attempts_role_created ON inference_attempts (role, created_at);
CREATE INDEX IF NOT EXISTS inference_attempts_open ON inference_attempts (state)
    WHERE state = 'RESERVED';

-- Validated structured outputs by request fingerprint (role, model, effort, prompts, schema).
CREATE TABLE IF NOT EXISTS inference_cache (
    fingerprint   text PRIMARY KEY,
    role          text NOT NULL,
    model         text NOT NULL,
    output_json   jsonb NOT NULL,
    attempt_id    uuid,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS inference_cache_expires ON inference_cache (expires_at);

-- Cross-process single-flight: one in-flight provider call per fingerprint.
CREATE TABLE IF NOT EXISTS inference_flights (
    fingerprint   text PRIMARY KEY,
    holder        uuid NOT NULL,
    expires_at    timestamptz NOT NULL
);

-- Incremental evidence: runs whose evidence differs only immaterially can reuse an analysis.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS material_fingerprint text;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS material_signature jsonb;
CREATE INDEX IF NOT EXISTS runs_material_fingerprint ON runs (material_fingerprint, completed_at);
