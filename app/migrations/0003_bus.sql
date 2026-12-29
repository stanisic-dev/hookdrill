-- The event bus (app/relay.py, app/bus_consumers.py). Without HOOKDRILL_BUS_BROKERS all of these stay empty.

-- Transactional outbox: written by the same statement that finishes a delivery, deleted when the bus has it.
CREATE TABLE outbox (
    seq         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id          uuid        NOT NULL DEFAULT gen_random_uuid(), -- consumers recognise a repeated event by it
    key         text        NOT NULL,                           -- the conversation: same key = same partition = in order
    payload     jsonb       NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
-- Every row is deleted within a second. Clean up by number of rows; "20 % of the table" means nothing here.
ALTER TABLE outbox SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 5000);

-- Consumer "audit": one row per finished delivery round, never changed. The event id is the key, so a repeated
-- event has nowhere to go.
CREATE TABLE audit_log (
    id            uuid PRIMARY KEY,
    finished_at   timestamptz NOT NULL,
    delivery_id   uuid        NOT NULL, -- no foreign key: the log outlives the retention of events
    source        text        NOT NULL,
    destination   text        NOT NULL,
    webhook_id    text        NOT NULL, -- the sender's id
    webhook_type  text        NOT NULL,
    conversation  text        NOT NULL,
    status        text        NOT NULL,
    round         int         NOT NULL,
    attempts      int         NOT NULL,
    last_status   int,
    error         text,
    partition     int         NOT NULL, -- where it was read, for comparing with the bus
    "offset"      bigint      NOT NULL
);
CREATE INDEX audit_log_page_idx ON audit_log (finished_at DESC, id DESC);
CREATE INDEX audit_log_webhook_idx ON audit_log (webhook_id);
CREATE INDEX audit_log_delivery_idx ON audit_log (delivery_id);
CREATE INDEX audit_log_conversation_idx ON audit_log (conversation, finished_at DESC, id DESC);

-- Consumer "analytics": sums. "Add 1" done twice is wrong, so the ids that were already counted are kept too, and
-- both tables change in one statement.
CREATE TABLE analytics_minutes (
    minute       timestamptz NOT NULL,
    source       text        NOT NULL,
    destination  text        NOT NULL,
    delivered    bigint      NOT NULL,
    dead         bigint      NOT NULL,
    attempts     bigint      NOT NULL,
    seconds      float8      NOT NULL, -- total time from "webhook received" to "finished"
    PRIMARY KEY (minute, source, destination)
);
CREATE TABLE analytics_seen (
    id       uuid PRIMARY KEY,
    seen_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX analytics_seen_at_idx ON analytics_seen (seen_at);
