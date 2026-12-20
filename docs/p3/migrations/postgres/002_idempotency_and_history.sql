ALTER TABLE jobs ADD COLUMN idempotency_key TEXT
    CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128);
ALTER TABLE jobs ADD COLUMN request_hash TEXT
    CHECK (request_hash IS NULL OR length(request_hash) = 64);

CREATE UNIQUE INDEX idx_jobs_idempotency_key ON jobs (idempotency_key);

CREATE TABLE job_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs (id),
    from_state TEXT CHECK (from_state IS NULL OR from_state IN
        ('accepted', 'sending', 'delivered', 'undelivered', 'cancelled')),
    to_state TEXT NOT NULL CHECK (to_state IN
        ('accepted', 'sending', 'delivered', 'undelivered', 'cancelled')),
    event TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt >= 0 AND attempt <= 3),
    error TEXT,
    provider_message_id TEXT,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX idx_job_events_job ON job_events (job_id, id);
