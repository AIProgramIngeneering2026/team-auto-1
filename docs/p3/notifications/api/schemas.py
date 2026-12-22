"""Сериализация доменных объектов в схемы docs/api/openapi.yaml."""

from __future__ import annotations

from typing import Any

from notifications.analysis.models import OperatorDecision, Proposal
from notifications.job import Job, JobState

#: Человекочитаемые сообщения для FailureReason (docs/api/openapi.yaml).
FAILURE_MESSAGES: dict[str, str] = {
    "provider_timeout": "канал не ответил за таймаут, попытки исчерпаны",
    "provider_unavailable": "сеть недоступна или провайдер ответил 5xx, попытки исчерпаны",
    "rate_limited": "провайдер отвечал 429, попытки исчерпаны",
    "bad_provider_response": "ответ канала не удалось разобрать, попытки исчерпаны",
    "recipient_rejected": "получатель отклонён каналом",
    "invalid_params": "параметры не прошли проверку исполнителя",
    "interrupted": "сервис был перезапущен во время отправки",
    "internal_error": "ошибка внутри исполнителя канала",
}


def serialize_job(job: Job) -> dict[str, Any]:
    """Преобразовать Job в словарь, строго соответствующий схеме Notification."""
    payload: dict[str, Any] = {
        "id": job.id,
        "state": job.state.value,
        "channel": job.channel,
        "recipient": job.recipient,
        "attempts": job.attempts,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }
    if job.state is JobState.UNDELIVERED and job.error is not None:
        payload["error"] = {
            "code": job.error,
            "message": FAILURE_MESSAGES.get(job.error, "ошибка доставки"),
        }
    return payload


def serialize_proposal(proposal: Proposal) -> dict[str, Any]:
    """Преобразовать Proposal в словарь, соответствующий схеме Proposal."""
    return {
        "id": proposal.id,
        "job_id": proposal.job_id,
        "attempt": proposal.attempt,
        "status": proposal.status.value,
        "action": proposal.action.value,
        "reason": proposal.reason,
        "evidence": [item.to_dict() for item in proposal.evidence],
        "confidence": proposal.confidence,
        "created_at": proposal.created_at.isoformat(),
    }


def serialize_decision(decision: OperatorDecision) -> dict[str, Any]:
    """Преобразовать OperatorDecision в словарь, соответствующий схеме OperatorDecision."""
    return {
        "proposal_id": decision.proposal_id,
        "job_id": decision.job_id,
        "decision": decision.decision.value,
        "comment": decision.comment,
        "decided_at": decision.decided_at.isoformat(),
    }


def serialize_job_analysis(
    job_id: str,
    proposal: Proposal | None,
    decision: OperatorDecision | None,
) -> dict[str, Any]:
    """Преобразовать анализ Job в словарь, соответствующий схеме JobAnalysisResponse."""
    return {
        "job_id": job_id,
        "proposal": serialize_proposal(proposal) if proposal is not None else None,
        "decision": serialize_decision(decision) if decision is not None else None,
    }
