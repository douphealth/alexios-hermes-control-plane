-- Write-path hardening (additive).
-- * backup_json: the pre-write snapshot stored with the intent, so rollback does not depend on a
--   file volume surviving.
-- * change_lock_*: the AXIOM site lock (protocol axiom-cc v1) taken for a production write, and
--   whether it was given back. An unresolved write keeps the site locked for every agent.
-- * conditional_write: whether WordPress confirmed the hermes-cw precondition on the write.
ALTER TABLE write_intents ADD COLUMN IF NOT EXISTS backup_json jsonb;
ALTER TABLE write_intents ADD COLUMN IF NOT EXISTS change_lock_site text;
ALTER TABLE write_intents ADD COLUMN IF NOT EXISTS change_lock_seq integer;
ALTER TABLE write_intents ADD COLUMN IF NOT EXISTS change_lock_released_at timestamptz;
ALTER TABLE write_intents ADD COLUMN IF NOT EXISTS conditional_write boolean;

CREATE INDEX IF NOT EXISTS write_intents_site_created_idx
    ON write_intents(site_key, created_at);
CREATE INDEX IF NOT EXISTS write_intents_change_lock_open_idx
    ON write_intents(change_lock_site)
    WHERE change_lock_seq IS NOT NULL AND change_lock_released_at IS NULL;
