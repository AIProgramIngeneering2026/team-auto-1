"""Модульные тесты Dispatcher, RetryPolicy и обработки падений Tool.

Все внешние зависимости изолированы:
- хранилище — InMemoryJobRepository (fake);
- провайдеры — StubAdapter / сценарные fake-адаптеры и сломанные Tool;
- ожидание между повторами — список delays вместо time.sleep (spy).

Структура каждого теста: Arrange / Act / Assert.
Нейминг: test_<что>_<при_каких_условиях>_<ожидаемый_результат>.
"""

from __future__ import annotations

import math
import random
from typing import Any

import pytest

from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.errors import InvalidTransitionError, JobNotFoundError
from notifications.job import Job, JobState
from notifications.registry import Registry
from notifications.repository import InMemoryJobRepository
from notifications.tools.base import (
    Failure,
    ProviderAdapter,
    SendParams,
    SendRequest,
    Success,
    Tool,
    ToolError,
    ToolResult,
)
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter


# ---------------------------------------------------------------------------
# Вспомогательные fake/spy-объекты для полной изоляции
# ---------------------------------------------------------------------------


class SequenceAdapter(ProviderAdapter):
    """Fake-адаптер: на каждый вызов deliver() отдаёт следующий результат из списка."""

    def __init__(self, results: list[ToolResult]) -> None:
        self._results = list(results)
        self.calls: list[SendRequest] = []

    def deliver(self, channel: str, request: SendRequest) -> ToolResult:
        self.calls.append(request)
        return self._results.pop(0)


class RaisingTool(Tool):
    """Сломанный Tool: нарушает контракт и бросает исключение из send()."""

    channel = "email"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    def validate(self, params: SendParams):
        return []

    def send(self, request: SendRequest) -> ToolResult:
        self.calls += 1
        raise self._exc


class BrokenReturnTool(Tool):
    """Сломанный Tool: возвращает произвольный объект вместо валидного ToolResult."""

    channel = "email"

    def __init__(self, raw_return: Any) -> None:
        self._raw_return = raw_return
        self.calls = 0

    def validate(self, params: SendParams):
        return []

    def send(self, request: SendRequest) -> Any:
        self.calls += 1
        return self._raw_return


def _make_job(job_id: str = "job-1", channel: str = "email") -> Job:
    return Job(
        job_id=job_id,
        channel=channel,
        recipient="user@example.com",
        text="Привет!",
    )


def _make_registry(tool: Tool) -> Registry:
    registry = Registry()
    registry.register(tool)
    return registry


def _zero_jitter_policy(
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    max_retry_after: float = 60.0,
) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
        jitter=0.0,
        max_retry_after=max_retry_after,
        rng=random.Random(42),
    )


# ---------------------------------------------------------------------------
# Dispatcher: позитивные сценарии и повторные попытки
# ---------------------------------------------------------------------------


def test_dispatcher_dispatch_when_tool_succeeds_first_try_marks_delivered():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("ok"))),
        repository=repo,
        retry_policy=_zero_jitter_policy(),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.DELIVERED
    assert result.attempts == 1
    assert result.provider_message_id == "stub-email-job-1"
    assert delays == []


def test_dispatcher_dispatch_when_transient_then_success_retries_and_delivers():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    adapter = SequenceAdapter(
        [
            Failure(ToolError("provider_timeout", "transient", "таймаут")),
            Success(provider_message_id="prov-ok-2"),
        ]
    )
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(adapter)),
        repository=repo,
        retry_policy=_zero_jitter_policy(base_delay=1.5),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.DELIVERED
    assert result.attempts == 2
    assert result.provider_message_id == "prov-ok-2"
    assert len(adapter.calls) == 2
    assert delays == [1.5]


def test_dispatcher_dispatch_when_transient_exhausts_attempts_marks_undelivered():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("timeout"))),
        repository=repo,
        retry_policy=_zero_jitter_policy(max_attempts=3, base_delay=1.0),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "provider_timeout"
    assert result.attempts == 3
    assert delays == [1.0, 2.0]


# ---------------------------------------------------------------------------
# Dispatcher: постоянные ошибки, rate_limited и неизвестный канал
# ---------------------------------------------------------------------------


def test_dispatcher_dispatch_when_permanent_error_stops_without_retries():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("rejected"))),
        repository=repo,
        retry_policy=_zero_jitter_policy(),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "recipient_rejected"
    assert result.attempts == 1
    assert delays == []


def test_dispatcher_dispatch_when_retry_after_exceeds_limit_marks_undelivered_without_sleep():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    delays: list[float] = []
    adapter = StubAdapter("rate_limited", retry_after_seconds=120)
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(adapter)),
        repository=repo,
        retry_policy=_zero_jitter_policy(max_retry_after=60.0),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "rate_limited"
    assert result.attempts == 1
    assert delays == []


def test_dispatcher_dispatch_when_channel_missing_in_registry_marks_internal_error():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job(channel="email")
    repo.add(job)
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=Registry(),  # пустой реестр: канал не зарегистрирован
        repository=repo,
        retry_policy=_zero_jitter_policy(),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "internal_error"
    assert result.attempts == 1
    assert delays == []


# ---------------------------------------------------------------------------
# Падение Tool: исключения и невалидные ответы send()
# ---------------------------------------------------------------------------


def test_dispatcher_dispatch_when_tool_raises_exception_retries_and_marks_internal_error():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    broken_tool = RaisingTool(RuntimeError("неожиданный сбой адаптера"))
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(broken_tool),
        repository=repo,
        retry_policy=_zero_jitter_policy(max_attempts=3, base_delay=0.5),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "internal_error"
    assert result.attempts == 3
    assert broken_tool.calls == 3
    assert delays == [0.5, 1.0]


@pytest.mark.parametrize(
    "bad_return",
    [
        None,
        "ok",
        42,
        Failure("not-a-tool-error"),  # type: ignore[arg-type]
        Failure(ToolError(code="nonexistent_code", kind="transient", message="x")),
        Failure(ToolError(code="provider_timeout", kind="unknown_kind", message="x")),
        Failure(
            ToolError(
                code="rate_limited",
                kind="transient",
                message="x",
                retry_after_seconds=-5,
            )
        ),
        Failure(
            ToolError(
                code="rate_limited",
                kind="transient",
                message="x",
                retry_after_seconds=math.nan,  # type: ignore[arg-type]
            )
        ),
    ],
)
def test_dispatcher_dispatch_when_tool_returns_malformed_result_marks_internal_error(
    bad_return: Any,
):
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    broken_tool = BrokenReturnTool(bad_return)
    dispatcher = Dispatcher(
        registry=_make_registry(broken_tool),
        repository=repo,
        retry_policy=_zero_jitter_policy(max_attempts=1),
        sleep=lambda _: None,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "internal_error"
    assert result.attempts == 1
    assert broken_tool.calls == 1

def test_dispatcher_dispatch_when_tool_returns_malformed_result_retries_before_undelivered():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    broken_tool = BrokenReturnTool(None)
    delays: list[float] = []
    dispatcher = Dispatcher(
        registry=_make_registry(broken_tool),
        repository=repo,
        retry_policy=_zero_jitter_policy(max_attempts=3, base_delay=0.5),
        sleep=delays.append,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.UNDELIVERED
    assert result.error == "internal_error"
    assert result.attempts == 3
    assert broken_tool.calls == 3
    assert delays == [0.5, 1.0]
    
# ---------------------------------------------------------------------------
# Гонки, отмена, отсутствие Job и recover_interrupted
# ---------------------------------------------------------------------------


def test_dispatcher_dispatch_when_job_already_cancelled_skips_tool_call():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    repo.cancel(job.id)
    adapter = SequenceAdapter([Success("should-not-be-used")])
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(adapter)),
        repository=repo,
        sleep=lambda _: None,
    )

    # Act
    result = dispatcher.dispatch(job.id)

    # Assert
    assert result.state is JobState.CANCELLED
    assert result.attempts == 0
    assert adapter.calls == []


def test_dispatcher_dispatch_when_job_missing_raises_job_not_found():
    # Arrange
    repo = InMemoryJobRepository()
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("ok"))),
        repository=repo,
        sleep=lambda _: None,
    )

    # Act & Assert
    with pytest.raises(JobNotFoundError):
        dispatcher.dispatch("missing-job-id")


def test_dispatcher_cancel_when_job_accepted_moves_to_cancelled():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("ok"))),
        repository=repo,
    )

    # Act
    result = dispatcher.cancel(job.id)

    # Assert
    assert result.state is JobState.CANCELLED
    assert repo.get(job.id).state is JobState.CANCELLED


def test_dispatcher_cancel_when_job_already_delivered_raises_invalid_transition():
    # Arrange
    repo = InMemoryJobRepository()
    job = _make_job()
    repo.add(job)
    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("ok"))),
        repository=repo,
        sleep=lambda _: None,
    )
    dispatcher.dispatch(job.id)

    # Act & Assert
    with pytest.raises(InvalidTransitionError):
        dispatcher.cancel(job.id)


def test_dispatcher_recover_interrupted_when_jobs_in_sending_marks_all_interrupted():
    # Arrange
    repo = InMemoryJobRepository()
    stuck_1 = _make_job("job-stuck-1")
    stuck_2 = _make_job("job-stuck-2")
    waiting = _make_job("job-accepted")
    for item in (stuck_1, stuck_2, waiting):
        repo.add(item)
    repo.start_sending(stuck_1.id)
    repo.start_sending(stuck_2.id)

    dispatcher = Dispatcher(
        registry=_make_registry(EmailTool(StubAdapter("ok"))),
        repository=repo,
    )

    # Act
    recovered_count = dispatcher.recover_interrupted()

    # Assert
    assert recovered_count == 2
    assert repo.get(stuck_1.id).state is JobState.UNDELIVERED
    assert repo.get(stuck_1.id).error == "interrupted"
    assert repo.get(stuck_2.id).state is JobState.UNDELIVERED
    assert repo.get(stuck_2.id).error == "interrupted"
    assert repo.get(waiting.id).state is JobState.ACCEPTED


# ---------------------------------------------------------------------------
# RetryPolicy: параметризованная проверка пауз и валидации конфигурации
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failed_attempt,retry_after,expected_delay",
    [
        (1, None, 1.0),
        (2, None, 2.0),
        (3, None, 4.0),
        (10, None, 10.0),  # ограничено max_delay=10.0
        (1, 7, 7.0),       # retry_after больше backoff
        (3, 2, 4.0),       # backoff больше retry_after
    ],
)
def test_retry_policy_delay_for_attempt_and_retry_after_returns_expected_seconds(
    failed_attempt: int,
    retry_after: int | None,
    expected_delay: float,
):
    # Arrange
    policy = _zero_jitter_policy(base_delay=1.0, max_delay=10.0)

    # Act
    actual = policy.delay(failed_attempt, retry_after_seconds=retry_after)

    # Assert
    assert actual == expected_delay


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": 4},
        {"base_delay": -0.1},
        {"max_delay": -1.0},
        {"jitter": -0.5},
        {"max_retry_after": -1.0},
    ],
)
def test_retry_policy_init_with_invalid_args_raises_value_error(kwargs: dict[str, Any]):
    # Arrange / Act / Assert
    with pytest.raises(ValueError):
        RetryPolicy(**kwargs)