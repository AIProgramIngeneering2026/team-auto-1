"""Доменные модели анализа завершённого Job и решения оператора (практика 8, п. 8.3–8.4)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from notifications.job import Job

#: Белый список полей контекста, доступных агенту (docs/p8/plan.md, §2).
ALLOWED_CONTEXT_FIELDS = frozenset(
    {
        "job_id",
        "channel",
        "state",
        "attempts",
        "error_code",
        "has_provider_message_id",
        "created_at",
        "updated_at",
    }
)


class ProposalAction(str, Enum):
    """Закрытый перечень допустимых рекомендаций агента."""

    CHECK_DELIVERY = "check_delivery"
    RETRY_MANUALLY = "retry_manually"
    VERIFY_RECIPIENT = "verify_recipient"
    ESCALATE_PROVIDER = "escalate_provider"
    NO_ACTION = "no_action"


class ProposalStatus(str, Enum):
    """Статус жизненного цикла предложения агента."""

    PENDING_DECISION = "pending_decision"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class DecisionChoice(str, Enum):
    """Выбор оператора по предложению агента."""

    ACCEPT = "accept"
    REJECT = "reject"


@dataclass(frozen=True)
class AnalysisContext:
    """Разрешённый контекст завершённого Job, передаваемый агенту.

    Содержит только метаданные из белого списка. Поля ``text``, ``recipient``,
    ``idempotency_key``, ``request_hash`` и секреты сюда не попадают.
    """

    job_id: str
    channel: str
    state: str
    attempts: int
    error_code: str | None
    has_provider_message_id: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_job(cls, job: Job) -> "AnalysisContext":
        return cls(
            job_id=job.id,
            channel=job.channel,
            state=job.state.value,
            attempts=job.attempts,
            error_code=job.error,
            has_provider_message_id=job.provider_message_id is not None,
            created_at=job.created_at.isoformat(),
            updated_at=job.updated_at.isoformat(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "channel": self.channel,
            "state": self.state,
            "attempts": self.attempts,
            "error_code": self.error_code,
            "has_provider_message_id": self.has_provider_message_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EvidenceItem:
    """Проверяемый факт из переданного агенту контекста Job."""

    field: str
    value: str | int | bool | None

    def to_dict(self) -> dict[str, Any]:
        return {"field": self.field, "value": self.value}


@dataclass(frozen=True)
class Proposal:
    """Сохранённое и проверенное предложение агента по завершённой попытке Job."""

    id: str
    job_id: str
    attempt: int
    status: ProposalStatus
    action: ProposalAction
    reason: str
    evidence: tuple[EvidenceItem, ...]
    confidence: float
    created_at: datetime


@dataclass(frozen=True)
class OperatorDecision:
    """Окончательное решение оператора (хранится отдельно от ответа агента)."""

    proposal_id: str
    job_id: str
    decision: DecisionChoice
    comment: str
    decided_at: datetime
