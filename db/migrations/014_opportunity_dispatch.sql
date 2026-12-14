-- Opportunity routing to the engine that owns the work, and measurement holdouts. Additive only.
--
-- The portfolio's ownership contract (douphealth/aeo-optimization contracts/ownership.yaml) names
-- one writer per scope, and Hermes is not one. An opportunity therefore carries the scope its work
-- belongs to and the engine that owns that scope; once a person authorizes it, Hermes hands it to
-- that engine's own queue (services/dispatch.py) and reads the engine's edit log to see it done.
-- Hermes writes nothing to another engine or repository: every column here is Hermes's own record.
--
-- dispatch_state:
--   NOT_DISPATCHED      nothing handed over (no owner known, Hermes's own, or not yet authorized)
--   DISPATCHED          matched to the owner's own queue item (dispatch_ref names it)
--   NEEDS_OWNER_ACTION  the owner has no matching queue item; a person must ask the owner
--   COMPLETED_BY_OWNER  the owner's edit log shows the work done (completed_ref names the edit)
--   HELD_OUT            drawn into the measurement holdout at first detection: never authorized
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS scope text;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS owner_engine text;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS dispatch_state text NOT NULL
    DEFAULT 'NOT_DISPATCHED';
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS dispatched_at timestamptz;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS dispatch_ref text;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS completed_at timestamptz;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS completed_ref text;
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS holdout boolean NOT NULL DEFAULT false;
-- When the opportunity took part in the holdout draw, in either arm. NULL: never drawn (detected
-- before this migration, or with HOLDOUT_FRACTION 0), so it is outside the holdout comparison:
-- holdout=false alone does not mean "randomized to be worked on".
ALTER TABLE opportunities ADD COLUMN IF NOT EXISTS holdout_at timestamptz;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'opportunities_dispatch_state'
    ) THEN
        ALTER TABLE opportunities ADD CONSTRAINT opportunities_dispatch_state CHECK (
            dispatch_state IN (
                'NOT_DISPATCHED', 'DISPATCHED', 'NEEDS_OWNER_ACTION', 'COMPLETED_BY_OWNER',
                'HELD_OUT'
            )
        );
    END IF;
    -- A holdout is HELD_OUT and nothing else, and never reaches AUTHORIZED or any later state:
    -- the database refuses it even if application code tried.
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'opportunities_holdout_never_acted_on'
    ) THEN
        ALTER TABLE opportunities ADD CONSTRAINT opportunities_holdout_never_acted_on CHECK (
            holdout = (dispatch_state = 'HELD_OUT')
            AND (NOT holdout OR state IN (
                'DISCOVERED', 'EVIDENCE_VERIFIED', 'PRIORITIZED', 'REJECTED', 'SUPERSEDED'
            ))
        );
    END IF;
END
$$;

-- Each analysis run routes and checks the authorized opportunities still waiting on an owner.
CREATE INDEX IF NOT EXISTS opportunities_dispatch_pending
    ON opportunities (dispatch_state, site_id) WHERE state = 'AUTHORIZED';
