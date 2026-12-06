"""Интеграционные тесты HTTP API (docs/api/openapi.yaml) на реальном SQLite.

БД не мокается: для каждого теста создаётся чистый файл в ``tmp_path`` с
применёнными миграциями. Изолированы только внешние провайдеры доставки
(``StubAdapter``) и ожидание между повторами (``sleep`` не ждёт).

Тесты слоя хранения (миграции, репозиторий) — в ``test_storage_integration.py``.
Схема: Arrange / Act / Assert; имена: test_<что>_<условия>_<результат>.
"""

from __future__ import annotations

import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher, RetryPolicy
from notifications.job import Job, JobState
from notifications.registry import Registry, default_registry
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter

URL = "/api/v1/notifications"
BODY = {"channel": "email", "recipient": "test@example.com", "text": "Hello"}
KEY = "test-key"
NOTIFICATION_FIELDS = {"id", "state", "channel", "recipient", "attempts", "created_at", "updated_at"}

# Повторы без пауз: тесты не ждут и не зависят от времени
_NO_WAIT = RetryPolicy(base_delay=0.0, max_delay=0.0, jitter=0.0)


# ---------------------------------------------------------------------------
# Вспомогательные функции и фикстуры
# ---------------------------------------------------------------------------


def assert_error(response, status, code, field=None):
    """Единый формат Error: нужный статус, code, непустой message, details."""
    assert response.status_code == status
    body = response.json()
    assert set(body) <= {"code", "message", "details"}
    assert body["code"] == code
    assert isinstance(body["message"], str) and body["message"].strip()
    for detail in body.get("details", []):
        assert set(detail) == {"field", "issue"}
        assert all(isinstance(value, str) and value.strip() for value in detail.values())
    if field is not None:
        assert field in {detail["field"] for detail in body["details"]}


def post(client, body=BODY, key=KEY):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return client.post(URL, json=body, headers=headers)


def count_rows(db_path: Path, table: str, where: str = "1=1", args: tuple = ()) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]


class _ExplodingRepository(SQLiteJobRepository):
    """Репозиторий с неожиданным сбоем; текст ошибки содержит «секреты»."""

    def get(self, job_id):
        raise RuntimeError("boom: /srv/secret/path SELECT * FROM jobs")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "jobs.db"
    apply_migrations(path)
    return path


@pytest.fixture
def repo(db_path: Path) -> SQLiteJobRepository:
    return SQLiteJobRepository(db_path)


@pytest.fixture
def make_client(repo):
    """Фабрика приложений поверх реального SQLite; клиенты закрываются сами."""
    with ExitStack() as stack:

        def factory(
            *,
            registry: Registry | None = None,
            auto_dispatch: bool = True,
            repository: SQLiteJobRepository | None = None,
            raise_server_exceptions: bool = True,
        ):
            used_repo = repository or repo
            used_registry = registry or default_registry()
            dispatcher = Dispatcher(
                registry=used_registry,
                repository=used_repo,
                retry_policy=_NO_WAIT,
                sleep=lambda _: None,
            )
            app = create_app(used_repo, used_registry, dispatcher, auto_dispatch=auto_dispatch)
            client = stack.enter_context(
                TestClient(app, raise_server_exceptions=raise_server_exceptions)
            )
            return client, dispatcher

        yield factory


def _email_registry(scenario: str) -> Registry:
    registry = Registry()
    registry.register(EmailTool(StubAdapter(scenario)))
    return registry


# ---------------------------------------------------------------------------
# Обычный путь: создать Job -> состояние -> результат
# ---------------------------------------------------------------------------


def test_create_notification_when_valid_request_runs_full_path_to_delivered(
    make_client, repo, db_path
):
    # Arrange
    client, _ = make_client()

    # Act
    created = post(client)
    job_id = created.json()["id"]
    fetched = client.get(f"{URL}/{job_id}")

    # Assert: ответ на создание — accepted, итог доставки виден по GET
    assert created.status_code == 202
    assert created.json()["state"] == "accepted"
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["state"] == "delivered"
    assert body["attempts"] == 1
    assert "error" not in body
    # история переходов записана вместе с состоянием
    assert [(row["to_state"], row["event"]) for row in repo.history(job_id)] == [
        ("accepted", "created"),
        ("sending", "start_sending"),
        ("delivered", "delivered"),
    ]


@pytest.mark.parametrize(
    "request_body",
    [
        {"channel": "email", "recipient": "user@example.com", "text": "Привет"},
        {"channel": "telegram", "recipient": "12345", "text": "Привет"},
        {"channel": "webhook", "recipient": "https://example.com/hook", "text": "{}"},
    ],
    ids=["email", "telegram", "webhook"],
)
def test_create_notification_when_channel_supported_delivers_via_that_channel(
    make_client, request_body
):
    # Arrange
    client, _ = make_client()

    # Act
    created = post(client, request_body)
    fetched = client.get(f"{URL}/{created.json()['id']}")

    # Assert
    assert created.status_code == 202
    assert fetched.json()["state"] == "delivered"
    assert fetched.json()["channel"] == request_body["channel"]


def test_get_notification_when_job_exists_returns_only_documented_fields(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)
    job_id = post(client).json()["id"]

    # Act
    body = client.get(f"{URL}/{job_id}").json()

    # Assert: контракт Notification: служебные поля и текст наружу не уходят
    assert set(body) == NOTIFICATION_FIELDS
    assert body["state"] == "accepted"
    assert body["attempts"] == 0


def test_create_notification_when_auto_dispatch_off_stays_accepted_until_dispatched(
    make_client,
):
    # Arrange
    client, dispatcher = make_client(auto_dispatch=False)
    job_id = post(client).json()["id"]
    assert client.get(f"{URL}/{job_id}").json()["state"] == "accepted"

    # Act
    dispatcher.dispatch(job_id)

    # Assert
    result = client.get(f"{URL}/{job_id}").json()
    assert result["state"] == "delivered"
    assert result["attempts"] == 1


def test_create_notification_when_body_has_extra_state_field_ignores_it(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    created = post(client, {**BODY, "state": "delivered", "attempts": 3})

    # Assert: клиент не может задать состояние сам
    assert created.status_code == 202
    assert created.json()["state"] == "accepted"
    assert created.json()["attempts"] == 0


@pytest.mark.parametrize(
    "scenario,expected_code,expected_attempts",
    [
        ("rejected", "recipient_rejected", 1),
        ("timeout", "provider_timeout", 3),
        ("unavailable", "provider_unavailable", 3),
    ],
)
def test_get_notification_when_provider_fails_returns_undelivered_with_error(
    make_client, scenario, expected_code, expected_attempts
):
    # Arrange
    client, _ = make_client(registry=_email_registry(scenario))

    # Act
    job_id = post(client).json()["id"]
    body = client.get(f"{URL}/{job_id}").json()

    # Assert
    assert body["state"] == "undelivered"
    assert body["attempts"] == expected_attempts
    assert body["error"]["code"] == expected_code
    assert body["error"]["message"].strip()


# ---------------------------------------------------------------------------
# Идемпотентное создание
# ---------------------------------------------------------------------------


def test_create_notification_when_same_key_and_body_returns_previous_job(
    make_client, db_path
):
    # Arrange
    client, _ = make_client()
    first = post(client)

    # Act
    replay = post(client)

    # Assert: 200 вместо 202, тот же id, отправки заново не было
    assert first.status_code == 202
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["state"] == "delivered"
    assert count_rows(db_path, "jobs") == 1
    assert count_rows(db_path, "job_events", "to_state = 'sending'") == 1


def test_create_notification_when_same_body_with_reordered_fields_is_replay(
    make_client, db_path
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)
    first = post(client, {"channel": "email", "recipient": "test@example.com", "text": "Hello"})

    # Act
    replay = post(client, {"text": "Hello", "recipient": "test@example.com", "channel": "email"})

    # Assert: порядок полей не меняет «то же тело»
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert count_rows(db_path, "jobs") == 1


def test_create_notification_when_same_key_different_body_returns_conflict(
    make_client, db_path
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)
    post(client)

    # Act
    conflict = post(client, {**BODY, "text": "Changed"})

    # Assert
    assert_error(conflict, 409, "idempotency_conflict")
    assert count_rows(db_path, "jobs") == 1


def test_create_notification_when_different_keys_same_body_creates_separate_jobs(
    make_client, db_path
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    first = post(client, key="key-a")
    second = post(client, key="key-b")

    # Assert
    assert first.status_code == second.status_code == 202
    assert first.json()["id"] != second.json()["id"]
    assert count_rows(db_path, "jobs") == 2


def test_idempotency_when_application_restarted_still_returns_previous_job(db_path):
    # Arrange: первый запуск приложения создаёт и доставляет Job
    with TestClient(create_app(SQLiteJobRepository(db_path))) as client:
        created = post(client)
        job_id = created.json()["id"]

    # Act: «перезапуск» — новое приложение поверх той же БД
    with TestClient(create_app(SQLiteJobRepository(db_path))) as client:
        replay = post(client)
        conflict = post(client, {**BODY, "text": "Changed"})

    # Assert
    assert created.status_code == 202
    assert replay.status_code == 200
    assert replay.json()["id"] == job_id
    assert replay.json()["state"] == "delivered"
    assert replay.json()["attempts"] == 1
    assert_error(conflict, 409, "idempotency_conflict")
    assert count_rows(db_path, "jobs") == 1
    assert count_rows(db_path, "job_events", "job_id = ? AND to_state = 'sending'", (job_id,)) == 1


@pytest.mark.parametrize(
    "key_length,expected_status",
    [(128, 202), (129, 400)],
    ids=["max_length_accepted", "too_long_rejected"],
)
def test_create_notification_when_key_at_length_boundary_applies_limit(
    make_client, key_length, expected_status
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = post(client, key="k" * key_length)

    # Assert
    assert response.status_code == expected_status
    if expected_status == 400:
        assert_error(response, 400, "invalid_params", "Idempotency-Key")


# ---------------------------------------------------------------------------
# Ошибки: единый формат и правильный статус
# ---------------------------------------------------------------------------


def test_create_notification_when_idempotency_key_missing_returns_400(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = post(client, key=None)

    # Assert
    assert_error(response, 400, "missing_idempotency_key")


@pytest.mark.parametrize(
    "raw_body",
    [b"{not json", b"", b"\xff\xfe"],
    ids=["broken_json", "empty_body", "not_utf8"],
)
def test_create_notification_when_body_is_not_valid_json_returns_bad_request(
    make_client, db_path, raw_body
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)
    headers = {"Idempotency-Key": KEY, "Content-Type": "application/json"}

    # Act
    response = client.post(URL, content=raw_body, headers=headers)

    # Assert
    assert_error(response, 400, "bad_request")
    assert count_rows(db_path, "jobs") == 0


def test_create_notification_when_body_is_json_array_returns_bad_request(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.post(URL, json=[BODY], headers={"Idempotency-Key": KEY})

    # Assert
    assert_error(response, 400, "bad_request")


@pytest.mark.parametrize(
    "request_body,expected_code,expected_field",
    [
        ({**BODY, "channel": "sms"}, "unknown_channel", None),
        ({"recipient": "test@example.com", "text": "Hello"}, "invalid_params", "channel"),
        ({**BODY, "channel": 5}, "invalid_params", "channel"),
        ({**BODY, "recipient": "not-an-email"}, "invalid_params", "recipient"),
        ({**BODY, "recipient": 42}, "invalid_params", "recipient"),
        ({**BODY, "text": "   "}, "invalid_params", "text"),
        ({**BODY, "text": ["x"]}, "invalid_params", "text"),
        ({"channel": "telegram", "recipient": "abc", "text": "Hi"}, "invalid_params", "recipient"),
        (
            {"channel": "webhook", "recipient": "http://insecure.example/hook", "text": "{}"},
            "invalid_params",
            "recipient",
        ),
    ],
    ids=[
        "unknown_channel",
        "channel_missing",
        "channel_not_string",
        "email_malformed",
        "recipient_not_string",
        "text_blank",
        "text_not_string",
        "telegram_bad_chat_id",
        "webhook_not_https",
    ],
)
def test_create_notification_when_params_invalid_returns_400_and_creates_no_job(
    make_client, db_path, request_body, expected_code, expected_field
):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = post(client, request_body)

    # Assert: проверка идёт строго до создания Job
    assert_error(response, 400, expected_code, expected_field)
    assert count_rows(db_path, "jobs") == 0


def test_get_notification_when_id_unknown_returns_404(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.get(f"{URL}/missing")

    # Assert
    assert_error(response, 404, "notification_not_found")


def test_request_when_route_unknown_returns_404_in_common_format(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.get("/api/v1/no-such-route")

    # Assert
    assert_error(response, 404, "notification_not_found")


def test_request_when_method_not_allowed_returns_bad_request_in_common_format(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.delete(URL)

    # Assert
    assert_error(response, 405, "bad_request")


def test_get_notification_when_storage_fails_returns_500_without_internal_details(
    db_path,
    make_client,
):
    # Arrange
    broken_repo = _ExplodingRepository(db_path)
    client, _ = make_client(
        repository=broken_repo, auto_dispatch=False, raise_server_exceptions=False
    )

    # Act
    response = client.get(f"{URL}/any-id")

    # Assert: единый формат, ни путей, ни SQL, ни текста исключения
    assert_error(response, 500, "internal_error")
    assert "secret" not in response.text
    assert "SELECT" not in response.text
    assert "boom" not in response.text


# ---------------------------------------------------------------------------
# Отмена
# ---------------------------------------------------------------------------


def test_cancel_notification_when_job_accepted_moves_to_cancelled_and_blocks_dispatch(
    make_client, repo
):
    # Arrange
    client, dispatcher = make_client(auto_dispatch=False)
    job_id = post(client).json()["id"]

    # Act
    cancelled = client.post(f"{URL}/{job_id}/cancel")
    dispatcher.dispatch(job_id)  # отправка после отмены не должна ничего менять
    fetched = client.get(f"{URL}/{job_id}").json()

    # Assert
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert fetched["state"] == "cancelled"
    assert fetched["attempts"] == 0
    assert repo.get(job_id).state is JobState.CANCELLED


def test_cancel_notification_when_already_cancelled_returns_409(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)
    job_id = post(client).json()["id"]
    client.post(f"{URL}/{job_id}/cancel")

    # Act
    second = client.post(f"{URL}/{job_id}/cancel")

    # Assert
    assert_error(second, 409, "cannot_cancel")


def test_cancel_notification_when_job_already_delivered_returns_409_and_keeps_state(
    make_client,
):
    # Arrange
    client, _ = make_client()
    job_id = post(client).json()["id"]

    # Act
    response = client.post(f"{URL}/{job_id}/cancel")

    # Assert
    assert_error(response, 409, "cannot_cancel")
    assert client.get(f"{URL}/{job_id}").json()["state"] == "delivered"


def test_cancel_notification_when_id_unknown_returns_404(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.post(f"{URL}/missing/cancel")

    # Assert
    assert_error(response, 404, "notification_not_found")


# ---------------------------------------------------------------------------
# Старт приложения и healthz
# ---------------------------------------------------------------------------


def test_application_startup_when_jobs_stuck_recovers_and_dispatches_them(db_path, repo):
    # Arrange: одна задача «зависла» в sending, другая не успела уйти из accepted
    repo.add(Job("job-stuck", "email", "test@example.com", "Hello"))
    repo.add(Job("job-waiting", "email", "test@example.com", "Hello"))
    repo.start_sending("job-stuck")

    # Act: старт приложения (lifespan) и его остановка; остановка дожидается
    # фоновой отправки подобранных задач, поэтому результат читаем после выхода
    with TestClient(create_app(SQLiteJobRepository(db_path))):
        pass

    # Assert
    stuck_after = repo.get("job-stuck")
    assert stuck_after.state is JobState.UNDELIVERED
    assert stuck_after.error == "interrupted"
    assert repo.get("job-waiting").state is JobState.DELIVERED


def test_healthz_when_database_available_returns_ok(make_client):
    # Arrange
    client, _ = make_client(auto_dispatch=False)

    # Act
    response = client.get("/api/v1/healthz")

    # Assert
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_when_migrations_not_applied_returns_503_degraded(tmp_path):
    # Arrange: файл БД есть, схемы нет; клиент без lifespan (старт требует схему)
    bare_repo = SQLiteJobRepository(tmp_path / "bare.db")
    registry = default_registry()
    app = create_app(
        bare_repo,
        registry,
        Dispatcher(registry=registry, repository=bare_repo),
        auto_dispatch=False,
    )
    client = TestClient(app)

    # Act
    response = client.get("/api/v1/healthz")

    # Assert
    assert response.status_code == 503
    assert response.json() == {"status": "degraded"}
