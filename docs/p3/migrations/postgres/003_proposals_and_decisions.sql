-- Предложения агента анализа и решения оператора (практика 8, п. 8.4).
-- Аддитивная миграция: таблицы jobs и job_events не изменяются.

CREATE TABLE job_proposals (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs (id),
    attempt INTEGER NOT NULL CHECK (attempt >= 0 AND attempt <= 3),
    status TEXT NOT NULL CHECK (status IN ('pending_decision', 'accepted', 'rejected')),
    action TEXT NOT NULL CHECK (action IN (
        'check_delivery', 'retry_manually', 'verify_recipient', 'escalate_provider', 'no_action'
    )),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    evidence_json TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (job_id, attempt)
);

CREATE INDEX idx_job_proposals_job ON job_proposals (job_id, attempt);

CREATE TABLE proposal_decisions (
    proposal_id TEXT PRIMARY KEY REFERENCES job_proposals (id),
    decision TEXT NOT NULL CHECK (decision IN ('accept', 'reject')),
    comment TEXT NOT NULL CHECK (length(trim(comment)) > 0),
    decided_at TIMESTAMPTZ NOT NULL
);
