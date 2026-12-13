"""Регрессионные тесты содержимого ответа внешнего провайдера (практика 6, п. 6.3).

Сценарий нарушения содержимого при валидных HTTP-статусе и заголовках:
Telegram API возвращает 200 OK, Content-Type: application/json, непустой X-Request-Id
и JSON с ``ok: true``, но поле ``result.message_id`` не положительно (0 или отрицательное).
Такой ответ не может считаться успешной доставкой: адаптер обязан вернуть
``bad_provider_response``, а Job в проекте — завершиться в ``undelivered``,
не выдавая клиенту статус ``delivered``.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import JobState
from notifications.registry import Registry
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository
from notifications.tools.base import Failure, SendParams, SendRequest
from notifications.tools.http_adapter import HttpProviderAdapter
from notifications.tools.telegram import TelegramTool

URL = "/api/v1/notifications"
_NO_WAIT = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0)


@dataclass
class _FakeResponse:
    status: int = 200
    headers: dict[str, str] = field(
        default_factory=lambda: {
            "Content-Type": "application/json; charset=utf-8",
            "X-Request-Id": "tg-req-regression-1",
        }
    )
    body: bytes = b'{"ok": true, "result": {"message_id": 0}}'


class _FakeTelegramServer:
    """Управляемый локальный fake-сервер Telegram API для регрессионных тестов."""

    def __init__(self) -> None:
        self.response = _FakeResponse()
        self.received: list[dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                owner.received.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw.decode("utf-8")) if raw else None,
                    }
                )
                cfg = owner.response
                self.send_response(cfg.status)
                for name, value in cfg.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(cfg.body)))
                self.end_headers()
                if cfg.body:
                    self.wfile.write(cfg.body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture
def fake_telegram():
    server = _FakeTelegramServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def repo(tmp_path: Path) -> SQLiteJobRepository:
    db_path = tmp_path / "jobs.db"
    apply_migrations(db_path)
    return SQLiteJobRepository(db_path)


@pytest.mark.parametrize(
    "invalid_message_id",
    [0, -1, -999],
    ids=["zero_message_id", "negative_one", "negative_large"],
)
def test_http_adapter_when_message_id_not_positive_returns_bad_provider_response(
    fake_telegram: _FakeTelegramServer,
    invalid_message_id: int,
):
    # Arrange: 200 OK и валидные заголовки, но некорректный message_id <= 0
    fake_telegram.response = _FakeResponse(
        body=json.dumps(
            {"ok": True, "result": {"message_id": invalid_message_id}}
        ).encode("utf-8")
    )
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)
    request = SendRequest(
        notification_id="notif-reg-1",
        attempt=1,
        params=SendParams(recipient="987654321", text="Проверка содержимого"),
    )

    # Act
    result = adapter.deliver("telegram", request)

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "bad_provider_response"
    assert result.error.kind == "transient"


def test_notification_when_provider_returns_zero_message_id_ends_undelivered(
    fake_telegram: _FakeTelegramServer,
    repo: SQLiteJobRepository,
):
    # Arrange: fake отдаёт 200 OK с валидными заголовками и ok=true,
    # но message_id=0 (ошибочные данные содержимого)
    fake_telegram.response = _FakeResponse(
        body=json.dumps({"ok": True, "result": {"message_id": 0}}).encode("utf-8")
    )
    registry = Registry()
    registry.register(TelegramTool(HttpProviderAdapter(base_url=fake_telegram.base_url)))
    dispatcher = Dispatcher(
        registry=registry,
        repository=repo,
        retry_policy=_NO_WAIT,
        sleep=lambda _: None,
    )
    app = create_app(repository=repo, registry=registry, dispatcher=dispatcher)

    # Act
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Заказ A-101 готов к выдаче",
            },
            headers={"Idempotency-Key": "p6-3-zero-message-id"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")

    # Assert: проект НЕ считает отправку успешной — Job завершается с bad_provider_response
    assert created.status_code == 202
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["attempts"] == 3
    assert body["error"]["code"] == "bad_provider_response"

    stored = repo.get(job_id)
    assert stored.state is JobState.UNDELIVERED
    assert stored.provider_message_id is None
    assert stored.error == "bad_provider_response"
    assert len(fake_telegram.received) == 3
