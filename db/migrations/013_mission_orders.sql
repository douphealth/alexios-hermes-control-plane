-- Approval and immutable work-order creation share one transaction.
CREATE TABLE IF NOT EXISTS mission_orders (
    opportunity_id text PRIMARY KEY REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    proposed_owner text NOT NULL,
    state text NOT NULL CHECK (state IN ('READY_FOR_HANDOFF','OWNERSHIP_REVIEW','CANCELLED')),
    brief jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
