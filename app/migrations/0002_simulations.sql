-- Reports of the resilience simulator (app/simulator.py). The webhook secret of a run is never stored.
CREATE TABLE simulations (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    url          text        NOT NULL,
    kind         text        NOT NULL,
    status       text        NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'passed', 'failed', 'error')),
    report       jsonb,
    error        text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz
);
CREATE INDEX simulations_page_idx ON simulations (created_at DESC, id DESC);
-- One run at a time in the whole installation, however many API processes there are.
CREATE UNIQUE INDEX simulations_one_running ON simulations ((true)) WHERE status = 'running';
