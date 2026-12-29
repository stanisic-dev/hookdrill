-- The example has its own database: Hookdrill itself needs neither pgvector nor any of these tables.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS articles (
    id        text PRIMARY KEY,
    title     text NOT NULL,
    body      text NOT NULL,
    sha256    text NOT NULL,          -- of title and body: only changed articles are embedded again
    model     text NOT NULL,          -- vectors of two models cannot be compared
    embedding vector(384) NOT NULL,
    words     tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', body), 'B')) STORED
);
-- No index on `embedding`: comparing with every row takes about a millisecond for 50 articles and is exact. An HNSW
-- index is approximate and pays off from some ten thousand rows on.
CREATE INDEX IF NOT EXISTS articles_words ON articles USING gin (words);
