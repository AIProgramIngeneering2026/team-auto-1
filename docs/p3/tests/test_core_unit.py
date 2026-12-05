"""Параметризованные модульные тесты ядра: Job, Registry, Tool, Repository.

Все тесты изолированы, детерминированы, не зависят от порядка запуска,
следуют структуре AAA и схеме test_<что>_<при_каких_условиях>_<ожидаемый_результат>.
"""

from __future__ import annotations

import pytest

from notifications.errors import (
    IdempotencyConflictError,
    InvalidParamsError,
    InvalidTransitionError,
    UnknownOperationError,
)
from notifications.idempotency import canonical_request_hash
from notifications.job import Job, JobState
from notifications.registry import Registry, default_registry
from notifications.repository import InMemoryJobRepository
from notifications.tools.base import Failure, ProviderAdapter, SendParams, SendRequest, Success
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter
from notifications.tools.telegram import TelegramTool
from notifications.tools.webhook import WebhookTool


def _job_in_state(state: JobState, retries: int = 0) -> Job:
    job = Job("job-1", "email", "user@example.com", "Привет!")
    if state in (JobState.SENDING, JobState.DELIVERED, JobState.UNDELIVERED):
        job.start_sending()
        for _ in range(retries):
            job.record_retry()
    if state is JobState.DELIVERED:
        job.mark_delivered("msg-1")
    elif state is JobState.UNDELIVERED:
        job.mark_undelivered("provider_timeout")
    elif state is JobState.CANCELLED:
        job.cancel()
    return job


# ---------------------------------------------------------------------------
# Job: параметризованная таблица разрешённых и запрещённых переходов
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "start_state,method,args,expected_state,expected_attempts",
    [
        (JobState.ACCEPTED, "start_sending", (), JobState.SENDING, 1),
        (JobState.ACCEPTED, "cancel", (), JobState.CANCELLED, 0),
        (JobState.SENDING, "record_retry", (), JobState.SENDING, 2),
        (JobState.SENDING, "mark_delivered", ("msg-1",), JobState.DELIVERED, 1),
        (JobState.SENDING, "mark_undelivered", ("provider_timeout",), JobState.UNDELIVERED, 1),
        (JobState.SENDING, "interrupt", (), JobState.UNDELIVERED, 1),
    ],
)
def test_job_transition_when_allowed_updates_state_and_attempts(
    start_state: JobState,
    method: str,
    args: tuple,
    expected_state: JobState,
    expected_attempts: int,
):
    # Arrange
    job = _job_in_state(start_state)

    # Act
    getattr(job, method)(*args)

    # Assert
    assert job.state is expected_state
    assert job.attempts == expected_attempts


@pytest.mark.parametrize(
    "start_state,method,args",
    [
        (JobState.ACCEPTED, "record_retry", ()),
        (JobState.ACCEPTED, "mark_delivered", ("msg-1",)),
        (JobState.ACCEPTED, "mark_undelivered", ("provider_timeout",)),
        (JobState.ACCEPTED, "interrupt", ()),
        (JobState.SENDING, "start_sending", ()),
        (JobState.SENDING, "cancel", ()),
        (JobState.DELIVERED, "start_sending", ()),
        (JobState.DELIVERED, "cancel", ()),
        (JobState.UNDELIVERED, "start_sending", ()),
        (JobState.UNDELIVERED, "mark_delivered", ("msg-1",)),
        (JobState.CANCELLED, "start_sending", ()),
        (JobState.CANCELLED, "mark_delivered", ("msg-1",)),
    ],
)
def test_job_transition_when_forbidden_raises_invalid_transition_and_keeps_state(
    start_state: JobState,
    method: str,
    args: tuple,
):
    # Arrange
    job = _job_in_state(start_state)
    attempts_before = job.attempts

    # Act & Assert
    with pytest.raises(InvalidTransitionError) as exc_info:
        getattr(job, method)(*args)

    assert exc_info.value.code == "invalid_transition"
    assert job.state is start_state
    assert job.attempts == attempts_before


def test_job_mark_undelivered_with_unknown_error_code_raises_value_error():
    # Arrange
    job = _job_in_state(JobState.SENDING)

    # Act & Assert
    with pytest.raises(ValueError):
        job.mark_undelivered("custom_unknown_error")
    assert job.state is JobState.SENDING


# ---------------------------------------------------------------------------
# Registry: известные и неизвестные операции
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_channel", ["sms", "push", "EMAIL", "", " "])
def test_registry_get_when_operation_unknown_raises_unknown_operation_error(
    bad_channel: str,
):
    # Arrange
    registry = default_registry()

    # Act & Assert
    with pytest.raises(UnknownOperationError) as exc_info:
        registry.get(bad_channel)

    assert exc_info.value.code == "unknown_operation"
    assert exc_info.value.operation == bad_channel


# ---------------------------------------------------------------------------
# Tool: параметризованная валидация и защитная проверка в send()
# ---------------------------------------------------------------------------


class _SpyAdapter(ProviderAdapter):
    def __init__(self) -> None:
        self.calls = 0

    def deliver(self, channel: str, request: SendRequest):
        self.calls += 1
        return Success(f"spy-{channel}")


@pytest.mark.parametrize(
    "tool_cls,recipient,text,expected_field,expected_code",
    [
        (EmailTool, "", "Привет", "recipient", "required"),
        (EmailTool, "not-an-email", "Привет", "recipient", "invalid_format"),
        (EmailTool, "user@example.com", "   ", "text", "required"),
        (TelegramTool, "abc", "Привет", "recipient", "invalid_format"),
        (TelegramTool, "12345", "x" * 4097, "text", "too_long"),
        (WebhookTool, "http://insecure.example/hook", "{}", "recipient", "invalid_format"),
        (WebhookTool, "https://example.com/hook", "", "text", "required"),
    ],
)
def test_tool_ensure_valid_when_params_invalid_raises_invalid_params_with_field(
    tool_cls,
    recipient: str,
    text: str,
    expected_field: str,
    expected_code: str,
):
    # Arrange
    tool = tool_cls(StubAdapter("ok"))
    params = SendParams(recipient=recipient, text=text)

    # Act & Assert
    with pytest.raises(InvalidParamsError) as exc_info:
        tool.ensure_valid(params)

    assert exc_info.value.field_errors[0].field == expected_field
    assert exc_info.value.field_errors[0].code == expected_code


@pytest.mark.parametrize(
    "tool_cls,bad_recipient",
    [
        (EmailTool, "bad-email"),
        (TelegramTool, "not-digits"),
        (WebhookTool, "http://plain.example/hook"),
    ],
)
def test_tool_send_when_params_invalid_returns_permanent_failure_without_calling_adapter(
    tool_cls,
    bad_recipient: str,
):
    # Arrange
    adapter = _SpyAdapter()
    tool = tool_cls(adapter)
    request = SendRequest(
        notification_id="job-1",
        attempt=1,
        params=SendParams(recipient=bad_recipient, text="Текст"),
    )

    # Act
    result = tool.send(request)

    # Assert
    assert isinstance(result, Failure)
    assert result.error.code == "invalid_params"
    assert result.error.kind == "permanent"
    assert adapter.calls == 0


# ---------------------------------------------------------------------------
# InMemoryJobRepository и canonical_request_hash
# ---------------------------------------------------------------------------


def test_in_memory_repository_add_idempotent_when_same_key_and_body_returns_existing():
    # Arrange
    repo = InMemoryJobRepository()
    first = Job("job-1", "email", "user@example.com", "Привет")
    duplicate = Job("job-2", "email", "user@example.com", "Привет")
    req_hash = canonical_request_hash(
        {"channel": "email", "recipient": "user@example.com", "text": "Привет"}
    )
    repo.add_idempotent(first, "key-1", req_hash)

    # Act
    stored, created = repo.add_idempotent(duplicate, "key-1", req_hash)

    # Assert
    assert created is False
    assert stored is first


def test_in_memory_repository_add_idempotent_when_same_key_different_body_raises_conflict():
    # Arrange
    repo = InMemoryJobRepository()
    first = Job("job-1", "email", "user@example.com", "Привет")
    other = Job("job-2", "email", "user@example.com", "Другой текст")
    hash_1 = canonical_request_hash({"text": "Привет"})
    hash_2 = canonical_request_hash({"text": "Другой текст"})
    repo.add_idempotent(first, "key-1", hash_1)

    # Act & Assert
    with pytest.raises(IdempotencyConflictError):
        repo.add_idempotent(other, "key-1", hash_2)