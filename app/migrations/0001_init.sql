-- One webhook in = one row in events (never changed afterwards).
-- One event x one destination = one row in deliveries (the state machine).
-- One try of one delivery = one row in delivery_attempts (the history).

CREATE TABLE sources (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name         text        NOT NULL,              -- the {name} in POST /webhooks/{name}
    kind         text        NOT NULL CHECK (kind IN ('generic', 'standard', 'github', 'stripe', 'shopify')),
    -- Encrypted (see app/crypto.py): HMAC needs the original secret, so a hash is not possible here.
    secret       text        NOT NULL,
    -- The previous secret stays valid during a rotation, until it is cleared.
    secret_old   text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    archived_at  timestamptz
);
CREATE UNIQUE INDEX sources_name_uq ON sources (name) WHERE archived_at IS NULL;

CREATE TABLE destinations (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text        NOT NULL,
    kind          text        NOT NULL CHECK (kind IN ('http', 'triage')),
    url           text,                              -- only for kind = 'http'
    secret        text        NOT NULL,              -- encrypted; signs outgoing requests
    timeout_s     real        NOT NULL DEFAULT 15 CHECK (timeout_s BETWEEN 1 AND 30),
    max_attempts  int         NOT NULL DEFAULT 12 CHECK (max_attempts BETWEEN 1 AND 30),
    created_at    timestamptz NOT NULL DEFAULT now(),
    archived_at   timestamptz,
    CHECK ((kind = 'http') = (url IS NOT NULL))
);
CREATE UNIQUE INDEX destinations_name_uq ON destinations (name) WHERE archived_at IS NULL;

-- Which source is forwarded where. Several destinations per source = fan-out.
CREATE TABLE routes (
    source_id       uuid NOT NULL REFERENCES sources (id),
    destination_id  uuid NOT NULL REFERENCES destinations (id),
    PRIMARY KEY (source_id, destination_id)
);

CREATE TABLE events (
    id           uuid PRIMARY KEY,
    source_id    uuid        NOT NULL REFERENCES sources (id),
    external_id  text        NOT NULL,               -- the sender's id for this event
    type         text        NOT NULL,
    headers      jsonb       NOT NULL,               -- only headers worth forwarding, never cookies or auth
    body         bytea       NOT NULL,               -- exact bytes: re-encoding JSON would break signatures
    trace_id     text,
    received_at  timestamptz NOT NULL DEFAULT now(),
    -- Idempotency: the same event sent twice by the same source is stored once.
    CONSTRAINT events_source_external_uq UNIQUE (source_id, external_id)
);
CREATE INDEX events_page_idx ON events (received_at DESC, id DESC);

CREATE TABLE deliveries (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id         uuid        NOT NULL REFERENCES events (id) ON DELETE CASCADE,
    destination_id   uuid        NOT NULL REFERENCES destinations (id),
    status           text        NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'queued', 'delivering', 'retrying', 'delivered', 'dead')),
    round            int         NOT NULL DEFAULT 1, -- +1 on every manual replay
    attempts         int         NOT NULL DEFAULT 0, -- tries in the current round
    next_attempt_at  timestamptz,                    -- for 'retrying': not before this moment
    -- Fencing token: a new value on every claim. Every result must present it, so a worker that was
    -- too slow and lost its claim cannot overwrite the result of the worker that took over.
    lease            uuid,
    lease_until      timestamptz,
    last_error       text,
    last_status      int,                            -- last HTTP status from the destination
    result           jsonb,                          -- only for kind = 'triage'
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz,
    CONSTRAINT deliveries_event_destination_uq UNIQUE (event_id, destination_id)
);
CREATE INDEX deliveries_page_idx ON deliveries (created_at DESC, id DESC);
CREATE INDEX deliveries_status_page_idx ON deliveries (status, created_at DESC, id DESC);
CREATE INDEX deliveries_destination_page_idx ON deliveries (destination_id, created_at DESC, id DESC);
-- The reconciler only scans unfinished deliveries.
CREATE INDEX deliveries_open_idx ON deliveries (status, updated_at)
    WHERE status IN ('pending', 'queued', 'delivering', 'retrying');

CREATE TABLE delivery_attempts (
    delivery_id    uuid        NOT NULL REFERENCES deliveries (id) ON DELETE CASCADE,
    round          int         NOT NULL,
    attempt        int         NOT NULL,
    lease          uuid        NOT NULL,
    -- started:   written before the call; still 'started' later means the call is running right now
    -- success / failed: the call ended and its result counted
    -- abandoned: the worker died or lost its lease; the destination MAY have received the request
    -- late:      the call did end, but after another worker took over; its result was not used
    -- skipped:   no request was sent
    outcome        text        NOT NULL DEFAULT 'started'
                   CHECK (outcome IN ('started', 'success', 'failed', 'abandoned', 'late', 'skipped')),
    worker         text        NOT NULL,
    status_code    int,
    error          text,
    response_body  text,                             -- first bytes of the answer, for debugging
    started_at     timestamptz NOT NULL DEFAULT now(),
    duration_ms    int,
    PRIMARY KEY (delivery_id, round, attempt)
);

CREATE TABLE api_keys (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name          text        NOT NULL,
    prefix        text        NOT NULL,              -- first characters, so people can tell keys apart
    key_hash      bytea       NOT NULL UNIQUE,       -- SHA-256; the key itself is shown once and never stored
    scopes        text[]      NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_used_at  timestamptz,
    revoked_at    timestamptz
);
