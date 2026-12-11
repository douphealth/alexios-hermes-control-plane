-- Evidence lineage: what each run's models actually saw, stored once per content-addressed id.
CREATE TABLE IF NOT EXISTS evidence_items (
    evidence_id text PRIMARY KEY,
    source text NOT NULL,
    site_id text,
    kind text,
    payload_hash text,
    summary text NOT NULL,
    payload jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS evidence_items_site_seen_idx
    ON evidence_items(site_id, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS run_evidence (
    run_id text NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    evidence_id text NOT NULL REFERENCES evidence_items(evidence_id),
    PRIMARY KEY (run_id, evidence_id)
);

CREATE INDEX IF NOT EXISTS run_evidence_evidence_idx ON run_evidence(evidence_id);

-- Daily model spend is summed from priced agent results.
CREATE INDEX IF NOT EXISTS agent_results_created_idx ON agent_results(created_at);
