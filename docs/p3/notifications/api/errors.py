"""Единый формат ошибок HTTP API (docs/api/openapi.yaml, схема Error).

Все ошибки — от валидации JSON до доменных исключений и 500 — возвращают
одно тело: ``code``, ``message`` и (при invalid_params) ``details``.
В ответах никогда не бывает трасс, путей к файлам и SQL.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from notifications.observability import log_event
from notifications.api.middleware import CORRELATION_ID_HEADER
from notifications.errors import (
    AgentTimeoutError,
    DecisionConflictError,
    IdempotencyConflictError,
    InvalidAgentResponseError,
    InvalidParamsError,
    InvalidTransitionError,
    JobNotCompletedError,
    JobNotFoundError,
    ProposalNotFoundError,
    UnknownOperationError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ErrorDetail:
    field: str
    issue: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "issue": self.issue}


class ApiError(Exception):
    """Ошибка входного слоя API, преобразуемая в единый формат Error."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: list[ErrorDetail] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or []


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: list[ErrorDetail] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if details:
        body["details"] = [d.to_dict() for d in details]
    return JSONResponse(status_code=status_code, content=body)


def register_error_handlers(app: FastAPI) -> None:
    """Подключить обработчики всех ошибок к приложению FastAPI."""

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(UnknownOperationError)
    async def handle_unknown_operation(
        _request: Request, exc: UnknownOperationError
    ) -> JSONResponse:
        # В ядре код unknown_operation, в HTTP-контракте openapi.yaml — unknown_channel
        return error_response(400, "unknown_channel", exc.message)

    @app.exception_handler(InvalidParamsError)
    async def handle_invalid_params(
        _request: Request, exc: InvalidParamsError
    ) -> JSONResponse:
        details = [
            ErrorDetail(field=err.field, issue=err.message)
            for err in exc.field_errors
        ]
        return error_response(
            400,
            "invalid_params",
            "параметры запроса некорректны",
            details=details,
        )

    @app.exception_handler(JobNotFoundError)
    async def handle_job_not_found(
        _request: Request, _exc: JobNotFoundError
    ) -> JSONResponse:
        return error_response(404, "notification_not_found", "уведомление не найдено")

    @app.exception_handler(IdempotencyConflictError)
    async def handle_idempotency_conflict(
        _request: Request, exc: IdempotencyConflictError
    ) -> JSONResponse:
        return error_response(409, "idempotency_conflict", exc.message)

    @app.exception_handler(JobNotCompletedError)
    async def handle_job_not_completed(
        _request: Request, exc: JobNotCompletedError
    ) -> JSONResponse:
        return error_response(409, "job_not_completed", exc.message)

    @app.exception_handler(ProposalNotFoundError)
    async def handle_proposal_not_found(
        _request: Request, _exc: ProposalNotFoundError
    ) -> JSONResponse:
        return error_response(404, "proposal_not_found", "предложение не найдено")

    @app.exception_handler(DecisionConflictError)
    async def handle_decision_conflict(
        _request: Request, exc: DecisionConflictError
    ) -> JSONResponse:
        return error_response(409, "decision_conflict", exc.message)

    @app.exception_handler(AgentTimeoutError)
    async def handle_agent_timeout(
        _request: Request, exc: AgentTimeoutError
    ) -> JSONResponse:
        return error_response(504, "agent_timeout", exc.message)

    @app.exception_handler(InvalidAgentResponseError)
    async def handle_invalid_agent_response(
        _request: Request, exc: InvalidAgentResponseError
    ) -> JSONResponse:
        return error_response(502, "invalid_agent_response", exc.message)

    @app.exception_handler(InvalidTransitionError)
    async def handle_invalid_transition(
        _request: Request, exc: InvalidTransitionError
    ) -> JSONResponse:
        if exc.event == "cancel":
            if exc.from_state == "sending":
                msg = "отмена невозможна: отправка уже началась"
            else:
                msg = f"отмена невозможна: уведомление уже в состоянии {exc.from_state}"
            return error_response(409, "cannot_cancel", msg)
        return error_response(409, "cannot_cancel", exc.message)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(
            400,
            "bad_request",
            "некорректный формат запроса",
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        if exc.status_code == 404:
            return error_response(404, "notification_not_found", "ресурс не найден")
        if 400 <= exc.status_code < 500:
            return error_response(exc.status_code, "bad_request", "некорректный запрос")
        return error_response(500, "internal_error", "непредвиденная ошибка сервиса")

    @app.exception_handler(Exception)
    async def handle_unexpected_error(
        _request: Request, exc: Exception
    ) -> JSONResponse:
        log_event(
            logger,
            level=logging.ERROR,
            operation="http_request",
            outcome="error",
            error_code="internal_error",
            exception_type=type(exc).__name__,
        )
        return error_response(500, "internal_error", "непредвиденная ошибка сервиса")

