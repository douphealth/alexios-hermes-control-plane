-- Missing Search Console data is not zero (activities/outcomes.py).
-- Metrics become nullable (NULL = not reported), and each measurement records why: OK, NO_PAGE_DATA,
-- INCOMPLETE_WINDOW. Rows written before this migration are labelled LEGACY_ZERO_FILLED: their zeros may be
-- missing data and their baselines ended on non-final days. Idempotent: safe to run on every deploy.
ALTER TABLE autonomous_measurements
    ALTER COLUMN clicks DROP NOT NULL,
    ALTER COLUMN clicks DROP DEFAULT,
    ALTER COLUMN impressions DROP NOT NULL,
    ALTER COLUMN impressions DROP DEFAULT,
    ALTER COLUMN ctr DROP NOT NULL,
    ALTER COLUMN ctr DROP DEFAULT,
    ALTER COLUMN position DROP NOT NULL,
    ALTER COLUMN position DROP DEFAULT,
    ALTER COLUMN baseline_clicks DROP NOT NULL,
    ALTER COLUMN baseline_clicks DROP DEFAULT,
    ALTER COLUMN baseline_impressions DROP NOT NULL,
    ALTER COLUMN baseline_impressions DROP DEFAULT,
    ALTER COLUMN baseline_ctr DROP NOT NULL,
    ALTER COLUMN baseline_ctr DROP DEFAULT,
    ALTER COLUMN baseline_position DROP NOT NULL,
    ALTER COLUMN baseline_position DROP DEFAULT,
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'LEGACY_ZERO_FILLED',
    ADD COLUMN IF NOT EXISTS baseline_status text NOT NULL DEFAULT 'LEGACY_ZERO_FILLED',
    ADD COLUMN IF NOT EXISTS days_reported integer;

-- New rows must say what they are.
ALTER TABLE autonomous_measurements
    ALTER COLUMN status DROP DEFAULT,
    ALTER COLUMN baseline_status DROP DEFAULT;
