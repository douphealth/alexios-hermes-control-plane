-- Learning: matched-control difference-in-differences results (services/causal.py), cached so the
-- API and the console read rows instead of recomputing, and the calibration pathways priorities
-- read (services/calibration.py). Additive only: older code ignores both tables.

-- One row per daily computation (kept: the latest 60). `report` is the whole cached result
-- (coverage, groups, holdouts, sources); status PARTIAL means an edit-log source could not be
-- read, so control eligibility was not verifiable and calibration was left as it was.
CREATE TABLE IF NOT EXISTS learning_runs (
    run_id       bigserial PRIMARY KEY,
    computed_at  timestamptz NOT NULL DEFAULT now(),
    method       text NOT NULL,
    status       text NOT NULL,
    report       jsonb NOT NULL DEFAULT '{}'::jsonb,
    error        text,
    CONSTRAINT learning_runs_status CHECK (status IN ('OK', 'PARTIAL', 'FAILED'))
);

CREATE INDEX IF NOT EXISTS learning_runs_computed ON learning_runs (computed_at DESC);

-- Current calibration, replaced as a whole by each OK run. Effects are clicks per week (DiD);
-- effect_* and multiplier are NULL when n < MIN_N (missing is not zero; the prior stands).
-- engine is '' for opportunity codes.
CREATE TABLE IF NOT EXISTS learning_calibration (
    dimension      text NOT NULL,
    engine         text NOT NULL DEFAULT '',
    group_key      text NOT NULL,
    window_weeks   integer NOT NULL,
    n              integer NOT NULL,
    effect_mean    double precision,
    effect_low     double precision,
    effect_high    double precision,
    verdict        text NOT NULL,
    baseline_mean  double precision,
    multiplier     double precision,
    run_id         bigint REFERENCES learning_runs(run_id) ON DELETE SET NULL,
    computed_at    timestamptz NOT NULL,
    method         text NOT NULL,
    PRIMARY KEY (dimension, engine, group_key, window_weeks),
    CONSTRAINT learning_calibration_dimension CHECK (
        dimension IN ('engine_kind', 'opportunity_code')
    ),
    CONSTRAINT learning_calibration_window CHECK (window_weeks IN (1, 2, 4)),
    CONSTRAINT learning_calibration_n CHECK (n >= 0),
    CONSTRAINT learning_calibration_multiplier CHECK (
        multiplier IS NULL OR (multiplier >= 0.5 AND multiplier <= 2.0)
    )
);
