"""Тесты структурированного журнала и связи событий"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import Job
from notifications.observability import JsonFormatter
from notifications.registry import Registry
from notifications.repository import InMemoryJobRepository
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter

URL = "/api/v1/notifications"
_NO_WAIT = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0)


@pytest.fixture
def log_stream():
    """Перехватывает JSON-строки журнала пакета notifications в память."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    pkg_logger = logging.getLogger("notifications")
    prev_level = pkg_logger.level
    pkg_logger.setLevel(logging.INFO)
    pkg_logger.addHandler(handler)
    try:
        yield buf
    finally:
        pkg_logger.removeHandler(handler)
        pkg_logger.setLevel(prev_level)


def _parse_events(stream: io.StringIO) -> list[dict[str, Any]]:
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _make_email_registry(scenario: str) -> Registry:
    reg = Registry()
    reg.register(EmailTool(StubAdapter(scenario)))
    return reg


# ---------------------------------------------------------------------------
# 7.1 События Job: начало и завершение (успех и предусмотренный отказ)
# ---------------------------------------------------------------------------


def test_job_events_on_success_contain_required_structured_fields(log_stream):
    # Arrange
    repo = InMemoryJobRepository()
    job = Job("job-ok-1", "email", "user@example.com", "Привет!")
    repo.add(job)
    dispatcher = Dispatcher(
        registry=_make_email_registry("ok"),
        repository=repo,
        retry_policy=_NO_WAIT,
        sleep=lambda _: None,
    )

    # Act
    dispatcher.dispatch(job.id)
    events = _parse_events(log_stream)

    # Assert
    dispatch_events = [e for e in events if e.get("operation") == "job_dispatch"]
    assert [e["outcome"] for e in dispatch_events] == ["started", "delivered"]
    for event in dispatch_events:
        assert isinstance(event["timestamp"], str) and event["timestamp"]
        assert event["level"] == "INFO"
        assert event["job_id"] == "job-ok-1"
        assert event["operation"] == "job_dispatch"


@pytest.mark.parametrize(
    "scenario,expected_error",
    [
        ("rejected", "recipient_rejected"),
        ("timeout", "provider_timeout"),
    ],
    ids=["permanent_failure", "transient_exhausted"],
)
def test_job_events_on_expected_failure_contain_error_code(
    log_stream, scenario: str, expected_error: str
):
    # Arrange
    repo = InMemoryJobRepository()
    job = Job(f"job-fail-{scenario}", "email", "user@example.com", "Привет!")
    repo.add(job)
    dispatcher = Dispatcher(
        registry=_make_email_registry(scenario),
        repository=repo,
        retry_policy=_NO_WAIT,
        sleep=lambda _: None,
    )

    # Act
    dispatcher.dispatch(job.id)
    events = _parse_events(log_stream)

    # Assert
    dispatch_events = [e for e in events if e.get("operation") == "job_dispatch"]
    assert [e["outcome"] for e in dispatch_events] == ["started", "undelivered"]
    finish = dispatch_events[-1]
    assert isinstance(finish["timestamp"], str) and finish["timestamp"]
    assert finish["level"] == "WARNING"
    assert finish["job_id"] == job.id
    assert finish["operation"] == "job_dispatch"
    assert finish["error_code"] == expected_error


# ---------------------------------------------------------------------------
# 7.2 Связь событий (correlation ID) и отсутствие секретов в журнале
# ---------------------------------------------------------------------------


def test_correlation_id_links_create_background_and_status_requests(
    tmp_path: Path, log_stream
):
    # Arrange
    db_path = tmp_path / "jobs.db"
    apply_migrations(db_path)
    repo = SQLiteJobRepository(db_path)
    reg = _make_email_registry("ok")
    dispatcher = Dispatcher(
        registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None
    )
    app = create_app(repository=repo, registry=reg, dispatcher=dispatcher)

    # Act: два разных HTTP-запроса — создание и проверка статуса
    with TestClient(app) as client:
        post_resp = client.post(
            URL,
            json={"channel": "email", "recipient": "user@example.com", "text": "Заказ готов"},
            headers={"Idempotency-Key": "p7-corr-1"},
        )
        job_id = post_resp.json()["id"]
        get_resp = client.get(f"{URL}/{job_id}")

    events = _parse_events(log_stream)

    # Assert: запросы различимы по X-Correlation-ID
    post_cid = post_resp.headers.get("X-Correlation-ID")
    get_cid = get_resp.headers.get("X-Correlation-ID")
    assert post_cid and get_cid
    assert post_cid != get_cid

    # Все события этой Job связаны по job_id
    job_events = [e for e in events if e.get("job_id") == job_id]
    create_events = [e for e in job_events if e["operation"] == "create_notification"]
    bg_events = [e for e in job_events if e["operation"] == "job_dispatch"]
    status_events = [e for e in job_events if e["operation"] == "get_notification"]

    assert len(create_events) == 1
    assert create_events[0]["correlation_id"] == post_cid

    assert [e["outcome"] for e in bg_events] == ["started", "delivered"]
    assert all(e["correlation_id"] == post_cid for e in bg_events)

    assert len(status_events) == 1
    assert status_events[0]["correlation_id"] == get_cid
    assert status_events[0]["outcome"] == "delivered"


def test_logs_never_contain_secrets_or_user_document_content(
    tmp_path: Path, log_stream
):
    # Arrange
    db_path = tmp_path / "jobs.db"
    apply_migrations(db_path)
    repo = SQLiteJobRepository(db_path)
    secret_token = "ARTIFICIAL_SECRET_TOKEN_XYZ_987654"
    secret_doc = "CONFIDENTIAL_USER_DOCUMENT_BODY_123456"

    # Прогоняем и успех, и предусмотренный отказ провайдера, и 400 валидации
    for scenario, key in (("ok", "sec-ok"), ("rejected", "sec-fail")):
        reg = _make_email_registry(scenario)
        dispatcher = Dispatcher(
            registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None
        )
        app = create_app(repository=repo, registry=reg, dispatcher=dispatcher)
        with TestClient(app) as client:
            created = client.post(
                URL,
                json={
                    "channel": "email",
                    "recipient": "user@example.com",
                    "text": secret_doc,
                },
                headers={
                    "Idempotency-Key": key,
                    "Authorization": f"Bearer {secret_token}",
                },
            )
            assert created.status_code == 202
            client.get(
                f"{URL}/{created.json()['id']}",
                headers={"Authorization": f"Bearer {secret_token}"},
            )
            # Невалидный запрос с тем же секретом в заголовке и тексте
            bad = client.post(
                URL,
                json={"channel": "email", "recipient": "bad-email", "text": secret_doc},
                headers={
                    "Idempotency-Key": f"{key}-bad",
                    "Authorization": f"Bearer {secret_token}",
                },
            )
            assert bad.status_code == 400

    # Assert
    raw_logs = log_stream.getvalue()
    assert raw_logs.strip()
    assert secret_token not in raw_logs
    assert secret_doc not in raw_logs

def test_middleware_preserves_valid_incoming_correlation_id_and_replaces_invalid(
    tmp_path: Path,
):
    db_path = tmp_path / "jobs.db"
    apply_migrations(db_path)
    repo = SQLiteJobRepository(db_path)
    app = create_app(repository=repo, registry=_make_email_registry("ok"))

    with TestClient(app) as client:
        ok_resp = client.get(
            "/api/v1/healthz", headers={"X-Correlation-ID": "client-req-123"}
        )
        bad_resp = client.get(
            "/api/v1/healthz", headers={"X-Correlation-ID": "invalid id with spaces"}
        )

    assert ok_resp.headers["X-Correlation-ID"] == "client-req-123"
    assert bad_resp.headers["X-Correlation-ID"] != "invalid id with spaces"
    assert bad_resp.headers["X-Correlation-ID"]


def test_log_event_strips_forbidden_keys_recursively(log_stream):
    from notifications.observability import log_event

    pkg_logger = logging.getLogger("notifications.test")
    log_event(
        pkg_logger,
        operation="security_check",
        outcome="ok",
        text="TOP_SECRET_TEXT",
        api_token="TOP_SECRET_TOKEN",
        nested={"password": "TOP_SECRET_PASSWORD", "safe": "visible"},
    )

    events = _parse_events(log_stream)
    assert len(events) == 1
    assert events[0]["nested"] == {"safe": "visible"}
    raw = log_stream.getvalue()
    assert "TOP_SECRET_TEXT" not in raw
    assert "TOP_SECRET_TOKEN" not in raw
    assert "TOP_SECRET_PASSWORD" not in raw