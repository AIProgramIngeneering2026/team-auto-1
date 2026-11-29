"""Реализация JobRepository поверх SQLite.

Схема БД создаётся исключительно миграциями (notifications.storage.migrations),
репозиторий никогда не вызывает CREATE TABLE.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from notifications.errors import InvalidTransitionError, JobNotFoundError
from notifications.job import Job, JobState
from notifications.repository import JobRepository


class SQLiteJobRepository(JobRepository):
    """Персистентное хранилище Job в SQLite с атомарными переходами."""

    def __init__(self, db_path: str | Path) -> None:
        raw_path = str(db_path)
        if raw_path == ":memory:":
            raise ValueError(
                "SQLiteJobRepository требует путь к файлу БД, а не ':memory:' "
                "(для тестов в памяти используйте InMemoryJobRepository или tmp_path)"
            )
        self._db_path = raw_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            isolation_level=None,  # ручное управление BEGIN IMMEDIATE / COMMIT
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Атомарная транзакция записи (удобная точка расширения для п. 4 и п. 5)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT")
        finally:
            conn.close()

    def ping(self) -> None:
        """Проверка доступности БД и наличия таблицы jobs (для /healthz)."""
        conn = self._connect()
        try:
            conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
        finally:
            conn.close()

    def add(self, job: Job) -> None:
        try:
            with self._transaction() as conn:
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
        except sqlite3.IntegrityError:
            raise ValueError(f"Job с id {job.id!r} уже существует") from None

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
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)

            job = self._row_to_job(row)
            try:
                job.start_sending()  # правило перехода живёт в Job
            except InvalidTransitionError:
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
                return None
            return job

    def cancel(self, job_id: str) -> Job:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)

            job = self._row_to_job(row)
            prev_state = job.state.value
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
                raise InvalidTransitionError(
                    from_state=prev_state,
                    to_state=JobState.CANCELLED.value,
                    event="cancel",
                )
            return job

    def save(self, job: Job) -> None:
        with self._transaction() as conn:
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
                raise JobNotFoundError(job.id)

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
