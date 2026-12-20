"""Хранение Job и истории переходов в PostgreSQL."""

from datetime import timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row

from notifications.errors import (
    IdempotencyConflictError,
    InvalidTransitionError,
    JobNotFoundError,
)
from notifications.job import Job, JobState
from notifications.repository import JobRepository

Row = dict[str, Any]
Connection = psycopg.Connection[Row]

INSERT_JOB = """
    INSERT INTO jobs (id, channel, recipient, text, state, attempts, error,
                      provider_message_id, created_at, updated_at, idempotency_key, request_hash)
    VALUES (%(id)s, %(channel)s, %(recipient)s, %(text)s, %(state)s, %(attempts)s,
            %(error)s, %(provider_message_id)s, %(created_at)s, %(updated_at)s,
            %(idempotency_key)s, %(request_hash)s)
    ON CONFLICT DO NOTHING
"""
INSERT_EVENT = """
    INSERT INTO job_events (job_id, from_state, to_state, event, attempt, error,
                            provider_message_id, created_at)
    VALUES (%(job_id)s, %(from_state)s, %(to_state)s, %(event)s, %(attempt)s,
            %(error)s, %(provider_message_id)s, %(created_at)s)
"""
HISTORY = """
    SELECT job_id, from_state, to_state, event, attempt, error, provider_message_id, created_at
    FROM job_events WHERE job_id = %s ORDER BY id
"""


def restore(row: Row) -> Job:
    return Job._rehydrate(
        job_id=row["id"], channel=row["channel"], recipient=row["recipient"],
        text=row["text"], state=JobState(row["state"]), attempts=row["attempts"],
        error=row["error"], provider_message_id=row["provider_message_id"],
        created_at=row["created_at"].astimezone(timezone.utc),
        updated_at=row["updated_at"].astimezone(timezone.utc),
    )


def _record(conn: Connection, job: Job, previous: str | None, event: str) -> None:
    conn.execute(INSERT_EVENT, {
        "job_id": job.id, "from_state": previous, "to_state": job.state.value,
        "event": event, "attempt": job.attempts, "error": job.error,
        "provider_message_id": job.provider_message_id, "created_at": job.updated_at,
    })


class PostgresJobRepository(JobRepository):
    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> Connection:
        # Одна транзакция и свежее соединение на операцию, в том числе после сбоя.
        return psycopg.connect(self._url, row_factory=dict_row, connect_timeout=3)

    def ping(self) -> None:
        with self._connect() as conn:
            conn.execute("SET LOCAL statement_timeout = '2s'")
            conn.execute("""
                SELECT j.idempotency_key, j.request_hash, e.job_id
                FROM jobs j JOIN job_events e ON e.job_id = j.id LIMIT 0
            """)
            mode = conn.execute("SHOW transaction_read_only").fetchone()
            if mode["transaction_read_only"] == "on":
                raise RuntimeError("БД доступна только для чтения")

    def add(self, job: Job) -> None:
        self._insert(job, None, None)

    def add_idempotent(
        self, job: Job, idempotency_key: str, request_hash: str
    ) -> tuple[Job, bool]:
        return self._insert(job, idempotency_key, request_hash)

    def _insert(self, job: Job, key: str | None, request_hash: str | None) -> tuple[Job, bool]:
        with self._connect() as conn:
            result = conn.execute(INSERT_JOB, {
                "id": job.id, "channel": job.channel, "recipient": job.recipient,
                "text": job.text, "state": job.state.value, "attempts": job.attempts,
                "error": job.error, "provider_message_id": job.provider_message_id,
                "created_at": job.created_at, "updated_at": job.updated_at,
                "idempotency_key": key, "request_hash": request_hash,
            })
            if result.rowcount:
                _record(conn, job, None, "created")
                return job, True

            # После ожидания уникального индекса новый SELECT видит победителя.
            if key is None:
                raise ValueError("Job с таким id уже существует")
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key = %s", (key,)
            ).fetchone()
            if row is None:
                raise ValueError("Job с таким id уже существует")
            if row["request_hash"] != request_hash:
                raise IdempotencyConflictError(key)
            return restore(row), False

    @staticmethod
    def _load(conn: Connection, job_id: str, *, lock: bool = False) -> Job:
        query = "SELECT * FROM jobs WHERE id = %s"
        if lock:
            query += " FOR UPDATE"
        row = conn.execute(query, (job_id,)).fetchone()
        if row is None:
            raise JobNotFoundError(job_id)
        return restore(row)

    def get(self, job_id: str) -> Job:
        with self._connect() as conn:
            return self._load(conn, job_id)

    def find_by_state(self, state: JobState) -> list[Job]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE state = %s", (state.value,))
            return [restore(row) for row in rows]

    @staticmethod
    def _update(conn: Connection, job: Job, previous: JobState, event: str) -> None:
        # Вызывается под блокировкой строки до фиксации обоих изменений.
        conn.execute("""
            UPDATE jobs SET state = %s, attempts = %s, error = %s,
                            provider_message_id = %s, updated_at = %s WHERE id = %s
        """, (job.state.value, job.attempts, job.error, job.provider_message_id,
              job.updated_at, job.id))
        _record(conn, job, previous.value, event)

    def start_sending(self, job_id: str) -> Job | None:
        with self._connect() as conn:
            job = self._load(conn, job_id, lock=True)
            if job.state is not JobState.ACCEPTED:
                return None
            job.start_sending()
            self._update(conn, job, JobState.ACCEPTED, "start_sending")
            return job

    def cancel(self, job_id: str) -> Job:
        with self._connect() as conn:
            job = self._load(conn, job_id, lock=True)
            job.cancel()
            self._update(conn, job, JobState.ACCEPTED, "cancel")
            return job

    def save(self, job: Job) -> None:
        with self._connect() as conn:
            old = self._load(conn, job.id, lock=True)
            if (old.state, old.attempts, old.error, old.provider_message_id) == (
                job.state, job.attempts, job.error, job.provider_message_id
            ):
                return
            if old.state is not JobState.SENDING or job.attempts < old.attempts:
                raise InvalidTransitionError(old.state.value, job.state.value, "save")
            if job.state is JobState.SENDING:
                event = "retry"
            elif job.state is JobState.DELIVERED:
                event = "delivered"
            else:
                event = "interrupted" if job.error == "interrupted" else "failed"
            self._update(conn, job, old.state, event)

    def history(self, job_id: str) -> list[Row]:
        with self._connect() as conn:
            rows = conn.execute(HISTORY, (job_id,)).fetchall()
            for row in rows:
                del row["job_id"]
                row["created_at"] = row["created_at"].astimezone(timezone.utc).isoformat()
            return rows
