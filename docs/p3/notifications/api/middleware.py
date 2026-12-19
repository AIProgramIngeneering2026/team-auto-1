"""HTTP middleware для назначения и проброса correlation ID"""

from __future__ import annotations

import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from notifications.observability import reset_correlation_id, set_correlation_id

CORRELATION_ID_HEADER = "X-Correlation-ID"
_MAX_CORRELATION_ID_LEN = 128


def _resolve_correlation_id(raw_value: str | None) -> str:
    """Принять валидный ASCII correlation ID от клиента или сгенерировать новый UUID."""
    if (
        raw_value
        and len(raw_value) <= _MAX_CORRELATION_ID_LEN
        and all(33 <= ord(ch) <= 126 for ch in raw_value)
    ):
        return raw_value
    return str(uuid.uuid4())


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Назначает уникальный correlation_id каждому HTTP-запросу."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        correlation_id = _resolve_correlation_id(
            request.headers.get(CORRELATION_ID_HEADER)
        )
        request.state.correlation_id = correlation_id
        token = set_correlation_id(correlation_id)
        try:
            response = await call_next(request)
        finally:
            reset_correlation_id(token)

        response.headers[CORRELATION_ID_HEADER] = correlation_id
        return response
