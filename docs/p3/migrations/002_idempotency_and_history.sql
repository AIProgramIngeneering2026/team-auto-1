-- Идемпотентность создания (ADR-0002) и история переходов Job (практика 4, п. 4 и 5).
--
-- Раннер миграций сам открывает транзакцию и записывает версию в schema_migrations:
-- внутри файла BEGIN/COMMIT не нужны.

-- Ключ идемпотентности и SHA-256 канонического тела запроса.
-- NULL допустим только у Job, созданных до этой миграции: в SQLite уникальный
-- индекс пропускает несколько NULL, а API всегда записывает ключ.
ALTER TABLE jobs ADD COLUMN idempotency_key TEXT
    CHECK (idempotency_key IS NULL OR length(idempotency_key) BETWEEN 1 AND 128);
ALTER TABLE jobs ADD COLUMN request_hash TEXT
    CHECK (request_hash IS NULL OR length(request_hash) = 64);

-- Область ключа в v1 глобальная; гонку двух одинаковых запросов решает этот индекс.
CREATE UNIQUE INDEX idx_jobs_idempotency_key ON jobs (idempotency_key);

-- История: одна строка на каждый переход Job. Пишется в той же транзакции,
-- что и смена состояния в jobs: применяются обе записи или ни одна.
CREATE TABLE job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs (id),
    from_state TEXT CHECK (from_state IS NULL OR from_state IN
        ('accepted', 'sending', 'delivered', 'undelivered', 'cancelled')),
    to_state TEXT NOT NULL CHECK (to_state IN
        ('accepted', 'sending', 'delivered', 'undelivered', 'cancelled')),
    event TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK (attempt >= 0 AND attempt <= 3),
    error TEXT,
    provider_message_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_job_events_job ON job_events (job_id, id);
