-- Applied at startup; idempotent.
CREATE TABLE IF NOT EXISTS events (
    id           uuid PRIMARY KEY,
    source       text        NOT NULL,
    external_id  text        NOT NULL,
    type         text        NOT NULL,
    payload      jsonb       NOT NULL,
    status       text        NOT NULL CHECK (status IN ('received','queued','processing','retrying','done','dead')),
    attempts     int         NOT NULL DEFAULT 0,
    last_error   text,
    result       jsonb,
    trace_id     text,
    -- Fencing token: a new value on every claim. Every later state change must present it, so a
    -- worker that lost its claim (it was too slow and another worker took over) cannot overwrite it.
    lease        uuid,
    received_at  timestamptz NOT NULL DEFAULT now(),
    queued_at    timestamptz,
    started_at   timestamptz,
    finished_at  timestamptz,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    -- Idempotency: the sender's event id is unique per source, so a re-delivered webhook is a no-op.
    CONSTRAINT events_source_external_uq UNIQUE (source, external_id)
);
ALTER TABLE events ADD COLUMN IF NOT EXISTS lease uuid;
-- When a 'retrying' event may run again. Redis wakes it up, but this column decides.
ALTER TABLE events ADD COLUMN IF NOT EXISTS next_attempt_at timestamptz;
DROP INDEX IF EXISTS events_status_received_idx;
-- The reconciler scans only unfinished events; done/dead rows stay out of this index.
CREATE INDEX IF NOT EXISTS events_open_idx ON events (status, updated_at) WHERE status IN ('received','queued','retrying','processing');
