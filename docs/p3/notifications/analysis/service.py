"""Сервис анализа завершённых Job и фиксации решений оператора (практика 8, п. 8.3–8.4).

Изоляция агента:
- ``AnalysisService`` не имеет ссылок на ``Dispatcher`` и провайдеры каналов,
  поэтому повторная отправка уведомления при анализе или принятии совета невозможна.
- Агенту передаётся только ``AnalysisContext`` по белому списку полей (без ``text``,
  ``recipient`` и секретов).
- Ответ агента проверяется валидатором до записи в хранилище.
"""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
from typing import Any

from notifications.analysis.agent import AnalysisAgentTool
from notifications.analysis.models import (
    AnalysisContext,
    DecisionChoice,
    OperatorDecision,
    Proposal,
    ProposalStatus,
)
from notifications.analysis.repository import ProposalRepository
from notifications.analysis.validator import validate_agent_response
from notifications.errors import (
    AgentTimeoutError,
    InvalidAgentResponseError,
    InvalidParamsError,
    JobNotCompletedError,
)
from notifications.observability import log_event
from notifications.repository import JobRepository
from notifications.tools.base import FieldError

logger = logging.getLogger(__name__)

DEFAULT_AGENT_TIMEOUT = 5.0


class AnalysisService:
    """Оркестрирует анализ завершённого Job, валидацию совета и запись решения."""

    def __init__(
        self,
        job_repository: JobRepository,
        proposal_repository: ProposalRepository,
        agent: AnalysisAgentTool,
        *,
        agent_timeout: float = DEFAULT_AGENT_TIMEOUT,
    ) -> None:
        if agent_timeout <= 0:
            raise ValueError(f"agent_timeout должен быть положительным: {agent_timeout}")
        self._jobs = job_repository
        self._proposals = proposal_repository
        self._agent = agent
        self._agent_timeout = float(agent_timeout)

    def request_analysis(
        self, job_id: str, *, correlation_id: str | None = None
    ) -> tuple[Proposal, bool]:
        """Запросить анализ завершённой попытки Job. Возвращает ``(proposal, created)``."""
        job = self._jobs.get(job_id)  # JobNotFoundError -> 404
        if not job.is_terminal:
            log_event(
                logger,
                level=logging.WARNING,
                operation="job_analysis",
                outcome="rejected",
                error_code="job_not_completed",
                job_id=job.id,
                channel=job.channel,
                correlation_id=correlation_id,
            )
            raise JobNotCompletedError(job.id, job.state.value)

        existing = self._proposals.get_by_job_and_attempt(job.id, job.attempts)
        if existing is not None:
            log_event(
                logger,
                operation="job_analysis",
                outcome="existing",
                job_id=job.id,
                proposal_id=existing.id,
                channel=job.channel,
                correlation_id=correlation_id,
            )
            return existing, False

        context = AnalysisContext.from_job(job)
        try:
            raw_response = self._invoke_agent(job.id, job.channel, context, correlation_id)
            validated = validate_agent_response(raw_response, context)
        except InvalidAgentResponseError as exc:
            log_event(
                logger,
                level=logging.WARNING,
                operation="job_analysis",
                outcome="rejected",
                error_code="invalid_agent_response",
                job_id=job.id,
                channel=job.channel,
                validation_reason=exc.detail,
                correlation_id=correlation_id,
            )
            raise

        proposal = Proposal(
            id=str(uuid.uuid4()),
            job_id=job.id,
            attempt=job.attempts,
            status=ProposalStatus.PENDING_DECISION,
            action=validated.action,
            reason=validated.reason,
            evidence=validated.evidence,
            confidence=validated.confidence,
            created_at=datetime.now(timezone.utc),
        )
        stored, created = self._proposals.save_proposal_idempotent(proposal)
        log_event(
            logger,
            operation="job_analysis",
            outcome="created" if created else "existing",
            job_id=job.id,
            proposal_id=stored.id,
            action=stored.action.value,
            channel=job.channel,
            correlation_id=correlation_id,
        )
        return stored, created

    def get_analysis(
        self, job_id: str, *, correlation_id: str | None = None
    ) -> tuple[Proposal | None, OperatorDecision | None]:
        """Прочитать предложение и решение оператора одной согласованной операцией."""
        job = self._jobs.get(job_id)  # JobNotFoundError -> 404
        proposal, decision = self._proposals.get_latest_with_decision(job.id)
        log_event(
            logger,
            operation="get_job_analysis",
            outcome="found" if proposal is not None else "empty",
            job_id=job.id,
            proposal_id=proposal.id if proposal is not None else None,
            correlation_id=correlation_id,
        )
        return proposal, decision

    def record_decision(
        self,
        proposal_id: str,
        choice: DecisionChoice,
        comment: str,
        *,
        correlation_id: str | None = None,
    ) -> tuple[OperatorDecision, bool]:
        """Зафиксировать окончательное решение оператора. Возвращает ``(decision, created)``."""
        if not isinstance(comment, str) or not comment.strip():
            raise InvalidParamsError(
                [
                    FieldError(
                        field="comment",
                        code="required",
                        message="комментарий оператора не может быть пустым",
                    )
                ]
            )
        normalized_comment = comment.strip()
        decision, created = self._proposals.save_decision(
            proposal_id, choice, normalized_comment
        )
        log_event(
            logger,
            operation="proposal_decision",
            outcome="recorded" if created else "idempotent_replay",
            job_id=decision.job_id,
            proposal_id=decision.proposal_id,
            decision=decision.decision.value,
            correlation_id=correlation_id,
        )
        return decision, created

    def _invoke_agent(
        self,
        job_id: str,
        channel: str,
        context: AnalysisContext,
        correlation_id: str | None,
    ) -> Any:
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(
                self._agent.analyze, context, timeout_seconds=self._agent_timeout
            )
            return future.result(timeout=self._agent_timeout)
        except (FuturesTimeoutError, AgentTimeoutError):
            log_event(
                logger,
                level=logging.WARNING,
                operation="job_analysis",
                outcome="failed",
                error_code="agent_timeout",
                job_id=job_id,
                channel=channel,
                correlation_id=correlation_id,
            )
            raise AgentTimeoutError() from None
        except InvalidAgentResponseError:
            # Диагностика внешнего Tool может содержать фрагменты его ответа.
            raise InvalidAgentResponseError("агент сообщил об ошибке формата ответа") from None
        except Exception:
            raise InvalidAgentResponseError("агент завершился с исключением") from None
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
