"""Тесты HTTP-адаптера Telegram и контракта ответа по пунктам 6.1 и 6.2.

6.1: операция отправки в telegram проходит через HttpProviderAdapter с подменяемым
     адресом зависимости; успешный вызов подтверждает результат в проекте
     (состояние Job в SQLite, provider_message_id и история переходов).
6.2: проверяются HTTP-статус и обязательные заголовки; при нарушении адаптер
     возвращает bad_provider_response, включая случай, когда тело валидно
     и читается, но HTTP-ответ нарушает контракт.
"""

from __future__ import annotations

import json
import threading
from collections import deque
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
from notifications.tools.base import Failure, SendParams, SendRequest, Success
from notifications.tools.http_adapter import HttpProviderAdapter
from notifications.tools.telegram import TelegramTool

URL = "/api/v1/notifications"
VALID_BODY = {"ok": True, "result": {"message_id": 1001}}
_NO_WAIT = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0)


@dataclass
class _StubResponse:
    status: int = 200
    accepted_before_error: bool = False
    headers: dict[str, str] = field(
        default_factory=lambda: {
            "Content-Type": "application/json; charset=utf-8",
            "X-Request-Id": "tg-req-001",
        }
    )
    body: bytes = field(
        default_factory=lambda: json.dumps(VALID_BODY).encode("utf-8")
    )


class _LocalFakeTelegramServer:
    """Минимальный локальный HTTP-сервер, имитирующий Telegram Bot API."""

    def __init__(self) -> None:
        self.next_response = _StubResponse()
        self.responses: deque[_StubResponse] = deque()
        self.deliveries: dict[str, _StubResponse] = {}
        self._lock = threading.Lock()
        self.received: list[dict[str, Any]] = []

        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                provider.received.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw.decode("utf-8")) if raw else None,
                    }
                )
                key = self.headers.get("Idempotency-Key")
                cfg = provider.respond(key)
                body = b"" if cfg.status == 204 else cfg.body
                self.send_response(cfg.status)
                for name, value in cfg.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return  # не засоряем вывод pytest

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def respond(self, key: str | None) -> _StubResponse:
        """Повтор возвращает результат уже выполненной отправки."""
        with self._lock:
            if not key:
                return _StubResponse(status=400, body=b"{}")
            if key in self.deliveries:
                return self.deliveries[key]
            cfg = self.responses.popleft() if self.responses else self.next_response
            if cfg.accepted_before_error:
                self.deliveries[key] = _StubResponse()
            elif cfg.status == 200:
                self.deliveries[key] = cfg
            return cfg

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
    server = _LocalFakeTelegramServer()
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


def _sample_request(notification_id: str = "notif-1") -> SendRequest:
    return SendRequest(
        notification_id=notification_id,
        attempt=1,
        params=SendParams(recipient="987654321", text="Привет!"),
    )


# ---------------------------------------------------------------------------
# 6.1. Адаптер и успешный вызов (уровень адаптера и полный путь в проекте)
# ---------------------------------------------------------------------------


def test_http_adapter_deliver_when_response_matches_contract_returns_success(
    fake_telegram: _LocalFakeTelegramServer,
):
    # Arrange
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)

    # Act
    result = adapter.deliver("telegram", _sample_request("notif-42"))

    # Assert
    assert isinstance(result, Success)
    assert result.provider_message_id == "1001"
    assert len(fake_telegram.received) == 1
    sent = fake_telegram.received[0]
    assert sent["path"] == "/sendMessage"
    assert sent["headers"]["idempotency-key"] == "notif-42"
    assert sent["body"] == {
        "chat_id": "987654321",
        "text": "Привет!",
    }


def test_create_notification_with_telegram_http_adapter_delivers_and_persists_result(
    fake_telegram: _LocalFakeTelegramServer,
    repo: SQLiteJobRepository,
    monkeypatch: pytest.MonkeyPatch,
):
    # Arrange: подмена адреса внешней зависимости через переменную окружения
    monkeypatch.setenv("TELEGRAM_PROVIDER_URL", fake_telegram.base_url)
    app = create_app(repository=repo, auto_dispatch=True)

    # Act
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Заказ A-101 передан в доставку",
            },
            headers={"Idempotency-Key": "p6-tg-happy-1"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")

    # Assert: результат операции подтверждён через HTTP API и в SQLite
    assert created.status_code == 202
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["state"] == "delivered"
    assert body["channel"] == "telegram"
    assert body["attempts"] == 1
    assert "error" not in body

    stored = repo.get(job_id)
    assert stored.state is JobState.DELIVERED
    assert stored.provider_message_id == "1001"
    assert [(row["to_state"], row["event"]) for row in repo.history(job_id)] == [
        ("accepted", "created"),
        ("sending", "start_sending"),
        ("delivered", "delivered"),
    ]
    assert len(fake_telegram.received) == 1
    assert fake_telegram.received[0]["headers"]["idempotency-key"] == job_id
    assert fake_telegram.received[0]["body"] == {
        "chat_id": "987654321",
        "text": "Заказ A-101 передан в доставку",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "ftp://example.com"},
        {"base_url": ""},
        {"base_url": "http://127.0.0.1:8000", "timeout": 0},
        {"base_url": "http://127.0.0.1:8000", "timeout": -1.0},
    ],
)
def test_http_adapter_init_when_config_invalid_raises_value_error(kwargs: dict[str, Any]):
    # Arrange / Act / Assert
    with pytest.raises(ValueError):
        HttpProviderAdapter(**kwargs)


# ---------------------------------------------------------------------------
# 6.2. Контракт ответа: статус и обязательные заголовки
#      (тело валидно и читается, но HTTP-ответ нарушает контракт)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_status",
    [201, 202, 204, 400],
    ids=["http_201", "http_202_instead_of_200", "http_204", "http_400"],
)
def test_http_adapter_when_body_valid_but_status_violates_contract_returns_bad_response(
    fake_telegram: _LocalFakeTelegramServer,
    bad_status: int,
):
    # Arrange: тело полностью валидное JSON, заголовки в порядке, но статус не 200
    fake_telegram.next_response = _StubResponse(status=bad_status)
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)

    # Act
    result = adapter.deliver("telegram", _sample_request())

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "bad_provider_response"
    assert result.error.kind == "transient"


@pytest.mark.parametrize(
    "bad_headers",
    [
        {"Content-Type": "text/plain; charset=utf-8", "X-Request-Id": "tg-req-1"},
        {"Content-Type": "text/html", "X-Request-Id": "tg-req-1"},
        {"X-Request-Id": "tg-req-1"},  # Content-Type отсутствует
        {"Content-Type": "application/json"},  # X-Request-Id отсутствует
        {"Content-Type": "application/json", "X-Request-Id": "   "},  # пустой X-Request-Id
    ],
    ids=[
        "content_type_text_plain",
        "content_type_text_html",
        "missing_content_type",
        "missing_request_id",
        "blank_request_id",
    ],
)
def test_http_adapter_when_body_valid_but_headers_violate_contract_returns_bad_response(
    fake_telegram: _LocalFakeTelegramServer,
    bad_headers: dict[str, str],
):
    # Arrange: статус 200 и валидное JSON-тело, но заголовки нарушают контракт
    fake_telegram.next_response = _StubResponse(status=200, headers=bad_headers)
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)

    # Act
    result = adapter.deliver("telegram", _sample_request())

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "bad_provider_response"
    assert result.error.kind == "transient"


def test_notification_when_body_readable_but_content_type_wrong_ends_undelivered(
    fake_telegram: _LocalFakeTelegramServer,
    repo: SQLiteJobRepository,
):
    # Arrange: сервер отдаёт читаемое валидное JSON-тело и статус 200,
    # но с Content-Type: text/plain вместо application/json
    fake_telegram.next_response = _StubResponse(
        status=200,
        headers={"Content-Type": "text/plain", "X-Request-Id": "tg-req-bad-ct"},
        body=json.dumps(VALID_BODY).encode("utf-8"),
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
                "text": "Проверка контракта заголовков",
            },
            headers={"Idempotency-Key": "p6-tg-bad-header-1"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")

    # Assert: проект НЕ засчитал доставку как успешную
    assert created.status_code == 202
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["attempts"] == 3
    assert body["error"]["code"] == "bad_provider_response"
    assert len(fake_telegram.received) == 3


@pytest.mark.parametrize(
    "responses, attempts, error",
    [
        ([_StubResponse(status=503)], 2, None),
        ([_StubResponse(status=503, accepted_before_error=True),
          _StubResponse(status=403)], 2, None),
        ([_StubResponse(status=403)], 1, "recipient_rejected"),
        ([_StubResponse(status=503)] * 3, 3, "provider_unavailable"),
        ([_StubResponse(status=429, headers={"Retry-After": "31"})], 1, "provider_timeout"),
    ],
    ids=["recovery", "accepted-before-503", "permanent", "attempt-limit", "deadline"],
)
def test_telegram_bounded_retries(fake_telegram, repo, responses, attempts, error):
    fake_telegram.responses.extend(responses)
    registry = Registry()
    registry.register(TelegramTool(HttpProviderAdapter(fake_telegram.base_url)))
    pauses = []
    dispatcher = Dispatcher(
        registry=registry, repository=repo, retry_policy=_NO_WAIT, sleep=pauses.append,
    )
    app = create_app(repository=repo, registry=registry, dispatcher=dispatcher)
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={"channel": "telegram", "recipient": "987654321", "text": "Заказ принят"},
            headers={"Idempotency-Key": "p6-retries"},
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        job = client.get(f"{URL}/{job_id}").json()

    assert job["attempts"] == attempts
    assert len(pauses) == attempts - 1
    assert len(fake_telegram.received) == attempts
    for call in fake_telegram.received:
        assert call["headers"]["idempotency-key"] == job_id
        assert call["body"] == {"chat_id": "987654321", "text": "Заказ принят"}
    if error is None:
        assert job["state"] == "delivered"
        assert repo.get(job_id).provider_message_id == "1001"
        assert list(fake_telegram.deliveries) == [job_id]
    else:
        assert job["state"] == "undelivered"
        assert job["error"]["code"] == error
        assert not fake_telegram.deliveries


# ---------------------------------------------------------------------------
# Маппинг HTTP-ошибок и некорректного тела в коды ToolError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,headers,expected_code,expected_kind,expected_retry_after",
    [
        (503, {}, "provider_unavailable", "transient", None),
        (429, {"Retry-After": "12"}, "rate_limited", "transient", 12),
        (429, {"Retry-After": "invalid"}, "rate_limited", "transient", None),
        (403, {}, "recipient_rejected", "permanent", None),
    ],
    ids=["http_503", "http_429_numeric", "http_429_non_numeric", "http_403_blocked_bot"],
)
def test_http_adapter_when_provider_returns_error_status_maps_to_tool_error(
    fake_telegram: _LocalFakeTelegramServer,
    status: int,
    headers: dict[str, str],
    expected_code: str,
    expected_kind: str,
    expected_retry_after: int | None,
):
    # Arrange
    fake_telegram.next_response = _StubResponse(status=status, headers=headers, body=b"{}")
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)

    # Act
    result = adapter.deliver("telegram", _sample_request())

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == expected_code
    assert result.error.kind == expected_kind
    assert result.error.retry_after_seconds == expected_retry_after


@pytest.mark.parametrize(
    "raw_body",
    [
        b"{broken json",
        b"[]",
        b'{"ok": false, "description": "Bad Request: chat not found"}',
        b'{"ok": true, "result": {}}',
        b'{"ok": true, "result": {"message_id": true}}',
    ],
    ids=[
        "invalid_json",
        "json_array",
        "ok_false_with_200",
        "missing_message_id",
        "bool_message_id",
    ],
)
def test_http_adapter_when_body_invalid_returns_bad_provider_response(
    fake_telegram: _LocalFakeTelegramServer,
    raw_body: bytes,
):
    # Arrange
    fake_telegram.next_response = _StubResponse(status=200, body=raw_body)
    adapter = HttpProviderAdapter(base_url=fake_telegram.base_url)

    # Act
    result = adapter.deliver("telegram", _sample_request())

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "bad_provider_response"
    assert result.error.kind == "transient"
