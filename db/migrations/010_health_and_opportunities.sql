-- Verified integration health and the opportunity lifecycle. Additive only.

-- Latest result of a real probe per integration and scope (services/integration_health.py).
-- Health is never inferred from configured credentials: NOT_CONFIGURED and UNVERIFIED are
-- distinct from VERIFIED, which needs a successful authenticated read or a recent real call.
CREATE TABLE IF NOT EXISTS integration_health (
    integration          text NOT NULL,
    scope                text NOT NULL DEFAULT 'global',
    status               text NOT NULL,
    detail               text,
    checked_at           timestamptz NOT NULL DEFAULT now(),
    latency_ms           integer,
    consecutive_failures integer NOT NULL DEFAULT 0,
    last_verified_at     timestamptz,
    PRIMARY KEY (integration, scope),
    CONSTRAINT integration_health_status CHECK (
        status IN ('VERIFIED', 'DEGRADED', 'FAILED', 'NOT_CONFIGURED', 'UNVERIFIED')
    )
);

-- Opportunities found by deterministic detectors (services/pathways.py), one row per
-- (site, code, target). Lifecycle:
-- DISCOVERED -> EVIDENCE_VERIFIED -> PRIORITIZED -> AUTHORIZED -> EXECUTING -> VALIDATED
--   -> MEASURING -> LEARNED, with REJECTED and SUPERSEDED as exits.
CREATE TABLE IF NOT EXISTS opportunities (
    opportunity_id       text PRIMARY KEY,
    pathway              text NOT NULL,
    code                 text NOT NULL,
    site_id              text NOT NULL,
    target               text NOT NULL,
    title                text NOT NULL,
    state                text NOT NULL,
    reason_codes         jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_ids         jsonb NOT NULL DEFAULT '[]'::jsonb,
    observed             jsonb NOT NULL DEFAULT '{}'::jsonb,
    acceptance_criteria  jsonb NOT NULL DEFAULT '[]'::jsonb,
    impact               numeric(5, 2) NOT NULL,
    uncertainty          numeric(5, 2) NOT NULL,
    risk                 numeric(5, 2) NOT NULL,
    reversibility        numeric(5, 2) NOT NULL,
    time_to_signal_days  integer NOT NULL,
    cost                 numeric(5, 2) NOT NULL,
    priority             numeric(7, 3) NOT NULL,
    first_seen_at        timestamptz NOT NULL DEFAULT now(),
    last_seen_at         timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    decided_by           text,
    decision_note        text,
    CONSTRAINT opportunities_pathway CHECK (pathway IN ('RECOVERY', 'GROWTH', 'MONETIZATION')),
    CONSTRAINT opportunities_state CHECK (
        state IN (
            'DISCOVERED', 'EVIDENCE_VERIFIED', 'PRIORITIZED', 'AUTHORIZED', 'EXECUTING',
            'VALIDATED', 'MEASURING', 'LEARNED', 'REJECTED', 'SUPERSEDED'
        )
    )
);

CREATE INDEX IF NOT EXISTS opportunities_state_priority ON opportunities (state, priority DESC);
CREATE INDEX IF NOT EXISTS opportunities_site ON opportunities (site_id);

CREATE TABLE IF NOT EXISTS opportunity_events (
    id              bigserial PRIMARY KEY,
    opportunity_id  text NOT NULL REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    from_state      text,
    to_state        text NOT NULL,
    actor           text NOT NULL,
    note            text,
    at              timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS opportunity_events_opportunity ON opportunity_events (opportunity_id, at);
