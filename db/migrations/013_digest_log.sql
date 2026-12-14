-- Daily digest delivery log (services/digest.py). Additive only.
-- At most one digest per UTC day per Telegram chat: a delivery claims (digest_day, chat_id) before
-- it sends. SENDING = claimed, send in progress (a crash here is never re-sent: at most once);
-- SENT = Telegram accepted it; UNKNOWN = the request may have reached Telegram (timeout), so it is
-- not re-sent either. A send Telegram refused, or that never left, releases the claim for a retry.
CREATE TABLE IF NOT EXISTS digest_log (
    digest_day      date NOT NULL,
    chat_id         bigint NOT NULL,
    status          text NOT NULL,
    message_sha256  text NOT NULL,
    workflow_id     text,
    detail          text,
    claimed_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    PRIMARY KEY (digest_day, chat_id),
    CONSTRAINT digest_log_status CHECK (status IN ('SENDING', 'SENT', 'UNKNOWN')),
    CONSTRAINT digest_log_sha256 CHECK (message_sha256 ~ '^[0-9a-f]{64}$')
);
