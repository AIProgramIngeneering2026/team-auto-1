"""Контракт Tool-агента анализа и детерминированная mock-реализация (п. 8.3)."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Any

from notifications.analysis.models import AnalysisContext, ProposalAction
from notifications.errors import AgentTimeoutError


class AnalysisAgentTool(ABC):
    """Абстракция Tool-агента анализа завершённого Job.

    Агент получает только ``AnalysisContext`` (белый список полей) и не имеет
    доступа к БД, ``Dispatcher``, провайдерам, тексту уведомлений или секретам.
    """

    @abstractmethod
    def analyze(
        self, context: AnalysisContext, *, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        """Сформировать сырое предложение агента в виде словаря по контракту."""


class MockAnalysisAgentTool(AnalysisAgentTool):
    """Детерминированный mock-агент для локальной работы и тестов без LLM и сети."""

    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        if delay_seconds < 0:
            raise ValueError("delay_seconds не может быть отрицательным")
        self._delay_seconds = float(delay_seconds)

    def analyze(
        self, context: AnalysisContext, *, timeout_seconds: float = 5.0
    ) -> dict[str, Any]:
        if self._delay_seconds > 0:
            if self._delay_seconds > timeout_seconds:
                time.sleep(timeout_seconds)
                raise AgentTimeoutError()
            time.sleep(self._delay_seconds)

        if context.state == "delivered":
            return {
                "action": ProposalAction.NO_ACTION.value,
                "reason": (
                    "Уведомление успешно доставлено каналом, дополнительных действий не требуется."
                ),
                "evidence": [
                    {"field": "state", "value": "delivered"},
                    {
                        "field": "has_provider_message_id",
                        "value": context.has_provider_message_id,
                    },
                ],
                "confidence": 0.95,
            }

        if context.state == "cancelled":
            return {
                "action": ProposalAction.NO_ACTION.value,
                "reason": (
                    "Отправка отменена до начала доставки, дополнительных действий не требуется."
                ),
                "evidence": [
                    {"field": "state", "value": "cancelled"},
                    {"field": "attempts", "value": context.attempts},
                ],
                "confidence": 0.95,
            }

        # Терминальное состояние undelivered: выбираем совет по коду ошибки
        err = context.error_code
        if err in {"provider_timeout", "interrupted", "bad_provider_response"}:
            return {
                "action": ProposalAction.CHECK_DELIVERY.value,
                "reason": (
                    f"Подтверждение доставки не получено (ошибка {err}, попыток: {context.attempts}). "
                    "Перед ручным повтором стоит сверить статус доставки у провайдера."
                ),
                "evidence": [
                    {"field": "state", "value": "undelivered"},
                    {"field": "error_code", "value": err},
                    {"field": "attempts", "value": context.attempts},
                ],
                "confidence": 0.85,
            }

        if err in {"recipient_rejected", "invalid_params"}:
            return {
                "action": ProposalAction.VERIFY_RECIPIENT.value,
                "reason": (
                    f"Канал {context.channel} отклонил получателя или параметры ({err}). "
                    "Нужно проверить реквизиты получателя и доступность бота/эндпоинта."
                ),
                "evidence": [
                    {"field": "state", "value": "undelivered"},
                    {"field": "error_code", "value": err},
                    {"field": "channel", "value": context.channel},
                ],
                "confidence": 0.9,
            }

        if err in {"provider_unavailable", "rate_limited"}:
            return {
                "action": ProposalAction.RETRY_MANUALLY.value,
                "reason": (
                    f"Временная недоступность канала {context.channel} ({err}). "
                    "После стабилизации провайдера выполните ручной повтор новым запросом."
                ),
                "evidence": [
                    {"field": "state", "value": "undelivered"},
                    {"field": "error_code", "value": err},
                    {"field": "attempts", "value": context.attempts},
                ],
                "confidence": 0.8,
            }

        return {
            "action": ProposalAction.ESCALATE_PROVIDER.value,
            "reason": (
                f"Доставка завершилась ошибкой ({err}) после {context.attempts} попыток. "
                "Рекомендуется эскалировать инцидент команде эксплуатации."
            ),
            "evidence": [
                {"field": "state", "value": "undelivered"},
                {"field": "error_code", "value": err},
                {"field": "attempts", "value": context.attempts},
            ],
            "confidence": 0.75,
        }
