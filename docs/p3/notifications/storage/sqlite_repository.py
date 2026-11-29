"""Реализация JobRepository поверх SQLite.

Схема БД создаётся исключительно миграциями (notifications.storage.migrations),
репозиторий никогда не вызывает CREATE TABLE.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from notifications.errors import InvalidTransitionError, JobNotFoundError
from notifications.job import Job, JobState
from notifications.repository import JobRepository


class SQLiteJobRepository(JobRepository):
    """Персистентное хранилище Job в SQLite с атомарными переходами."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            isolation_level=None,  # ручное управление BEGIN IMMEDIATE / COMMIT
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def ping(self) -> None:
        """Проверка доступности БД и наличия таблицы jobs (для /healthz)."""
        conn = self._connect()
        try:
            conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
        finally:
            conn.close()

    def add(self, job: Job) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO jobs (
                        id, channel, recipient, text, state,
                        attempts, error, provider_message_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.id,
                        job.channel,
                        job.recipient,
                        job.text,
                        job.state.value,
                        job.attempts,
                        job.error,
                        job.provider_message_id,
                        job.created_at.isoformat(),
                        job.updated_at.isoformat(),
                    ),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                raise ValueError(f"Job с id {job.id!r} уже существует") from None
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def get(self, job_id: str) -> Job:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            return self._row_to_job(row)
        finally:
            conn.close()

    def start_sending(self, job_id: str) -> Job | None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise JobNotFoundError(job_id)

                job = self._row_to_job(row)
                try:
                    job.start_sending()  # правило перехода живёт в Job
                except InvalidTransitionError:
                    conn.execute("ROLLBACK")
                    return None

                cursor = conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?, attempts = ?, updated_at = ?
                    WHERE id = ? AND state = 'accepted'
                    """,
                    (
                        job.state.value,
                        job.attempts,
                        job.updated_at.isoformat(),
                        job.id,
                    ),
                )
                if cursor.rowcount == 0:
                    conn.execute("ROLLBACK")
                    return None

                conn.execute("COMMIT")
                return job
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def cancel(self, job_id: str) -> Job:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise JobNotFoundError(job_id)

                job = self._row_to_job(row)
                job.cancel()  # не из accepted -> InvalidTransitionError

                cursor = conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?, updated_at = ?
                    WHERE id = ? AND state = 'accepted'
                    """,
                    (
                        job.state.value,
                        job.updated_at.isoformat(),
                        job.id,
                    ),
                )
                if cursor.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise InvalidTransitionError(
                        from_state=job.state.value,
                        to_state=JobState.CANCELLED.value,
                        event="cancel",
                    )

                conn.execute("COMMIT")
                return job
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def save(self, job: Job) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?, attempts = ?, error = ?,
                        provider_message_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        job.state.value,
                        job.attempts,
                        job.error,
                        job.provider_message_id,
                        job.updated_at.isoformat(),
                        job.id,
                    ),
                )
                if cursor.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise JobNotFoundError(job.id)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def find_by_state(self, state: JobState) -> list[Job]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE state = ?",
                (state.value,),
            ).fetchall()
            return [self._row_to_job(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Job:
        return Job._rehydrate(
            job_id=row["id"],
            channel=row["channel"],
            recipient=row["recipient"],
            text=row["text"],
            state=JobState(row["state"]),
            attempts=row["attempts"],
            error=row["error"],
            provider_message_id=row["provider_message_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
