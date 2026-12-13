-- Do not infer opportunity attribution from a matching URL.
-- Each explicit execution belongs to at most one opportunity, and vice versa.
-- Old mutations intentionally remain unlinked; never invent historical attribution.
CREATE TABLE IF NOT EXISTS opportunity_mutations (
    opportunity_id text PRIMARY KEY REFERENCES opportunities(opportunity_id),
    mutation_id text NOT NULL UNIQUE REFERENCES autonomous_mutations(mutation_id),
    linked_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS opportunities_incident_lookup
    ON opportunities (site_id, code, target, first_seen_at DESC);
