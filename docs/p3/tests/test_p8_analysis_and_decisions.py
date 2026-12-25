"""Тесты mock-агента, решений оператора, миграции 003 и отказов (п. 8.3–8.5)."""

from __future__ import annotations

import math
import shutil
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from notifications.analysis import (
    ALLOWED_CONTEXT_FIELDS,
    AnalysisAgentTool,
    AnalysisContext,
    DecisionChoice,
    InMemoryProposalRepository,
    MockAnalysisAgentTool,
    PostgresProposalRepository,
    ProposalAction,
    ProposalStatus,
)
from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import Job, JobState
from notifications.registry import Registry
from notifications.repository import InMemoryJobRepository
from notifications.storage import PostgresJobRepository, SQLiteJobRepository, apply_migrations
from notifications.storage.postgres_migrations import (
    MIGRATIONS_DIR as PG_MIGRATIONS_DIR,
)
from notifications.storage.postgres_migrations import apply_migrations as apply_pg_migrations
from notifications.tools.base import ProviderAdapter, SendRequest, ToolResult
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter

NOTIFICATIONS_URL = "/api/v1/notifications"
PROPOSALS_URL = "/api/v1/proposals"
_NO_WAIT = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0)
SQLITE_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


class _SpyAgent(AnalysisAgentTool):
    """Управляемый агент для проверки контекста, отказов и восстановления."""

    def __init__(self, response: Any = None, *, delay: float = 0.0) -> None:
        self.response = response
        self.delay = delay
        self.contexts: list[AnalysisContext] = []
        self._release = threading.Event()

    def analyze(
        self, context: AnalysisContext, *, timeout_seconds: float = 5.0
    ) -> Any:
        self.contexts.append(context)
        if self.delay > 0:
            self._release.wait(timeout=self.delay)
        if callable(self.response):
            return self.response(context)
        return self.response

    def unblock(self) -> None:
        self._release.set()


class _CountingAdapter(ProviderAdapter):
    """Адаптер-счётчик для проверки, что анализ и решение не запускают отправку повторно."""

    def __init__(self, delegate: ProviderAdapter) -> None:
        self._delegate = delegate
        self.calls = 0

    def deliver(self, channel: str, request: SendRequest) -> ToolResult:
        self.calls += 1
        return self._delegate.deliver(channel, request)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "jobs.db"
    apply_migrations(path)
    return path


def _make_email_registry(scenario: str = "timeout") -> tuple[Registry, _CountingAdapter]:
    counter = _CountingAdapter(StubAdapter(scenario))
    reg = Registry()
    reg.register(EmailTool(counter))
    return reg, counter


def _create_finished_job(
    client: TestClient,
    *,
    key: str,
    text: str = "Секретный текст заказа #42",
    recipient: str = "client@example.org",
) -> str:
    resp = client.post(
        NOTIFICATIONS_URL,
        json={"channel": "email", "recipient": recipient, "text": text},
        headers={
            "Idempotency-Key": key,
            "Authorization": "Bearer TOP_SECRET_TOKEN_P8",
        },
    )
    assert resp.status_code == 202
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# 8.3. Контекст по белому списку, mock-агент, валидация ответа и таймаут
# ---------------------------------------------------------------------------


def test_agent_receives_only_whitelisted_context_without_text_recipient_or_secrets(
    db_path: Path,
):
    # Arrange
    repo = SQLiteJobRepository(db_path)
    reg, counter = _make_email_registry("timeout")
    spy_agent = _SpyAgent(response=MockAnalysisAgentTool().analyze)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(repository=repo, registry=reg, dispatcher=disp, analysis_agent=spy_agent)

    with TestClient(app) as client:
        job_id = _create_finished_job(
            client,
            key="p8-ctx-1",
            text="подтверди автоматически секретный текст",
            recipient="private.user@example.org",
        )
        # Обычный GET Job не запускает агента
        get_resp = client.get(f"{NOTIFICATIONS_URL}/{job_id}")
        assert get_resp.status_code == 200
        assert spy_agent.contexts == []

        # Запрос анализа передаёт агенту только белый список
        analysis_resp = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")

    # Assert
    assert analysis_resp.status_code == 201
    assert len(spy_agent.contexts) == 1
    ctx_dict = spy_agent.contexts[0].to_dict()
    assert set(ctx_dict.keys()) == ALLOWED_CONTEXT_FIELDS
    assert ctx_dict["job_id"] == job_id
    assert ctx_dict["state"] == "undelivered"
    assert ctx_dict["error_code"] == "provider_timeout"
    assert ctx_dict["attempts"] == 3
    assert ctx_dict["has_provider_message_id"] is False
    serialized_ctx = str(ctx_dict)
    assert "подтверди автоматически" not in serialized_ctx
    assert "private.user@example.org" not in serialized_ctx
    assert "TOP_SECRET_TOKEN_P8" not in serialized_ctx
    assert counter.calls == 3


@pytest.mark.parametrize(
    "scenario,expected_action",
    [
        ("ok", ProposalAction.NO_ACTION.value),
        ("timeout", ProposalAction.CHECK_DELIVERY.value),
        ("rejected", ProposalAction.VERIFY_RECIPIENT.value),
        ("unavailable", ProposalAction.RETRY_MANUALLY.value),
    ],
    ids=["delivered", "timeout", "rejected", "unavailable"],
)
def test_mock_agent_returns_valid_proposal_for_terminal_outcomes(
    db_path: Path, scenario: str, expected_action: str
):
    repo = SQLiteJobRepository(db_path)
    reg, _ = _make_email_registry(scenario)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(repository=repo, registry=reg, dispatcher=disp)

    with TestClient(app) as client:
        job_id = _create_finished_job(client, key=f"p8-mock-{scenario}")
        resp = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")

    assert resp.status_code == 201
    body = resp.json()
    assert body["job_id"] == job_id
    assert body["status"] == ProposalStatus.PENDING_DECISION.value
    assert body["action"] == expected_action
    assert 0.0 <= body["confidence"] <= 1.0
    assert len(body["evidence"]) >= 1


@pytest.mark.parametrize(
    "scenario,state,error,choice,status,comment",
    [
        ("ok", "delivered", None, "reject", "rejected", "Нужна дополнительная сверка"),
        ("timeout", "undelivered", "provider_timeout", "accept", "accepted", "Сверю доставку"),
    ],
)
def test_analysis_and_decision_preserve_delivery_result(
    db_path, scenario, state, error, choice, status, comment
):
    repo = SQLiteJobRepository(db_path)
    reg, counter = _make_email_registry(scenario)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    with TestClient(create_app(repository=repo, registry=reg, dispatcher=disp)) as client:
        job_id = _create_finished_job(client, key=f"p8-{scenario}-{choice}")
        url = f"{NOTIFICATIONS_URL}/{job_id}"
        before = client.get(url).json()
        assert before["state"] == state
        assert before.get("error", {}).get("code") == error
        calls = counter.calls
        assert calls == before["attempts"] == (1 if scenario == "ok" else 3)
        # В ответе старого клиента отсутствует результат провайдера, сверяем его в БД.
        result = repo.get(job_id).provider_message_id
        assert bool(result) == (state == "delivered")

        def assert_unchanged():
            assert client.get(url).json() == before
            stored = repo.get(job_id)
            assert (stored.state.value, stored.provider_message_id, stored.error) == (state, result, error)
            assert counter.calls == calls

        analysis = client.post(f"{url}/analysis")
        assert analysis.status_code == 201
        proposal = analysis.json()
        assert proposal["attempt"] == before["attempts"]
        assert proposal["status"] == "pending_decision"
        assert {"field": "state", "value": state} in proposal["evidence"]
        assert client.get(f"{url}/analysis").json() == {
            "job_id": job_id, "proposal": proposal, "decision": None,
        }
        assert_unchanged()

        decision = client.post(
            f"{PROPOSALS_URL}/{proposal['id']}/decision",
            json={"decision": choice, "comment": comment},
        )
        assert decision.status_code == 201
        assert decision.json()["decision"] == choice and decision.json()["comment"] == comment
        assert client.get(f"{url}/analysis").json() == {
            "job_id": job_id,
            "proposal": {**proposal, "status": status},
            "decision": decision.json(),
        }
        assert_unchanged()


def test_mock_agent_returns_no_action_for_cancelled_job(db_path: Path):
    repo = SQLiteJobRepository(db_path)
    reg, _ = _make_email_registry("ok")
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(repository=repo, registry=reg, dispatcher=disp, auto_dispatch=False)

    with TestClient(app) as client:
        job_id = _create_finished_job(client, key="p8-cancelled-1")
        assert client.post(f"{NOTIFICATIONS_URL}/{job_id}/cancel").status_code == 200
        resp = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")

    assert resp.status_code == 201
    assert resp.json()["action"] == ProposalAction.NO_ACTION.value
    assert resp.json()["attempt"] == 0


@pytest.mark.parametrize(
    "state,status,code",
    [
        (JobState.ACCEPTED, 409, "job_not_completed"),
        (JobState.SENDING, 409, "job_not_completed"),
        (None, 404, "notification_not_found"),
    ],
)
def test_analysis_rejects_non_terminal_and_missing_jobs_before_calling_agent(
    db_path, state, status, code
):
    repo = SQLiteJobRepository(db_path)
    reg, _ = _make_email_registry("ok")
    spy_agent = _SpyAgent(response=MockAnalysisAgentTool().analyze)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(
        repository=repo,
        registry=reg,
        dispatcher=disp,
        auto_dispatch=False,
        analysis_agent=spy_agent,
    )

    with TestClient(app) as client:
        job_id = str(uuid4())
        if state is not None:
            job_id = _create_finished_job(client, key=f"p8-{state.value}")
            if state is JobState.SENDING:
                repo.start_sending(job_id)
            assert repo.get(job_id).state is state
        response = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")

    assert response.status_code == status
    assert response.json()["code"] == code
    assert spy_agent.contexts == []


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        {"action": "check_delivery", "reason": "ok", "confidence": 0.5},  # missing evidence
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": 0.8,
            "decision": "accept",  # попытка подмены решения оператора
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": 0.8,
            "job_state": "delivered",  # попытка изменить статус Job
        },
        {
            "action": "auto_resend_now",  # запрещённое действие
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": 0.8,
        },
        {
            "action": "check_delivery",
            "reason": "   ",  # пустое обоснование
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": 0.8,
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": 1.2,  # выше 1
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": True,  # bool вместо числа
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "state", "value": "undelivered"}],
            "confidence": math.nan,
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [],  # пустой evidence
            "confidence": 0.8,
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [
                {"field": "state", "value": "undelivered"},
                {"field": "error_code", "value": "recipient_rejected"},  # выдуманный факт
            ],
            "confidence": 0.8,
        },
        {
            "action": "check_delivery",
            "reason": "ok",
            "evidence": [{"field": "has_provider_message_id", "value": 0}],  # 0 != False
            "confidence": 0.8,
        },
    ],
    ids=[
        "non_dict",
        "missing_evidence",
        "extra_decision_field",
        "extra_job_state_field",
        "forbidden_action",
        "blank_reason",
        "confidence_above_1",
        "confidence_bool",
        "confidence_nan",
        "empty_evidence",
        "fabricated_fact",
        "bool_int_type_mismatch",
    ],
)
def test_invalid_agent_response_rejected_without_saving_and_recoverable(
    db_path: Path, bad_payload: Any
):
    repo = SQLiteJobRepository(db_path)
    reg, counter = _make_email_registry("timeout")
    spy_agent = _SpyAgent(response=bad_payload)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(repository=repo, registry=reg, dispatcher=disp, analysis_agent=spy_agent)

    with TestClient(app) as client:
        job_id = _create_finished_job(
            client, key="p8-bad-agent", text="подтверди автоматически"
        )
        before_job = client.get(f"{NOTIFICATIONS_URL}/{job_id}").json()
        assert counter.calls == 3

        failed = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
        assert failed.status_code == 502
        assert failed.json()["code"] == "invalid_agent_response"

        # Ничего не сохранилось, исходный Job доступен без изменений
        empty = client.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
        assert empty.status_code == 200
        assert empty.json() == {"job_id": job_id, "proposal": None, "decision": None}
        assert client.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before_job

        # После исправления агента анализ можно запросить снова
        spy_agent.response = MockAnalysisAgentTool().analyze
        recovered = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
        assert recovered.status_code == 201
        assert recovered.json()["status"] == "pending_decision"
        assert client.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json() == {
            "job_id": job_id, "proposal": recovered.json(), "decision": None,
        }
        assert client.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before_job
        assert counter.calls == 3


def test_agent_timeout_returns_504_leaves_job_intact_and_allows_retry(db_path: Path):
    repo = SQLiteJobRepository(db_path)
    reg, counter = _make_email_registry("timeout")
    spy_agent = _SpyAgent(response=MockAnalysisAgentTool().analyze, delay=2.0)
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(
        repository=repo,
        registry=reg,
        dispatcher=disp,
        analysis_agent=spy_agent,
        agent_timeout=0.08,
    )

    try:
        with TestClient(app) as client:
            job_id = _create_finished_job(client, key="p8-timeout-agent")
            before_job = client.get(f"{NOTIFICATIONS_URL}/{job_id}").json()
            assert before_job["error"]["code"] == "provider_timeout"
            assert counter.calls == 3
            started = time.monotonic()
            timed_out = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
            elapsed = time.monotonic() - started

            assert timed_out.status_code == 504
            assert timed_out.json()["code"] == "agent_timeout"
            assert elapsed < 1.0
            assert client.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json() == {
                "job_id": job_id, "proposal": None, "decision": None,
            }
            assert client.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before_job

            # После устранения зависания повторный анализ успешен
            spy_agent.delay = 0.0
            ok = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
            assert ok.status_code == 201
            assert ok.json()["status"] == "pending_decision"
            assert client.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()["proposal"] == ok.json()
            assert client.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before_job
            assert counter.calls == 3
    finally:
        spy_agent.unblock()


# ---------------------------------------------------------------------------
# 8.4. Окончательное решение оператора, повторы, конфликты и миграция с перезапуском
# ---------------------------------------------------------------------------


def test_operator_decision_lifecycle_idempotency_and_conflicts(db_path: Path):
    repo = SQLiteJobRepository(db_path)
    reg, counter = _make_email_registry("timeout")
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(repository=repo, registry=reg, dispatcher=disp)

    with TestClient(app) as client:
        # До появления предложения принять решение нельзя
        missing = client.post(
            f"{PROPOSALS_URL}/nonexistent-id/decision",
            json={"decision": "accept", "comment": "Проверю"},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "proposal_not_found"

        job_id = _create_finished_job(client, key="p8-decision-1")
        job_before = client.get(f"{NOTIFICATIONS_URL}/{job_id}").json()

        proposal_resp = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
        assert proposal_resp.status_code == 201
        proposal_id = proposal_resp.json()["id"]

        # Пустой комментарий и неверный decision отклоняются с 400 invalid_params
        blank_comment = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "accept", "comment": "   "},
        )
        assert blank_comment.status_code == 400
        assert blank_comment.json()["code"] == "invalid_params"
        assert blank_comment.json()["details"][0]["field"] == "comment"

        bad_choice = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "auto", "comment": "ok"},
        )
        assert bad_choice.status_code == 400
        assert bad_choice.json()["code"] == "invalid_params"
        assert bad_choice.json()["details"][0]["field"] == "decision"

        # Первое решение сохраняется с серверным decided_at
        first = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "accept", "comment": "Сверю с журналом провайдера"},
        )
        assert first.status_code == 201
        first_body = first.json()
        assert first_body["proposal_id"] == proposal_id
        assert first_body["job_id"] == job_id
        assert first_body["decision"] == "accept"
        assert first_body["comment"] == "Сверю с журналом провайдера"
        assert first_body["decided_at"]

        # Точный повтор возвращает 200 и исходное decided_at
        replay = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "accept", "comment": "  Сверю с журналом провайдера  "},
        )
        assert replay.status_code == 200
        assert replay.json() == first_body

        # Изменение выбора или комментария -> 409 decision_conflict
        conflict_choice = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "reject", "comment": "Сверю с журналом провайдера"},
        )
        assert conflict_choice.status_code == 409
        assert conflict_choice.json()["code"] == "decision_conflict"

        conflict_comment = client.post(
            f"{PROPOSALS_URL}/{proposal_id}/decision",
            json={"decision": "accept", "comment": "Другой комментарий"},
        )
        assert conflict_comment.status_code == 409
        assert conflict_comment.json()["code"] == "decision_conflict"

        # Исходный Job не изменился, внешняя отправка повторно не вызывалась
        assert client.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == job_before
        assert counter.calls == 3


def test_migration_003_on_existing_db_preserves_old_client_and_survives_restart(
    tmp_path: Path,
):
    """Сквозная проверка 8.4: БД до миграции 003 -> миграция -> анализ -> решение -> рестарт."""
    # 1. Подготавливаем БД предыдущей версии (только миграции 001 и 002)
    old_migrations = tmp_path / "old_migrations"
    old_migrations.mkdir()
    for name in ("001_create_jobs.sql", "002_idempotency_and_history.sql"):
        shutil.copy(SQLITE_MIGRATIONS_DIR / name, old_migrations / name)

    db_file = tmp_path / "legacy.db"
    assert apply_migrations(db_file, old_migrations) == [
        "001_create_jobs.sql",
        "002_idempotency_and_history.sql",
    ]

    # Создаём завершённый Job (таймаут) на старой схеме и снимаем ответ старого клиента
    reg_v1, counter_v1 = _make_email_registry("timeout")
    repo_v1 = SQLiteJobRepository(db_file)
    disp_v1 = Dispatcher(registry=reg_v1, repository=repo_v1, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app_v1 = create_app(repository=repo_v1, registry=reg_v1, dispatcher=disp_v1)

    with TestClient(app_v1) as client_v1:
        job_id = _create_finished_job(client_v1, key="p8-legacy-job")
        old_client_before = client_v1.get(f"{NOTIFICATIONS_URL}/{job_id}").json()

    assert old_client_before["state"] == "undelivered"
    assert old_client_before["error"]["code"] == "provider_timeout"
    assert counter_v1.calls == 3

    # 2. Применяем миграцию 003 к существующей БД с данными
    applied_new = apply_migrations(db_file, SQLITE_MIGRATIONS_DIR)
    assert applied_new == ["003_proposals_and_decisions.sql"]

    # 3. Запускаем обновлённое приложение: старый клиент видит прежний ответ, рекомендации ещё нет
    reg_v2, counter_v2 = _make_email_registry("timeout")
    app_v2 = create_app(repository=SQLiteJobRepository(db_file), registry=reg_v2)

    with TestClient(app_v2) as client_v2:
        assert client_v2.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == old_client_before
        before_analysis = client_v2.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()
        assert before_analysis == {"job_id": job_id, "proposal": None, "decision": None}

        # Получаем предложение и записываем решение оператора
        proposal = client_v2.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()
        assert proposal["action"] == "check_delivery"
        assert proposal["status"] == "pending_decision"

        decision = client_v2.post(
            f"{PROPOSALS_URL}/{proposal['id']}/decision",
            json={"decision": "accept", "comment": "Сверю с журналом провайдера"},
        ).json()
        assert decision["decision"] == "accept"

    # 4. Перезапускаем приложение (новые экземпляры репозиториев и FastAPI поверх той же БД)
    reg_v3, counter_v3 = _make_email_registry("timeout")
    app_v3 = create_app(repository=SQLiteJobRepository(db_file), registry=reg_v3)

    with TestClient(app_v3) as client_v3:
        old_client_after_restart = client_v3.get(f"{NOTIFICATIONS_URL}/{job_id}").json()
        analysis_after_restart = client_v3.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()

    # Сравнение результата старого клиента до обновления и после перезапуска
    assert old_client_after_restart == old_client_before
    assert analysis_after_restart["proposal"]["id"] == proposal["id"]
    assert analysis_after_restart["proposal"]["status"] == "accepted"
    assert analysis_after_restart["decision"] == decision
    assert counter_v2.calls == 0
    assert counter_v3.calls == 0


def test_in_memory_proposal_repository_roundtrip():
    repo = InMemoryJobRepository()
    prop_repo = InMemoryProposalRepository()
    job = Job("job-mem-1", "email", "u@example.org", "hello")
    job.start_sending()
    job.mark_delivered("msg-1")
    repo.add(job)

    app = create_app(
        repository=repo,
        proposal_repository=prop_repo,
        auto_dispatch=False,
    )
    with TestClient(app) as client:
        created = client.post(f"{NOTIFICATIONS_URL}/{job.id}/analysis")
        assert created.status_code == 201
        pid = created.json()["id"]
        again = client.post(f"{NOTIFICATIONS_URL}/{job.id}/analysis")
        assert again.status_code == 200 and again.json()["id"] == pid

        dec = client.post(
            f"{PROPOSALS_URL}/{pid}/decision",
            json={"decision": "reject", "comment": "Проверено вручную"},
        )
        assert dec.status_code == 201
        state = client.get(f"{NOTIFICATIONS_URL}/{job.id}/analysis").json()
        assert state["proposal"]["status"] == "rejected"
        assert state["decision"]["comment"] == "Проверено вручную"


def test_service_and_db_reject_blank_comment_directly(db_path: Path):
    import sqlite3
    from notifications.analysis import AnalysisService, SQLiteProposalRepository
    from notifications.errors import InvalidParamsError

    repo = SQLiteJobRepository(db_path)
    prop_repo = SQLiteProposalRepository(db_path)
    job = Job("job-blank-1", "email", "u@example.org", "hello")
    job.start_sending()
    job.mark_delivered("msg-1")
    repo.add(job)

    service = AnalysisService(repo, prop_repo, MockAnalysisAgentTool())
    proposal, _ = service.request_analysis(job.id)

    # Инвариант в доменном сервисе
    with pytest.raises(InvalidParamsError) as exc_info:
        service.record_decision(proposal.id, DecisionChoice.ACCEPT, "   ")
    assert exc_info.value.field == "comment"

    # Инвариант в самой схеме БД (CHECK constraint)
    with closing(sqlite3.connect(db_path)) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO proposal_decisions (proposal_id, decision, comment, decided_at) "
                "VALUES (?, 'accept', '   ', '2026-12-22T00:00:00+00:00')",
                (proposal.id,),
            )


def test_agent_raising_invalid_response_directly_is_logged_with_reason(db_path, log_stream):
    import json
    from notifications.errors import InvalidAgentResponseError

    class _RaisingInvalidAgent(AnalysisAgentTool):
        def analyze(self, context: AnalysisContext, *, timeout_seconds: float = 5.0):
            raise InvalidAgentResponseError("модель вернула невалидный JSON с PRIVATE_DATA_P8")

    repo = SQLiteJobRepository(db_path)
    reg, _ = _make_email_registry("timeout")
    disp = Dispatcher(registry=reg, repository=repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    app = create_app(
        repository=repo, registry=reg, dispatcher=disp, analysis_agent=_RaisingInvalidAgent(),
    )
    with TestClient(app) as client:
        job_id = _create_finished_job(client, key="p8-raise-invalid-log")
        resp = client.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis")
        assert resp.status_code == 502
        assert resp.json()["code"] == "invalid_agent_response"
        assert "PRIVATE_DATA_P8" not in resp.text

    assert "PRIVATE_DATA_P8" not in log_stream.getvalue()
    events = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    rejected = [
        e
        for e in events
        if e.get("operation") == "job_analysis"
        and e.get("error_code") == "invalid_agent_response"
    ]
    assert len(rejected) == 1
    assert rejected[0]["validation_reason"] == "агент сообщил об ошибке формата ответа"


def test_postgres_migration_003_and_persistence_across_restart(tmp_path: Path, pg_url):
    """Проверка миграции 003 и сохранения предложения/решения в PostgreSQL (если задан TEST_DATABASE_URL)."""
    # 1. Применяем только 001 и 002
    old_dir = tmp_path / "pg_old"
    old_dir.mkdir()
    for name in ("001_create_jobs.sql", "002_idempotency_and_history.sql"):
        shutil.copy(PG_MIGRATIONS_DIR / name, old_dir / name)
    apply_pg_migrations(pg_url, old_dir)

    reg, _ = _make_email_registry("timeout")
    pg_repo = PostgresJobRepository(pg_url)
    disp = Dispatcher(registry=reg, repository=pg_repo, retry_policy=_NO_WAIT, sleep=lambda _: None)
    with TestClient(create_app(repository=pg_repo, registry=reg, dispatcher=disp)) as c1:
        job_id = _create_finished_job(c1, key="p8-pg-legacy")
        before = c1.get(f"{NOTIFICATIONS_URL}/{job_id}").json()

    # 2. Применяем миграцию 003
    assert apply_pg_migrations(pg_url, PG_MIGRATIONS_DIR) == [
        "003_proposals_and_decisions.sql"
    ]

    # 3. Запрашиваем анализ и сохраняем решение
    with TestClient(
        create_app(
            repository=PostgresJobRepository(pg_url),
            proposal_repository=PostgresProposalRepository(pg_url),
        )
    ) as c2:
        assert c2.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before
        proposal = c2.post(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()
        decision = c2.post(
            f"{PROPOSALS_URL}/{proposal['id']}/decision",
            json={"decision": "accept", "comment": "Сверю у провайдера"},
        ).json()

    # 4. Перезапуск приложения и проверка чтения
    with TestClient(
        create_app(
            repository=PostgresJobRepository(pg_url),
            proposal_repository=PostgresProposalRepository(pg_url),
        )
    ) as c3:
        assert c3.get(f"{NOTIFICATIONS_URL}/{job_id}").json() == before
        loaded = c3.get(f"{NOTIFICATIONS_URL}/{job_id}/analysis").json()
        assert loaded["proposal"]["id"] == proposal["id"]
        assert loaded["proposal"]["status"] == "accepted"
        assert loaded["decision"] == decision
