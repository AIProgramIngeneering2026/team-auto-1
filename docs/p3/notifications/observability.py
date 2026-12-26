"""Структурированное JSON-логирование и correlation ID (практика 7, п. 7.1–7.2)."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, TextIO

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)

#: Поля, которые запрещено записывать в журнал.
_FORBIDDEN_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "authorization",
    "cookie",
)
_FORBIDDEN_EXACT_KEYS = frozenset(
    {
        "text",
        "body",
        "payload",
        "recipient",
        "headers",
        "comment",
        "operator_comment",
        "reason",
        "evidence",
        "idempotency_key",
        "idempotency-key",
        "request_hash",
    }
)

def get_correlation_id() -> str | None:
    return _correlation_id.get()

def set_correlation_id(value: str | None) -> Token[str | None]:
    return _correlation_id.set(value)

def reset_correlation_id(token: Token[str | None]) -> None:
    _correlation_id.reset(token)

@contextmanager
def correlation_context(correlation_id: str | None) -> Generator[None, None, None]:
    """Установить correlation_id на время блока, не затирая уже активный, если передан None."""
    if correlation_id is None:
        yield
        return
    token = set_correlation_id(correlation_id)
    try:
        yield
    finally:
        reset_correlation_id(token)

def _is_forbidden_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _FORBIDDEN_EXACT_KEYS:
        return True
    return any(part in lowered for part in _FORBIDDEN_KEY_PARTS)

def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _sanitize_fields(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value

def _sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        k: _sanitize_value(v)
        for k, v in fields.items()
        if v is not None and not _is_forbidden_key(k)
    }

class JsonFormatter(logging.Formatter):
    """Форматирует записи журнала в JSON Lines (одна строка = одно событие)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }

        structured = getattr(record, "structured", None)
        if isinstance(structured, dict):
            payload.update(_sanitize_fields(structured))
        else:
            payload["operation"] = "log"
            payload["message"] = record.getMessage()

        if "correlation_id" not in payload:
            active_cid = get_correlation_id()
            if active_cid is not None:
                payload["correlation_id"] = active_cid

        return json.dumps(payload, ensure_ascii=False)

def configure_logging(
    stream: TextIO | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Настроить JSON-вывод в stdout для пакета notifications (идемпотентно)."""
    root_pkg_logger = logging.getLogger("notifications")
    root_pkg_logger.setLevel(level)
    root_pkg_logger.propagate = False

    has_json_handler = any(
        getattr(h, "_is_notifications_json_handler", False)
        for h in root_pkg_logger.handlers
    )
    if not has_json_handler:
        handler = logging.StreamHandler(stream or sys.stdout)
        handler.setFormatter(JsonFormatter())
        handler._is_notifications_json_handler = True  # type: ignore[attr-defined]
        root_pkg_logger.addHandler(handler)

    return root_pkg_logger

def log_event(
    logger: logging.Logger,
    *,
    operation: str,
    level: int = logging.INFO,
    job_id: str | None = None,
    outcome: str | None = None,
    error_code: str | None = None,
    correlation_id: str | None = None,
    **fields: Any,
) -> None:
    """Записать одно структурированное событие без секретов и пользовательских данных."""
    cid = correlation_id if correlation_id is not None else get_correlation_id()
    event_data: dict[str, Any] = {
        "operation": operation,
        "job_id": job_id,
        "correlation_id": cid,
        "outcome": outcome,
        "error_code": error_code,
        **fields,
    }
    logger.log(level, operation, extra={"structured": _sanitize_fields(event_data)})
