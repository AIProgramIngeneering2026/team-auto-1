"""Хранение предложений агента и окончательных решений оператора (практика 8, п. 8.4).

Три реализации одного интерфейса ``ProposalRepository``:
- ``InMemoryProposalRepository`` — для модульных тестов;
- ``SQLiteProposalRepository`` — поверх таблиц ``job_proposals`` и ``proposal_decisions`` (миграция 003);
- ``PostgresProposalRepository`` — поверх тех же таблиц в PostgreSQL 16 (миграция 003).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row

from notifications.analysis.models import (
    DecisionChoice,
    EvidenceItem,
    OperatorDecision,
    Proposal,
    ProposalAction,
    ProposalStatus,
)
from notifications.errors import DecisionConflictError, ProposalNotFoundError


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _status_for_decision(choice: DecisionChoice) -> ProposalStatus:
    return (
        ProposalStatus.ACCEPTED
        if choice is DecisionChoice.ACCEPT
        else ProposalStatus.REJECTED
    )


def _serialize_evidence(evidence: tuple[EvidenceItem, ...]) -> str:
    return json.dumps([item.to_dict() for item in evidence], ensure_ascii=False)


def _deserialize_evidence(raw_json: str) -> tuple[EvidenceItem, ...]:
    items = json.loads(raw_json)
    return tuple(EvidenceItem(field=i["field"], value=i["value"]) for i in items)


class ProposalRepository(ABC):
    """Интерфейс хранения предложений агента и решений оператора."""

    @abstractmethod
    def get_by_job_and_attempt(self, job_id: str, attempt: int) -> Proposal | None:
        """Вернуть предложение для конкретной попытки Job или None."""

    @abstractmethod
    def get_latest_by_job(self, job_id: str) -> Proposal | None:
        """Вернуть актуальное предложение для Job (по наибольшему attempt) или None."""

    @abstractmethod
    def get_latest_with_decision(
        self, job_id: str
    ) -> tuple[Proposal | None, OperatorDecision | None]:
        """Атомарно вернуть актуальное предложение и его решение одной транзакцией/блокировкой."""

    @abstractmethod
    def save_proposal_idempotent(self, proposal: Proposal) -> tuple[Proposal, bool]:
        """Сохранить предложение для ``(job_id, attempt)``.

        Если для этой пары предложение уже существует (в т.ч. при гонке двух
        запросов), возвращает ``(существующее, False)``. Иначе ``(proposal, True)``.
        """

    @abstractmethod
    def get_decision(self, proposal_id: str) -> OperatorDecision | None:
        """Вернуть сохранённое решение оператора по ``proposal_id`` или None."""

    @abstractmethod
    def save_decision(
        self,
        proposal_id: str,
        choice: DecisionChoice,
        comment: str,
    ) -> tuple[OperatorDecision, bool]:
        """Атомарно зафиксировать окончательное решение оператора.

        - ``proposal_id`` не найден -> ``ProposalNotFoundError``;
        - решение записывается впервые -> ``(decision, True)`` и статус предложения
          обновляется на ``accepted`` / ``rejected`` в той же транзакции;
        - решение уже записано с тем же ``choice`` и тем же ``comment`` ->
          ``(существующее решение с исходным decided_at, False)``;
        - решение уже записано с другим ``choice`` или ``comment`` ->
          ``DecisionConflictError``.
        """


# ---------------------------------------------------------------------------
# InMemory реализация
# ---------------------------------------------------------------------------


class InMemoryProposalRepository(ProposalRepository):
    """Потокобезопасное хранилище предложений и решений в памяти."""

    def __init__(self) -> None:
        self._proposals: dict[str, Proposal] = {}
        self._by_job_attempt: dict[tuple[str, int], str] = {}
        self._decisions: dict[str, OperatorDecision] = {}
        self._lock = threading.Lock()

    def get_by_job_and_attempt(self, job_id: str, attempt: int) -> Proposal | None:
        with self._lock:
            pid = self._by_job_attempt.get((job_id, attempt))
            return self._proposals.get(pid) if pid is not None else None

    def get_latest_by_job(self, job_id: str) -> Proposal | None:
        with self._lock:
            matches = [p for p in self._proposals.values() if p.job_id == job_id]
            if not matches:
                return None
            return max(matches, key=lambda p: (p.attempt, p.created_at))

    def get_latest_with_decision(
        self, job_id: str
    ) -> tuple[Proposal | None, OperatorDecision | None]:
        with self._lock:
            matches = [p for p in self._proposals.values() if p.job_id == job_id]
            if not matches:
                return None, None
            latest = max(matches, key=lambda p: (p.attempt, p.created_at))
            return latest, self._decisions.get(latest.id)

    def save_proposal_idempotent(self, proposal: Proposal) -> tuple[Proposal, bool]:
        with self._lock:
            key = (proposal.job_id, proposal.attempt)
            existing_id = self._by_job_attempt.get(key)
            if existing_id is not None:
                return self._proposals[existing_id], False
            self._proposals[proposal.id] = proposal
            self._by_job_attempt[key] = proposal.id
            return proposal, True

    def get_decision(self, proposal_id: str) -> OperatorDecision | None:
        with self._lock:
            return self._decisions.get(proposal_id)

    def save_decision(
        self,
        proposal_id: str,
        choice: DecisionChoice,
        comment: str,
    ) -> tuple[OperatorDecision, bool]:
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                raise ProposalNotFoundError(proposal_id)

            existing = self._decisions.get(proposal_id)
            if existing is not None:
                if existing.decision is choice and existing.comment == comment:
                    return existing, False
                raise DecisionConflictError(proposal_id)

            decision = OperatorDecision(
                proposal_id=proposal.id,
                job_id=proposal.job_id,
                decision=choice,
                comment=comment,
                decided_at=_utc_now(),
            )
            self._decisions[proposal_id] = decision
            self._proposals[proposal_id] = replace(
                proposal, status=_status_for_decision(choice)
            )
            return decision, True


# ---------------------------------------------------------------------------
# SQLite реализация
# ---------------------------------------------------------------------------


class SQLiteProposalRepository(ProposalRepository):
    """Хранилище предложений и решений в SQLite (миграция 003)."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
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

    def get_by_job_and_attempt(self, job_id: str, attempt: int) -> Proposal | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM job_proposals WHERE job_id = ? AND attempt = ?",
                (job_id, attempt),
            ).fetchone()
            return self._row_to_proposal(row) if row is not None else None
        finally:
            conn.close()

    def get_latest_by_job(self, job_id: str) -> Proposal | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM job_proposals WHERE job_id = ? ORDER BY attempt DESC, created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            return self._row_to_proposal(row) if row is not None else None
        finally:
            conn.close()

    def get_latest_with_decision(
        self, job_id: str
    ) -> tuple[Proposal | None, OperatorDecision | None]:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT
                    p.id, p.job_id, p.attempt, p.status, p.action,
                    p.reason, p.evidence_json, p.confidence, p.created_at,
                    d.decision AS d_decision, d.comment AS d_comment, d.decided_at AS d_decided_at
                FROM job_proposals p
                LEFT JOIN proposal_decisions d ON d.proposal_id = p.id
                WHERE p.job_id = ?
                ORDER BY p.attempt DESC, p.created_at DESC
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return None, None
            proposal = self._row_to_proposal(row)
            decision = (
                OperatorDecision(
                    proposal_id=proposal.id,
                    job_id=proposal.job_id,
                    decision=DecisionChoice(row["d_decision"]),
                    comment=row["d_comment"],
                    decided_at=datetime.fromisoformat(row["d_decided_at"]),
                )
                if row["d_decision"] is not None
                else None
            )
            return proposal, decision
        finally:
            conn.close()

    def save_proposal_idempotent(self, proposal: Proposal) -> tuple[Proposal, bool]:
        try:
            with self._transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO job_proposals (
                        id, job_id, attempt, status, action,
                        reason, evidence_json, confidence, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        proposal.id,
                        proposal.job_id,
                        proposal.attempt,
                        proposal.status.value,
                        proposal.action.value,
                        proposal.reason,
                        _serialize_evidence(proposal.evidence),
                        proposal.confidence,
                        proposal.created_at.isoformat(),
                    ),
                )
            return proposal, True
        except sqlite3.IntegrityError:
            existing = self.get_by_job_and_attempt(proposal.job_id, proposal.attempt)
            if existing is not None:
                return existing, False
            raise

    def get_decision(self, proposal_id: str) -> OperatorDecision | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT d.proposal_id, p.job_id, d.decision, d.comment, d.decided_at
                FROM proposal_decisions d
                JOIN job_proposals p ON p.id = d.proposal_id
                WHERE d.proposal_id = ?
                """,
                (proposal_id,),
            ).fetchone()
            return self._row_to_decision(row) if row is not None else None
        finally:
            conn.close()

    def save_decision(
        self,
        proposal_id: str,
        choice: DecisionChoice,
        comment: str,
    ) -> tuple[OperatorDecision, bool]:
        with self._transaction() as conn:
            prop_row = conn.execute(
                "SELECT id, job_id FROM job_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if prop_row is None:
                raise ProposalNotFoundError(proposal_id)

            dec_row = conn.execute(
                "SELECT proposal_id, decision, comment, decided_at FROM proposal_decisions WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            if dec_row is not None:
                existing = OperatorDecision(
                    proposal_id=dec_row["proposal_id"],
                    job_id=prop_row["job_id"],
                    decision=DecisionChoice(dec_row["decision"]),
                    comment=dec_row["comment"],
                    decided_at=datetime.fromisoformat(dec_row["decided_at"]),
                )
                if existing.decision is choice and existing.comment == comment:
                    return existing, False
                raise DecisionConflictError(proposal_id)

            now = _utc_now()
            conn.execute(
                """
                INSERT INTO proposal_decisions (proposal_id, decision, comment, decided_at)
                VALUES (?, ?, ?, ?)
                """,
                (proposal_id, choice.value, comment, now.isoformat()),
            )
            conn.execute(
                "UPDATE job_proposals SET status = ? WHERE id = ?",
                (_status_for_decision(choice).value, proposal_id),
            )
            return (
                OperatorDecision(
                    proposal_id=proposal_id,
                    job_id=prop_row["job_id"],
                    decision=choice,
                    comment=comment,
                    decided_at=now,
                ),
                True,
            )

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> Proposal:
        return Proposal(
            id=row["id"],
            job_id=row["job_id"],
            attempt=row["attempt"],
            status=ProposalStatus(row["status"]),
            action=ProposalAction(row["action"]),
            reason=row["reason"],
            evidence=_deserialize_evidence(row["evidence_json"]),
            confidence=float(row["confidence"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> OperatorDecision:
        return OperatorDecision(
            proposal_id=row["proposal_id"],
            job_id=row["job_id"],
            decision=DecisionChoice(row["decision"]),
            comment=row["comment"],
            decided_at=datetime.fromisoformat(row["decided_at"]),
        )


# ---------------------------------------------------------------------------
# PostgreSQL реализация
# ---------------------------------------------------------------------------


class PostgresProposalRepository(ProposalRepository):
    """Хранилище предложений и решений в PostgreSQL (миграция 003)."""

    def __init__(self, url: str) -> None:
        self._url = url

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self._url, row_factory=dict_row, connect_timeout=3)

    def get_by_job_and_attempt(self, job_id: str, attempt: int) -> Proposal | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM job_proposals WHERE job_id = %s AND attempt = %s",
                (job_id, attempt),
            ).fetchone()
            return self._row_to_proposal(row) if row is not None else None

    def get_latest_by_job(self, job_id: str) -> Proposal | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM job_proposals WHERE job_id = %s ORDER BY attempt DESC, created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            return self._row_to_proposal(row) if row is not None else None

    def get_latest_with_decision(
        self, job_id: str
    ) -> tuple[Proposal | None, OperatorDecision | None]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    p.id, p.job_id, p.attempt, p.status, p.action,
                    p.reason, p.evidence_json, p.confidence, p.created_at,
                    d.decision AS d_decision, d.comment AS d_comment, d.decided_at AS d_decided_at
                FROM job_proposals p
                LEFT JOIN proposal_decisions d ON d.proposal_id = p.id
                WHERE p.job_id = %s
                ORDER BY p.attempt DESC, p.created_at DESC
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            if row is None:
                return None, None
            proposal = self._row_to_proposal(row)
            decision = (
                OperatorDecision(
                    proposal_id=proposal.id,
                    job_id=proposal.job_id,
                    decision=DecisionChoice(row["d_decision"]),
                    comment=row["d_comment"],
                    decided_at=row["d_decided_at"].astimezone(timezone.utc),
                )
                if row["d_decision"] is not None
                else None
            )
            return proposal, decision

    def save_proposal_idempotent(self, proposal: Proposal) -> tuple[Proposal, bool]:
        with self._connect() as conn:
            result = conn.execute(
                """
                INSERT INTO job_proposals (
                    id, job_id, attempt, status, action,
                    reason, evidence_json, confidence, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_id, attempt) DO NOTHING
                """,
                (
                    proposal.id,
                    proposal.job_id,
                    proposal.attempt,
                    proposal.status.value,
                    proposal.action.value,
                    proposal.reason,
                    _serialize_evidence(proposal.evidence),
                    proposal.confidence,
                    proposal.created_at,
                ),
            )
            if result.rowcount:
                return proposal, True
            row = conn.execute(
                "SELECT * FROM job_proposals WHERE job_id = %s AND attempt = %s",
                (proposal.job_id, proposal.attempt),
            ).fetchone()
            if row is None:  # pragma: no cover
                raise RuntimeError("конфликт уникальности job_proposals без найденной записи")
            return self._row_to_proposal(row), False

    def get_decision(self, proposal_id: str) -> OperatorDecision | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT d.proposal_id, p.job_id, d.decision, d.comment, d.decided_at
                FROM proposal_decisions d
                JOIN job_proposals p ON p.id = d.proposal_id
                WHERE d.proposal_id = %s
                """,
                (proposal_id,),
            ).fetchone()
            return self._row_to_decision(row) if row is not None else None

    def save_decision(
        self,
        proposal_id: str,
        choice: DecisionChoice,
        comment: str,
    ) -> tuple[OperatorDecision, bool]:
        with self._connect() as conn:
            prop_row = conn.execute(
                "SELECT id, job_id FROM job_proposals WHERE id = %s FOR UPDATE",
                (proposal_id,),
            ).fetchone()
            if prop_row is None:
                raise ProposalNotFoundError(proposal_id)

            dec_row = conn.execute(
                "SELECT proposal_id, decision, comment, decided_at FROM proposal_decisions WHERE proposal_id = %s",
                (proposal_id,),
            ).fetchone()
            if dec_row is not None:
                existing = OperatorDecision(
                    proposal_id=dec_row["proposal_id"],
                    job_id=prop_row["job_id"],
                    decision=DecisionChoice(dec_row["decision"]),
                    comment=dec_row["comment"],
                    decided_at=dec_row["decided_at"].astimezone(timezone.utc),
                )
                if existing.decision is choice and existing.comment == comment:
                    return existing, False
                raise DecisionConflictError(proposal_id)

            now = _utc_now()
            conn.execute(
                """
                INSERT INTO proposal_decisions (proposal_id, decision, comment, decided_at)
                VALUES (%s, %s, %s, %s)
                """,
                (proposal_id, choice.value, comment, now),
            )
            conn.execute(
                "UPDATE job_proposals SET status = %s WHERE id = %s",
                (_status_for_decision(choice).value, proposal_id),
            )
            return (
                OperatorDecision(
                    proposal_id=proposal_id,
                    job_id=prop_row["job_id"],
                    decision=choice,
                    comment=comment,
                    decided_at=now,
                ),
                True,
            )

    @staticmethod
    def _row_to_proposal(row: dict[str, Any]) -> Proposal:
        return Proposal(
            id=row["id"],
            job_id=row["job_id"],
            attempt=row["attempt"],
            status=ProposalStatus(row["status"]),
            action=ProposalAction(row["action"]),
            reason=row["reason"],
            evidence=_deserialize_evidence(row["evidence_json"]),
            confidence=float(row["confidence"]),
            created_at=row["created_at"].astimezone(timezone.utc),
        )

    @staticmethod
    def _row_to_decision(row: dict[str, Any]) -> OperatorDecision:
        return OperatorDecision(
            proposal_id=row["proposal_id"],
            job_id=row["job_id"],
            decision=DecisionChoice(row["decision"]),
            comment=row["comment"],
            decided_at=row["decided_at"].astimezone(timezone.utc),
        )
