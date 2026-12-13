"""Тесты ограничения ожидания: таймаут попытки и общий предел операции (практика 6, п. 6.4).

Проверяются два уровня ограничения ожидания:
1. Таймаут одной попытки (``HttpProviderAdapter(timeout=...)``): зависший сервер
   или медленная передача тела обрываются с ``Failure(provider_timeout, transient)``.
2. Общий предел ожидания операции (``RetryPolicy(operation_timeout=...)`` в
   ``Dispatcher``): ограничивает суммарное время всех попыток и пауз между ними,
   передаёт остаток бюджета в ``SendRequest.timeout_seconds`` и переводит Job в
   ``undelivered`` с ``error = provider_timeout``, не давая операции зависнуть.
"""

from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from notifications.api.app import _build_registry, create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import Job, JobState
from notifications.registry import Registry
from notifications.repository import InMemoryJobRepository
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository
from notifications.tools.base import (
    Failure,
    ProviderAdapter,
    SendParams,
    SendRequest,
    Success,
    ToolError,
)
from notifications.tools.email import EmailTool
from notifications.tools.http_adapter import HttpProviderAdapter
from notifications.tools.telegram import TelegramTool

URL = "/api/v1/notifications"
VALID_BODY = json.dumps({"ok": True, "result": {"message_id": 2001}}).encode("utf-8")


@dataclass
class _SlowBehavior:
    """Настройка поведения fake-сервера для имитации задержек и зависаний."""

    status: int = 200
    headers: dict[str, str] = field(
        default_factory=lambda: {
            "Content-Type": "application/json; charset=utf-8",
            "X-Request-Id": "tg-req-timeout-test",
        }
    )
    body: bytes = VALID_BODY
    delay_seconds: float = 0.0
    hang: bool = False
    stall_before_body: bool = False


class _SlowFakeTelegramServer:
    """Управляемый локальный fake-сервер с поддержкой зависаний и задержек.

    Ожидание реализовано через ``threading.Event.wait``, чтобы ``stop()``
    мгновенно разблокировал все зависшие потоки и не замедлял завершение тестов.
    """

    def __init__(self) -> None:
        self.behavior = _SlowBehavior()
        self.received: list[dict[str, Any]] = []
        self._release = threading.Event()
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                with owner._lock:
                    owner.received.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": json.loads(raw.decode("utf-8")) if raw else None,
                        }
                    )
                cfg = owner.behavior

                if cfg.hang:
                    owner._release.wait(timeout=10.0)
                    return

                if cfg.stall_before_body:
                    self.send_response(cfg.status)
                    for name, value in cfg.headers.items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", str(len(cfg.body)))
                    self.end_headers()
                    # Заголовки ушли, тело зависает до закрытия теста
                    owner._release.wait(timeout=10.0)
                    return

                if cfg.delay_seconds > 0:
                    owner._release.wait(timeout=cfg.delay_seconds)
                    if owner._release.is_set():
                        return

                self.send_response(cfg.status)
                for name, value in cfg.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(cfg.body)))
                self.end_headers()
                try:
                    self.wfile.write(cfg.body)
                except OSError:
                    # Клиент уже разорвал соединение по таймауту — это ожидаемо
                    return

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
def slow_telegram():
    server = _SlowFakeTelegramServer()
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


def _sample_request(
    notification_id: str = "notif-timeout-1",
    timeout_seconds: float | None = None,
) -> SendRequest:
    return SendRequest(
        notification_id=notification_id,
        attempt=1,
        params=SendParams(recipient="987654321", text="Проверка таймаутов"),
        timeout_seconds=timeout_seconds,
    )


# ---------------------------------------------------------------------------
# Таймаут одной попытки на уровне HTTP-адаптера
# ---------------------------------------------------------------------------


def test_http_adapter_when_provider_hangs_returns_provider_timeout(
    slow_telegram: _SlowFakeTelegramServer,
):
    # Arrange: fake-сервер зависает и не отдаёт ответ
    slow_telegram.behavior = _SlowBehavior(hang=True)
    adapter = HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=0.1)

    # Act
    started = time.monotonic()
    result = adapter.deliver("telegram", _sample_request())
    elapsed = time.monotonic() - started

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "provider_timeout"
    assert result.error.kind == "transient"
    assert adapter.timeout == 0.1
    assert elapsed < 1.0


def test_http_adapter_when_response_body_stalls_returns_provider_timeout(
    slow_telegram: _SlowFakeTelegramServer,
):
    # Arrange: сервер сразу отдаёт 200 OK и заголовки, но зависает на передаче тела
    slow_telegram.behavior = _SlowBehavior(stall_before_body=True)
    adapter = HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=0.1)

    # Act
    started = time.monotonic()
    result = adapter.deliver("telegram", _sample_request())
    elapsed = time.monotonic() - started

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "provider_timeout"
    assert result.error.kind == "transient"
    assert elapsed < 1.0


def test_http_adapter_caps_attempt_by_remaining_operation_budget(
    slow_telegram: _SlowFakeTelegramServer,
):
    # Arrange: таймаут попытки большой (5.0 с), но остаток бюджета операции — 0.1 с
    slow_telegram.behavior = _SlowBehavior(hang=True)
    adapter = HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=5.0)

    # Act
    started = time.monotonic()
    result = adapter.deliver("telegram", _sample_request(timeout_seconds=0.1))
    elapsed = time.monotonic() - started

    # Assert: запрос прервался по остатку бюджета, не ожидая 5 секунд
    assert isinstance(result, Failure)
    assert result.error.code == "provider_timeout"
    assert elapsed < 1.0


def test_http_adapter_when_remaining_budget_exhausted_skips_network_call(
    slow_telegram: _SlowFakeTelegramServer,
):
    # Arrange
    adapter = HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=5.0)

    # Act
    result = adapter.deliver("telegram", _sample_request(timeout_seconds=0.0))

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "provider_timeout"
    assert slow_telegram.received == []


# ---------------------------------------------------------------------------
# Сквозная проверка в проекте: таймаут попытки + общий предел операции
# ---------------------------------------------------------------------------


def test_notification_when_provider_hangs_stops_within_operation_timeout_and_marks_undelivered(
    slow_telegram: _SlowFakeTelegramServer,
    repo: SQLiteJobRepository,
):
    # Arrange: сервер зависает на каждом запросе.
    # Таймаут попытки = 0.08 с, пауза повтора = 0.06 с, общий предел = 0.22 с.
    # На 3 полные попытки времени не хватит — операция должна остановиться
    # по общему лимиту времени и завершиться в undelivered / provider_timeout.
    slow_telegram.behavior = _SlowBehavior(hang=True)
    registry = Registry()
    registry.register(
        TelegramTool(HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=0.08))
    )
    policy = RetryPolicy(
        max_attempts=3,
        base_delay=0.06,
        max_delay=0.06,
        jitter=0.0,
        operation_timeout=0.22,
    )
    dispatcher = Dispatcher(registry=registry, repository=repo, retry_policy=policy)
    app = create_app(repository=repo, registry=registry, dispatcher=dispatcher)

    # Act
    started = time.monotonic()
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Сообщение при зависшем провайдере",
            },
            headers={"Idempotency-Key": "p6-4-hang-deadline"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")
    elapsed = time.monotonic() - started

    # Assert
    assert created.status_code == 202
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["error"]["code"] == "provider_timeout"
    assert 1 <= body["attempts"] < 3
    assert elapsed < 1.5

    stored = repo.get(job_id)
    assert stored.state is JobState.UNDELIVERED
    assert stored.error == "provider_timeout"
    assert stored.provider_message_id is None
    events = [row["event"] for row in repo.history(job_id)]
    assert events[0] == "created"
    assert events[1] == "start_sending"
    assert events[-1] == "failed"


def test_notification_when_slow_transient_responses_exhaust_operation_timeout_skips_further_retries(
    slow_telegram: _SlowFakeTelegramServer,
    repo: SQLiteJobRepository,
):
    # Arrange: сервер отвечает 503 за 0.12 с (укладывается в таймаут попытки 0.5 с),
    # но при общем пределе операции 0.18 с пауза 0.10 с выведет операцию за дедлайн.
    slow_telegram.behavior = _SlowBehavior(status=503, body=b"{}", delay_seconds=0.12)
    registry = Registry()
    registry.register(
        TelegramTool(HttpProviderAdapter(base_url=slow_telegram.base_url, timeout=0.5))
    )
    policy = RetryPolicy(
        max_attempts=3,
        base_delay=0.10,
        max_delay=0.10,
        jitter=0.0,
        operation_timeout=0.18,
    )
    dispatcher = Dispatcher(registry=registry, repository=repo, retry_policy=policy)
    app = create_app(repository=repo, registry=registry, dispatcher=dispatcher)

    # Act
    started = time.monotonic()
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Медленный 503 от провайдера",
            },
            headers={"Idempotency-Key": "p6-4-slow-503"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")
    elapsed = time.monotonic() - started

    # Assert: повтор не запускался, Job завершился по общему пределу ожидания
    assert created.status_code == 202
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["attempts"] == 1
    assert body["error"]["code"] == "provider_timeout"
    assert len(slow_telegram.received) == 1
    assert elapsed < 1.0


def test_create_app_reads_telegram_provider_timeout_from_env(
    slow_telegram: _SlowFakeTelegramServer,
    repo: SQLiteJobRepository,
    monkeypatch: pytest.MonkeyPatch,
):
    # Arrange: конфигурируем URL и короткий таймаут попытки через env
    slow_telegram.behavior = _SlowBehavior(hang=True)
    monkeypatch.setenv("TELEGRAM_PROVIDER_URL", slow_telegram.base_url)
    monkeypatch.setenv("TELEGRAM_PROVIDER_TIMEOUT", "0.08")

    # Проверяем, что _build_registry действительно прочитал таймаут из env
    built_registry = _build_registry()
    tg_tool = built_registry.get("telegram")
    assert isinstance(tg_tool, TelegramTool)
    assert isinstance(tg_tool._adapter, HttpProviderAdapter)
    assert tg_tool._adapter.timeout == 0.08

    # И проверяем реальную отправку через Dispatcher с max_attempts=1:
    # если бы таймаут 0.08 не применился, попытка ждала бы дефолтные 5.0 с.
    dispatcher = Dispatcher(
        registry=built_registry,
        repository=repo,
        retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, max_delay=0.0, jitter=0.0),
    )
    app = create_app(repository=repo, registry=built_registry, dispatcher=dispatcher)

    # Act
    started = time.monotonic()
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Проверка env таймаута",
            },
            headers={"Idempotency-Key": "p6-4-env-timeout"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")
    elapsed = time.monotonic() - started

    # Assert
    assert created.status_code == 202
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["attempts"] == 1
    assert body["error"]["code"] == "provider_timeout"
    assert elapsed < 1.0


def test_create_app_forwards_explicit_telegram_timeout_parameter(
    slow_telegram: _SlowFakeTelegramServer,
    repo: SQLiteJobRepository,
):
    # Arrange: передаём telegram_provider_url и telegram_timeout напрямую в create_app
    # и проверяем _build_registry с явным аргументом
    built = _build_registry(
        telegram_provider_url=slow_telegram.base_url,
        telegram_timeout=0.07,
    )
    tg_tool = built.get("telegram")
    assert isinstance(tg_tool, TelegramTool)
    assert isinstance(tg_tool._adapter, HttpProviderAdapter)
    assert tg_tool._adapter.timeout == 0.07

    # Сквозная проверка через create_app(..., telegram_timeout=0.05) при зависшем сервере:
    # при дефолтном timeout=5.0 тест занял бы 15+ с, с 0.05 уложится с запасом
    slow_telegram.behavior = _SlowBehavior(hang=True)
    app = create_app(
        repository=repo,
        auto_dispatch=True,
        telegram_provider_url=slow_telegram.base_url,
        telegram_timeout=0.05,
    )

    # Act
    started = time.monotonic()
    with TestClient(app) as client:
        created = client.post(
            URL,
            json={
                "channel": "telegram",
                "recipient": "987654321",
                "text": "Проверка явного telegram_timeout",
            },
            headers={"Idempotency-Key": "p6-4-explicit-timeout"},
        )
        job_id = created.json()["id"]
        fetched = client.get(f"{URL}/{job_id}")
    elapsed = time.monotonic() - started

    # Assert: все 3 попытки завершились по таймауту 0.05 с (включая backoff 1 с + 2 с)
    assert created.status_code == 202
    body = fetched.json()
    assert body["state"] == "undelivered"
    assert body["error"]["code"] == "provider_timeout"
    assert elapsed < 6.0


# ---------------------------------------------------------------------------
# Детерминированные unit-тесты дедлайна Dispatcher и валидации конфига
# ---------------------------------------------------------------------------


class _AdvancingClock:
    """Управляемые часы для детерминированных тестов дедлайна без реального ожидания."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ClockAdvancingAdapter(ProviderAdapter):
    """Адаптер, сдвигающий виртуальные часы на заданное время каждой попытки."""

    def __init__(self, clock: _AdvancingClock, attempt_cost: float) -> None:
        self._clock = clock
        self._cost = attempt_cost
        self.seen_timeouts: list[float | None] = []

    def deliver(self, channel: str, request: SendRequest):
        self.seen_timeouts.append(request.timeout_seconds)
        self._clock.advance(self._cost)
        return Failure(
            ToolError(
                code="provider_unavailable",
                kind="transient",
                message="временный сбой",
            )
        )


def test_dispatcher_when_retry_delay_exceeds_remaining_operation_timeout_stops_without_sleep():
    # Arrange: общий предел 5.0 с, первая попытка съела 3.5 с, пауза повтора 2.0 с > остатка 1.5 с
    clock = _AdvancingClock()
    adapter = _ClockAdvancingAdapter(clock, attempt_cost=3.5)
    registry = Registry()
    registry.register(EmailTool(adapter))
    repo = InMemoryJobRepository()
    job = Job("job-deadline-1", "email", "user@example.com", "Привет")
    repo.add(job)
    sleeps: list[float] = []
    policy = RetryPolicy(
        max_attempts=3,
        base_delay=2.0,
        max_delay=10.0,
        jitter=0.0,
        operation_timeout=5.0,
    )
    dispatcher = Dispatcher(
        registry=registry,
        repository=repo,
        retry_policy=policy,
        sleep=sleeps.append,
        clock=clock,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "provider_timeout"
    assert result.attempts == 1
    assert sleeps == []
    assert adapter.seen_timeouts == [5.0]


def test_dispatcher_when_deadline_expires_during_sleep_stops_before_next_attempt():
    # Arrange: пауза 1.0 с укладывается в остаток 2.0 с, но во время сна время ушло за дедлайн
    clock = _AdvancingClock()
    adapter = _ClockAdvancingAdapter(clock, attempt_cost=3.0)
    registry = Registry()
    registry.register(EmailTool(adapter))
    repo = InMemoryJobRepository()
    job = Job("job-deadline-2", "email", "user@example.com", "Привет")
    repo.add(job)

    def slow_sleep(seconds: float) -> None:
        clock.advance(seconds + 2.0)

    policy = RetryPolicy(
        max_attempts=3,
        base_delay=1.0,
        max_delay=10.0,
        jitter=0.0,
        operation_timeout=5.0,
    )
    dispatcher = Dispatcher(
        registry=registry,
        repository=repo,
        retry_policy=policy,
        sleep=slow_sleep,
        clock=clock,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "provider_timeout"
    assert result.attempts == 1
    assert len(adapter.seen_timeouts) == 1


@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1.0, math.nan, math.inf, True],
    ids=["zero", "negative", "nan", "inf", "bool"],
)
def test_retry_policy_when_operation_timeout_invalid_raises_value_error(bad_timeout: Any):
    # Arrange / Act / Assert
    with pytest.raises(ValueError):
        RetryPolicy(operation_timeout=bad_timeout)


@pytest.mark.parametrize(
    "bad_timeout",
    [math.nan, math.inf, True],
    ids=["nan", "inf", "bool"],
)
def test_http_adapter_when_timeout_non_finite_or_bool_raises_value_error(bad_timeout: Any):
    # Arrange / Act / Assert
    with pytest.raises(ValueError):
        HttpProviderAdapter(base_url="http://127.0.0.1:8000", timeout=bad_timeout)
