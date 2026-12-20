"""Воспроизведение отказа внешней зависимости для разбора по журналу (практика 7, п. 7.6).

Команда воспроизведения с выводом безопасного JSON-журнала:
    python -m pytest tests/test_p7_log_investigation.py -v -s

Сценарий использует локальный fake Telegram API (подход практики 6) с сохранением
таймаута попытки, общего предела операции и повторов (практика 6, п. 6.4–6.5).
"""

from __future__ import annotations

import io
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import JobState
from notifications.observability import JsonFormatter
from notifications.registry import Registry
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository
from notifications.tools.http_adapter import HttpProviderAdapter
from notifications.tools.telegram import TelegramTool

URL = "/api/v1/notifications"


class _HangingFakeTelegramServer:
    """Fake Telegram API, воспроизводящий таймаут (до или после приёма сообщения)."""

    def __init__(self, *, accept_before_hang: bool = False) -> None:
        self.accept_before_hang = accept_before_hang
        self.received_requests: list[dict[str, Any]] = []
        self.provider_side_deliveries: list[str] = []
        self._release = threading.Event()
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                idem_key = self.headers.get("Idempotency-Key", "")
                with owner._lock:
                    owner.received_requests.append(
                        {
                            "path": self.path,
                            "idempotency_key": idem_key,
                            "body": json.loads(raw.decode("utf-8")) if raw else None,
                        }
                    )
                    if owner.accept_before_hang and idem_key not in owner.provider_side_deliveries:
                        # Имитация: внешний провайдер успел принять сообщение, но ответ не дошёл
                        owner.provider_side_deliveries.append(idem_key)

                owner._release.wait(timeout=10.0)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture
def log_stream():
    """Перехват структурированных JSON-событий пакета notifications."""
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


@pytest.fixture
def repo(tmp_path: Path) -> SQLiteJobRepository:
    db_path = tmp_path / "jobs.db"
    apply_migrations(db_path)
    return SQLiteJobRepository(db_path)


def _run_timeout_scenario(
    repo: SQLiteJobRepository,
    fake_server: _HangingFakeTelegramServer,
    *,
    create_cid: str,
    status_cid: str,
    idempotency_key: str,
) -> tuple[str, dict[str, Any]]:
    registry = Registry()
    registry.register(
        TelegramTool(HttpProviderAdapter(base_url=fake_server.base_url, timeout=0.08))
    )
    policy = RetryPolicy(
        max_attempts=3,
        base_delay=0.02,
        max_delay=0.02,
        jitter=0.0,
        operation_timeout=5.0,
    )
    dispatcher = Dispatcher(registry=registry, repository=repo, retry_policy=policy)
    app = create_app(repository=repo, registry=registry, dispatcher=dispatcher)

    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "CONFIDENTIAL_USER_ORDER_42",
            },
            headers={
                "Idempotency-Key": idempotency_key,
                "X-Correlation-ID": create_cid,
                "Authorization": "Bearer ARTIFICIAL_SECRET_P76",
            },
        )
        assert created.status_code == 202
        assert created.headers["X-Correlation-ID"] == create_cid
        job_id = created.json()["id"]

        fetched = client.get(
            f"{URL}/{job_id}",
            headers={
                "X-Correlation-ID": status_cid,
                "Authorization": "Bearer ARTIFICIAL_SECRET_P76",
            },
        )
        assert fetched.status_code == 200
        assert fetched.headers["X-Correlation-ID"] == status_cid
        return job_id, fetched.json()


def test_p7_6_reproduce_external_timeout_and_verify_correlated_safe_logs(
    repo: SQLiteJobRepository,
    log_stream: io.StringIO,
):
    # Arrange: fake Telegram API зависает, воспроизводя отказ внешней зависимости
    fake = _HangingFakeTelegramServer(accept_before_hang=False)
    fake.start()
    try:
        # Act
        job_id, status_body = _run_timeout_scenario(
            repo,
            fake,
            create_cid="req-create-p7-6",
            status_cid="req-status-p7-6",
            idempotency_key="p7-6-timeout-demo",
        )
    finally:
        fake.stop()

    raw_logs = log_stream.getvalue()
    print("\n--- SAFE JSON LOG FRAGMENT (p7.6) ---")
    print(raw_logs.strip())
    print("--- END LOG FRAGMENT ---")

    events = [json.loads(line) for line in raw_logs.splitlines() if line.strip()]
    job_events = [e for e in events if e.get("job_id") == job_id]

    # Assert 1: исход Job подтверждён и в API, и в БД
    assert status_body["state"] == "undelivered"
    assert status_body["error"]["code"] == "provider_timeout"
    assert status_body["attempts"] == 3
    stored = repo.get(job_id)
    assert stored.state is JobState.UNDELIVERED
    assert stored.error == "provider_timeout"

    # Assert 2: полная цепочка событий связана по job_id и различает correlation_id запросов
    create_ev = [e for e in job_events if e["operation"] == "create_notification"]
    dispatch_ev = [e for e in job_events if e["operation"] == "job_dispatch"]
    retry_ev = [e for e in job_events if e["operation"] == "job_attempt"]
    status_ev = [e for e in job_events if e["operation"] == "get_notification"]

    assert len(create_ev) == 1
    assert create_ev[0]["outcome"] == "accepted"
    assert create_ev[0]["correlation_id"] == "req-create-p7-6"

    assert [e["outcome"] for e in dispatch_ev] == ["started", "undelivered"]
    assert all(e["correlation_id"] == "req-create-p7-6" for e in dispatch_ev)
    assert dispatch_ev[-1]["error_code"] == "provider_timeout"

    assert len(retry_ev) == 2
    assert [e["attempt"] for e in retry_ev] == [1, 2]
    assert all(e["outcome"] == "retry" for e in retry_ev)
    assert all(e["error_code"] == "provider_timeout" for e in retry_ev)
    assert all(e["correlation_id"] == "req-create-p7-6" for e in retry_ev)

    assert len(status_ev) == 1
    assert status_ev[0]["correlation_id"] == "req-status-p7-6"
    assert status_ev[0]["outcome"] == "undelivered"
    assert status_ev[0]["error_code"] == "provider_timeout"

    # Assert 3: секреты и пользовательские данные не попали в журнал
    assert "ARTIFICIAL_SECRET_P76" not in raw_logs
    assert "CONFIDENTIAL_USER_ORDER_42" not in raw_logs
    assert "987654321" not in raw_logs


def test_p7_6_timeout_logs_are_indistinguishable_when_provider_accepted_before_hang(
    repo: SQLiteJobRepository,
    log_stream: io.StringIO,
):
    """Демонстрация предела диагностики: таймаут в логе не доказывает отсутствие доставки."""
    fake = _HangingFakeTelegramServer(accept_before_hang=True)
    fake.start()
    try:
        job_id, status_body = _run_timeout_scenario(
            repo,
            fake,
            create_cid="req-create-ambiguous",
            status_cid="req-status-ambiguous",
            idempotency_key="p7-6-ambiguous-demo",
        )
    finally:
        fake.stop()

    events = [
        json.loads(line)
        for line in log_stream.getvalue().splitlines()
        if line.strip()
    ]
    job_events = [e for e in events if e.get("job_id") == job_id]
    finish = [e for e in job_events if e["operation"] == "job_dispatch"][-1]

    # В нашем журнале и API Job выглядит точно так же — undelivered / provider_timeout,
    # хотя на стороне внешнего провайдера сообщение уже было принято.
    assert status_body["state"] == "undelivered"
    assert finish["outcome"] == "undelivered"
    assert finish["error_code"] == "provider_timeout"
    assert job_id in fake.provider_side_deliveries
