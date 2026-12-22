"""Явные ошибки домена.

Ошибки домена — это не «молчаливое игнорирование» и не исключение
«на всякий случай»: каждая ошибка имеет стабильный машинный код ``code``
и человекочитаемое сообщение. Вызывающий код (входной слой, Dispatcher)
переводит их в HTTP-коды контракта (409 cannot_cancel и т.п.).
"""

from __future__ import annotations


class NotificationError(Exception):
    """Базовый класс явных ошибок домена сервиса уведомлений."""

    code: str = "domain_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidTransitionError(NotificationError):
    """Недопустимый переход состояния Job.

    Возникает в самом Job в момент попытки перехода, которого нет в таблице
    разрешённых переходов (диаграмма состояний из практики 2).
    Состояние Job при этом не меняется.
    """

    code = "invalid_transition"

    def __init__(self, from_state: str, to_state: str, event: str) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.event = event
        super().__init__(
            f"недопустимый переход состояния Job: {from_state} -> {to_state} "
            f"(событие '{event}')"
        )


class UnknownOperationError(NotificationError):
    """Неизвестная операция (канал), запрошенная у Registry.

    Registry.get(name) не нашёл Tool с таким именем. Код ошибки наш
    собственный: ``unknown_operation``.
    """

    code = "unknown_operation"

    def __init__(self, operation: str, known: list[str] | None = None) -> None:
        self.operation = operation
        self.known = list(known) if known else []
        hint = f", известные операции: {', '.join(self.known)}" if self.known else ""
        super().__init__(f"неизвестная операция: {operation!r}{hint}")


class JobNotFoundError(NotificationError):
    """Job с таким id нет в хранилище (в API это 404 notification_not_found)."""

    code = "notification_not_found"

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f"уведомление не найдено: {job_id!r}")


class InvalidParamsError(NotificationError):
    """Неверные параметры Tool: код ``invalid_params`` и указание поля.

    Строится из результата ``Tool.validate()`` (список ``FieldError``).
    Поле ``field`` берётся из ПЕРВОЙ ошибки, как требует tool-contract.md
    (раздел 3); ``details`` — по элементу на каждое неверное поле, в формате
    ``details`` из openapi.yaml (``field`` + ``issue``).
    """

    code = "invalid_params"

    def __init__(self, field_errors) -> None:
        if not field_errors:
            raise ValueError("InvalidParamsError требует хотя бы одну ошибку поля")
        self.field_errors = list(field_errors)
        self.field: str = self.field_errors[0].field
        self.details = [
            {"field": e.field, "issue": e.message} for e in self.field_errors
        ]
        fields = ", ".join(f"{e.field} ({e.code})" for e in self.field_errors)
        super().__init__(f"неверные параметры: {fields}")


class IdempotencyConflictError(NotificationError):
    """Тот же ``Idempotency-Key``, но другое тело запроса (ADR-0002).

    В API это ``409 idempotency_conflict``. Job при этом не создаётся.
    """

    code = "idempotency_conflict"

    def __init__(self, idempotency_key: str) -> None:
        # сам ключ в сообщение не кладём: оно уходит в логи
        self.idempotency_key = idempotency_key
        super().__init__("Idempotency-Key уже использован с другим телом запроса")


class JobNotCompletedError(NotificationError):
    """Анализ запрошен для незавершённого Job (accepted / sending).

    В API это ``409 job_not_completed``. Агент при этом не вызывается.
    """

    code = "job_not_completed"

    def __init__(self, job_id: str, state: str) -> None:
        self.job_id = job_id
        self.state = state
        super().__init__(
            f"анализ доступен только для завершённого уведомления (текущее состояние: {state})"
        )


class ProposalNotFoundError(NotificationError):
    """Предложение агента с таким id не найдено (в API это 404 proposal_not_found)."""

    code = "proposal_not_found"

    def __init__(self, proposal_id: str) -> None:
        self.proposal_id = proposal_id
        super().__init__(f"предложение не найдено: {proposal_id!r}")


class DecisionConflictError(NotificationError):
    """Попытка изменить уже сохранённое решение или комментарий оператора.

    В API это ``409 decision_conflict``.
    """

    code = "decision_conflict"

    def __init__(self, proposal_id: str) -> None:
        self.proposal_id = proposal_id
        super().__init__(
            "решение для этого предложения уже записано с другим выбором или комментарием"
        )


class AgentTimeoutError(NotificationError):
    """Агент анализа не ответил за отведённый таймаут (в API это 504 agent_timeout)."""

    code = "agent_timeout"

    def __init__(self, message: str = "агент анализа не ответил за отведённый таймаут") -> None:
        super().__init__(message)


class InvalidAgentResponseError(NotificationError):
    """Ответ агента нарушил контракт предложения (в API это 502 invalid_agent_response)."""

    code = "invalid_agent_response"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(f"некорректный ответ агента анализа: {detail}")
