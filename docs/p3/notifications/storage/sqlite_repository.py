"""Реализация JobRepository поверх SQLite.

Схема БД создаётся исключительно миграциями (notifications.storage.migrations),
репозиторий никогда не вызывает CREATE TABLE.

Каждая запись, меняющая Job, делается ОДНОЙ транзакцией вместе с записью в
историю ``job_events`` (практика 4, п. 5): применяются обе или ни одна.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from notifications.errors import (
    IdempotencyConflictError,
    InvalidTransitionError,
    JobNotFoundError,
)
from notifications.job import TERMINAL_STATES, Job, JobState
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
        """Атомарная транзакция записи: любое исключение откатывает всё."""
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

    # ------------------------------------------------------------------
    # Запись истории и вставка Job (внутри транзакции вызывающего)
    # ------------------------------------------------------------------

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection, job: Job, from_state: str | None, event: str
    ) -> None:
        """Одна строка истории: Job перешёл из ``from_state`` в ``job.state``."""
        conn.execute(
            """
            INSERT INTO job_events (
                job_id, from_state, to_state, event,
                attempt, error, provider_message_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.id,
                from_state,
                job.state.value,
                event,
                job.attempts,
                job.error,
                job.provider_message_id,
                job.updated_at.isoformat(),
            ),
        )

    def _insert_job(
        self,
        conn: sqlite3.Connection,
        job: Job,
        idempotency_key: str | None = None,
        request_hash: str | None = None,
    ) -> None:
        """Строка Job и первое событие истории («created») вместе."""
        conn.execute(
            """
            INSERT INTO jobs (
                id, channel, recipient, text, state,
                attempts, error, provider_message_id,
                created_at, updated_at,
                idempotency_key, request_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                idempotency_key,
                request_hash,
            ),
        )
        self._insert_event(conn, job, None, "created")

    # ------------------------------------------------------------------
    # Операции интерфейса JobRepository
    # ------------------------------------------------------------------

    def add(self, job: Job) -> None:
        try:
            with self._transaction() as conn:
                self._insert_job(conn, job)
        except sqlite3.IntegrityError:
            raise ValueError(f"Job с id {job.id!r} уже существует") from None

    def add_idempotent(
        self, job: Job, idempotency_key: str, request_hash: str
    ) -> tuple[Job, bool]:
        """INSERT под уникальным индексом ключа (ADR-0002), без «сначала проверить».

        Если ключ занят, читаем существующий Job: хэш совпал — это повтор,
        хэш другой — конфликт. Две одновременные копии запроса не создадут
        два Job: вторая упрётся в уникальный индекс.
        """
        try:
            with self._transaction() as conn:
                self._insert_job(conn, job, idempotency_key, request_hash)
            return job, True
        except sqlite3.IntegrityError as exc:
            if "idempotency_key" not in str(exc):
                raise ValueError(f"Job с id {job.id!r} уже существует") from None

        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:  # ключ был занят, а строки нет: так быть не должно
            raise RuntimeError("ключ идемпотентности занят, но Job не найден")
        if row["request_hash"] != request_hash:
            raise IdempotencyConflictError(idempotency_key)
        return self._row_to_job(row), False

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
            self._insert_event(conn, job, JobState.ACCEPTED.value, "start_sending")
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
            self._insert_event(conn, job, prev_state, "cancel")
            return job

    def save(self, job: Job) -> None:
        """Записать переход, который Dispatcher сделал сам, вместе с историей.

        Состояние в ``jobs`` и строка в ``job_events`` пишутся одной
        транзакцией. Предыдущее состояние читается внутри неё (под блокировкой
        записи), поэтому гонки между чтением и записью нет. Job, уже ставший
        конечным, не изменяется: такая запись отклоняется явной ошибкой.
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT state, attempts, error FROM jobs WHERE id = ?",
                (job.id,),
            ).fetchone()
            if row is None:
                raise JobNotFoundError(job.id)

            prev_state = JobState(row["state"])
            if (
                prev_state is job.state
                and row["attempts"] == job.attempts
                and row["error"] == job.error
            ):
                return  # ничего не изменилось: ни обновления, ни события
            if prev_state in TERMINAL_STATES:
                raise InvalidTransitionError(
                    from_state=prev_state.value,
                    to_state=job.state.value,
                    event="save",
                )

            cursor = conn.execute(
                """
                UPDATE jobs
                SET state = ?, attempts = ?, error = ?,
                    provider_message_id = ?, updated_at = ?
                WHERE id = ? AND state = ?
                """,
                (
                    job.state.value,
                    job.attempts,
                    job.error,
                    job.provider_message_id,
                    job.updated_at.isoformat(),
                    job.id,
                    prev_state.value,
                ),
            )
            if cursor.rowcount == 0:
                raise InvalidTransitionError(
                    from_state=prev_state.value,
                    to_state=job.state.value,
                    event="save",
                )
            self._insert_event(
                conn, job, prev_state.value, self._event_name(prev_state, job)
            )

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

    def history(self, job_id: str) -> list[dict[str, Any]]:
        """История переходов Job по порядку (для диагностики и тестов)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT from_state, to_state, event, attempt, error,
                       provider_message_id, created_at
                FROM job_events WHERE job_id = ? ORDER BY id
                """,
                (job_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def _event_name(prev_state: JobState, job: Job) -> str:
        if job.state is JobState.DELIVERED:
            return "delivered"
        if job.state is JobState.UNDELIVERED:
            return "interrupted" if job.error == "interrupted" else "failed"
        if job.state is JobState.SENDING and prev_state is JobState.SENDING:
            return "retry"
        return "updated"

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
