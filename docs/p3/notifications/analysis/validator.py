"""Валидатор ответа Tool-агента анализа (практика 8, п. 8.3).

Проверяет схему, отсутствие лишних полей (в том числе попыток подмены решения
оператора или статуса Job), допустимость действия, диапазон уверенности и
точное совпадение каждого факта в ``evidence`` с переданным ``AnalysisContext``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from notifications.analysis.models import (
    AnalysisContext,
    EvidenceItem,
    ProposalAction,
)
from notifications.errors import InvalidAgentResponseError

_REQUIRED_TOP_KEYS = frozenset({"action", "reason", "evidence", "confidence"})
_REQUIRED_EVIDENCE_KEYS = frozenset({"field", "value"})
_ALLOWED_ACTIONS = frozenset(item.value for item in ProposalAction)
_MAX_REASON_LEN = 1000


@dataclass(frozen=True)
class ValidatedProposalData:
    """Проверенные данные ответа агента, готовые к сохранению."""

    action: ProposalAction
    reason: str
    evidence: tuple[EvidenceItem, ...]
    confidence: float


def validate_agent_response(
    raw: Any, context: AnalysisContext
) -> ValidatedProposalData:
    """Проверить ответ агента по контракту. Нарушение -> InvalidAgentResponseError."""
    # Причина отказа попадёт в журнал и HTTP-ответ. Не подставляем в неё
    # произвольные имена полей и значения из ответа агента.
    if not isinstance(raw, dict):
        raise InvalidAgentResponseError("ответ агента должен быть JSON-объектом")

    keys = set(raw.keys())
    missing = _REQUIRED_TOP_KEYS - keys
    if missing:
        raise InvalidAgentResponseError(
            f"отсутствуют обязательные поля: {', '.join(sorted(missing))}"
        )

    extra = keys - _REQUIRED_TOP_KEYS
    if extra:
        if "decision" in extra:
            raise InvalidAgentResponseError("запрещено поле решения оператора decision")
        raise InvalidAgentResponseError("обнаружены лишние поля ответа агента")

    raw_action = raw["action"]
    if not isinstance(raw_action, str) or raw_action not in _ALLOWED_ACTIONS:
        raise InvalidAgentResponseError("действие отсутствует в списке разрешённых")
    action = ProposalAction(raw_action)

    raw_reason = raw["reason"]
    if not isinstance(raw_reason, str):
        raise InvalidAgentResponseError("поле reason должно быть строкой")
    reason = raw_reason.strip()
    if not reason or len(reason) > _MAX_REASON_LEN:
        raise InvalidAgentResponseError(
            f"поле reason должно содержать от 1 до {_MAX_REASON_LEN} символов"
        )

    raw_confidence = raw["confidence"]
    if (
        isinstance(raw_confidence, bool)
        or not isinstance(raw_confidence, (int, float))
        or not (0 <= raw_confidence <= 1)
    ):
        raise InvalidAgentResponseError(
            "confidence должно быть конечным числом от 0.0 до 1.0"
        )
    confidence = float(raw_confidence)

    raw_evidence = raw["evidence"]
    if not isinstance(raw_evidence, list) or not raw_evidence:
        raise InvalidAgentResponseError(
            "поле evidence должно быть непустым списком фактов"
        )

    ctx_map = context.to_dict()
    evidence_items: list[EvidenceItem] = []
    for idx, item in enumerate(raw_evidence):
        if not isinstance(item, dict) or set(item.keys()) != _REQUIRED_EVIDENCE_KEYS:
            raise InvalidAgentResponseError(
                f"элемент evidence[{idx}] должен содержать ровно поля field и value"
            )
        field = item["field"]
        value = item["value"]
        if not isinstance(field, str) or field not in ctx_map:
            raise InvalidAgentResponseError(
                f"поле evidence[{idx}].field отсутствует в переданном контексте"
            )
        expected = ctx_map[field]
        # Строгая проверка типа: True != 1 и False != 0
        if type(value) is not type(expected) or value != expected:
            raise InvalidAgentResponseError(
                f"факт evidence[{idx}] ({field}) не совпадает с контекстом"
            )
        evidence_items.append(EvidenceItem(field=field, value=value))

    return ValidatedProposalData(
        action=action,
        reason=reason,
        evidence=tuple(evidence_items),
        confidence=confidence,
    )
