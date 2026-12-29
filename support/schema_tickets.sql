CREATE TABLE IF NOT EXISTS tickets (
    id         text PRIMARY KEY,          -- the webhook-id: the same webhook twice is one ticket
    email      text,
    subject    text NOT NULL,
    body       text NOT NULL,
    status     text NOT NULL DEFAULT 'working' CHECK (status IN ('working', 'waiting', 'sent', 'escalated')),
    decision   jsonb,                     -- what a person decided; kept before anything is done with it
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS replies (      -- stands in for the mail system of the shop
    ticket_id  text PRIMARY KEY REFERENCES tickets(id),
    text       text NOT NULL,
    sent_at    timestamptz NOT NULL DEFAULT now()
);
