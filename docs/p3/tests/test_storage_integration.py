"""Интеграционные тесты слоя хранения: миграции и SQLiteJobRepository.

БД не мокается: каждый тест работает с чистым файлом SQLite в ``tmp_path``.
Тесты не зависят от порядка запуска и друг от друга (общего состояния нет).
Схема: Arrange / Act / Assert; имена: test_<что>_<условия>_<результат>.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest

from notifications.errors import (
    IdempotencyConflictError,
    InvalidTransitionError,
    JobNotFoundError,
)
from notifications.idempotency import canonical_request_hash
from notifications.job import Job, JobState
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository

MIGRATIONS = ["001_create_jobs.sql", "002_idempotency_and_history.sql"]
BODY = {"channel": "email", "recipient": "user@example.com", "text": "Привет"}


def _job(job_id: str = "job-1") -> Job:
    return Job(job_id, "email", "user@example.com", "Привет")


def _events(db_path: Path, job_id: str) -> list[tuple]:
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute(
            "SELECT from_state, to_state, event FROM job_events "
            "WHERE job_id = ? ORDER BY id",
            (job_id,),
        ).fetchall()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "jobs.db"
    apply_migrations(path)
    return path


@pytest.fixture
def repo(db_path: Path) -> SQLiteJobRepository:
    return SQLiteJobRepository(db_path)


# ---------------------------------------------------------------------------
# Миграции
# ---------------------------------------------------------------------------


def test_apply_migrations_when_database_empty_applies_all_in_order(tmp_path):
    # Arrange
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    # Act
    applied = apply_migrations(db)

    # Assert
    assert applied == MIGRATIONS
    with closing(sqlite3.connect(db)) as conn:
        recorded = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    assert recorded == [(version,) for version in MIGRATIONS]


@pytest.mark.parametrize("table", ["jobs", "job_events", "schema_migrations"])
def test_apply_migrations_when_database_empty_creates_expected_table(tmp_path, table):
    # Arrange
    db = tmp_path / "empty.db"

    # Act
    apply_migrations(db)

    # Assert
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
    assert row == (table,)


def test_apply_migrations_when_called_twice_second_call_applies_nothing(tmp_path):
    # Arrange
    db = tmp_path / "jobs.db"
    apply_migrations(db)

    # Act
    second = apply_migrations(db)

    # Assert
    assert second == []
    with closing(sqlite3.connect(db)) as conn:
        count = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()
    assert count == (len(MIGRATIONS),)


def test_apply_migrations_when_migration_fails_rolls_back_and_skips_version(tmp_path):
    # Arrange: первая миграция корректна, вторая падает на середине
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_ok.sql").write_text("CREATE TABLE good (x INTEGER);", encoding="utf-8")
    (migrations / "002_bad.sql").write_text(
        "CREATE TABLE half_done (x INTEGER);\nINSERT INTO no_such_table VALUES (1);",
        encoding="utf-8",
    )
    db = tmp_path / "jobs.db"

    # Act
    with pytest.raises(sqlite3.Error):
        apply_migrations(db, migrations)

    # Assert: версия упавшей миграции не записана, её таблица откатилась
    with closing(sqlite3.connect(db)) as conn:
        versions = conn.execute("SELECT version FROM schema_migrations").fetchall()
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert versions == [("001_ok.sql",)]
    assert "good" in tables
    assert "half_done" not in tables


def test_apply_migrations_when_migrations_dir_missing_raises_file_not_found(tmp_path):
    # Arrange / Act / Assert
    with pytest.raises(FileNotFoundError):
        apply_migrations(tmp_path / "jobs.db", tmp_path / "no_such_dir")


@pytest.mark.parametrize(
    "factory",
    [apply_migrations, SQLiteJobRepository],
    ids=["apply_migrations", "repository"],
)
def test_sqlite_layer_when_path_is_memory_raises_value_error(factory):
    # Arrange / Act / Assert
    with pytest.raises(ValueError):
        factory(":memory:")


# ---------------------------------------------------------------------------
# Репозиторий: добавление, чтение, идемпотентность
# ---------------------------------------------------------------------------


def test_repository_add_when_new_job_persists_across_repository_instances(db_path, repo):
    # Arrange
    job = _job()

    # Act
    repo.add(job)
    loaded = SQLiteJobRepository(db_path).get(job.id)

    # Assert
    assert loaded.id == job.id
    assert loaded.state is JobState.ACCEPTED
    assert (loaded.channel, loaded.recipient, loaded.text) == (
        "email",
        "user@example.com",
        "Привет",
    )
    assert _events(db_path, job.id) == [(None, "accepted", "created")]


def test_repository_add_when_id_already_exists_raises_value_error(repo):
    # Arrange
    repo.add(_job("job-1"))

    # Act / Assert
    with pytest.raises(ValueError):
        repo.add(_job("job-1"))


def test_repository_get_when_job_missing_raises_job_not_found(repo):
    # Arrange / Act / Assert
    with pytest.raises(JobNotFoundError):
        repo.get("missing")


def test_repository_add_idempotent_when_same_key_and_body_returns_existing_job(db_path, repo):
    # Arrange
    request_hash = canonical_request_hash(BODY)
    first, created_first = repo.add_idempotent(_job("job-1"), "key-1", request_hash)

    # Act
    second, created_second = repo.add_idempotent(_job("job-2"), "key-1", request_hash)

    # Assert
    assert (created_first, created_second) == (True, False)
    assert second.id == first.id == "job-1"
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM jobs").fetchone() == (1,)


def test_repository_add_idempotent_when_same_key_different_body_raises_conflict(db_path, repo):
    # Arrange
    repo.add_idempotent(_job("job-1"), "key-1", canonical_request_hash(BODY))
    other_hash = canonical_request_hash({**BODY, "text": "Другой текст"})

    # Act / Assert
    with pytest.raises(IdempotencyConflictError):
        repo.add_idempotent(_job("job-2"), "key-1", other_hash)

    # новый Job не появился, история первого не тронута
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT id FROM jobs").fetchall() == [("job-1",)]
    assert _events(db_path, "job-2") == []


def test_repository_add_idempotent_when_different_keys_creates_separate_jobs(repo):
    # Arrange
    request_hash = canonical_request_hash(BODY)

    # Act
    _, created_a = repo.add_idempotent(_job("job-1"), "key-a", request_hash)
    _, created_b = repo.add_idempotent(_job("job-2"), "key-b", request_hash)

    # Assert
    assert created_a is True and created_b is True


def test_repository_add_idempotent_when_parallel_same_key_creates_exactly_one_job(db_path, repo):
    # Arrange: 8 одновременных одинаковых запросов с одним ключом
    request_hash = canonical_request_hash(BODY)

    def submit(index: int) -> tuple[str, bool]:
        stored, created = repo.add_idempotent(_job(f"job-{index}"), "same-key", request_hash)
        return stored.id, created

    # Act
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))

    # Assert: ровно один создатель, все остальные получили тот же Job
    assert sum(1 for _, created in results if created) == 1
    assert len({job_id for job_id, _ in results}) == 1
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM jobs").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM job_events").fetchone() == (1,)


# ---------------------------------------------------------------------------
# Репозиторий: переходы и история в одной транзакции
# ---------------------------------------------------------------------------


def test_repository_transitions_when_job_delivered_write_full_history_in_order(db_path, repo):
    # Arrange
    repo.add(_job())

    # Act
    job = repo.start_sending("job-1")
    job.mark_delivered("msg-1")
    repo.save(job)

    # Assert
    stored = repo.get("job-1")
    assert stored.state is JobState.DELIVERED
    assert stored.attempts == 1
    assert stored.provider_message_id == "msg-1"
    assert _events(db_path, "job-1") == [
        (None, "accepted", "created"),
        ("accepted", "sending", "start_sending"),
        ("sending", "delivered", "delivered"),
    ]


def test_repository_save_when_retry_recorded_writes_retry_event(db_path, repo):
    # Arrange
    repo.add(_job())
    job = repo.start_sending("job-1")

    # Act
    job.record_retry()
    repo.save(job)

    # Assert
    assert repo.get("job-1").attempts == 2
    assert _events(db_path, "job-1")[-1] == ("sending", "sending", "retry")


def test_repository_start_sending_when_history_insert_fails_rolls_back_job(db_path, repo):
    repo.add(_job())
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("""
            CREATE TRIGGER reject_start_event BEFORE INSERT ON job_events
            WHEN NEW.event = 'start_sending'
            BEGIN
                SELECT RAISE(ABORT, 'start event rejected');
            END;
            """)

    with pytest.raises(sqlite3.IntegrityError, match="start event rejected"):
        repo.start_sending("job-1")

    stored = repo.get("job-1")
    assert stored.state is JobState.ACCEPTED
    assert stored.attempts == 0
    assert _events(db_path, "job-1") == [(None, "accepted", "created")]


def test_repository_save_when_nothing_changed_writes_no_new_event(db_path, repo):
    # Arrange
    repo.add(_job())
    job = repo.start_sending("job-1")
    events_before = _events(db_path, "job-1")

    # Act
    repo.save(job)

    # Assert
    assert _events(db_path, "job-1") == events_before


def test_repository_save_when_stored_job_already_terminal_raises_and_keeps_result(db_path, repo):
    # Arrange: две «копии» одного Job в sending; одна завершила доставку
    repo.add(_job())
    winner = repo.start_sending("job-1")
    loser = repo.get("job-1")
    winner.mark_delivered("msg-1")
    repo.save(winner)
    loser.mark_undelivered("provider_timeout")

    # Act / Assert: второй итог отклонён, первый остаётся
    with pytest.raises(InvalidTransitionError):
        repo.save(loser)
    stored = repo.get("job-1")
    assert stored.state is JobState.DELIVERED
    assert stored.error is None
    assert _events(db_path, "job-1")[-1] == ("sending", "delivered", "delivered")


def test_repository_save_when_job_missing_raises_job_not_found(repo):
    # Arrange / Act / Assert
    with pytest.raises(JobNotFoundError):
        repo.save(_job("ghost"))


def test_repository_cancel_when_job_accepted_moves_to_cancelled_with_event(db_path, repo):
    # Arrange
    repo.add(_job())

    # Act
    cancelled = repo.cancel("job-1")

    # Assert
    assert cancelled.state is JobState.CANCELLED
    assert repo.get("job-1").state is JobState.CANCELLED
    assert _events(db_path, "job-1")[-1] == ("accepted", "cancelled", "cancel")


def test_repository_cancel_when_job_already_sending_raises_and_changes_nothing(db_path, repo):
    # Arrange
    repo.add(_job())
    repo.start_sending("job-1")
    events_before = _events(db_path, "job-1")

    # Act / Assert
    with pytest.raises(InvalidTransitionError) as exc_info:
        repo.cancel("job-1")

    assert exc_info.value.event == "cancel"
    assert repo.get("job-1").state is JobState.SENDING
    assert _events(db_path, "job-1") == events_before


def test_repository_cancel_when_job_missing_raises_job_not_found(repo):
    # Arrange / Act / Assert
    with pytest.raises(JobNotFoundError):
        repo.cancel("missing")


def test_repository_start_sending_when_job_cancelled_returns_none(db_path, repo):
    # Arrange
    repo.add(_job())
    repo.cancel("job-1")

    # Act
    result = repo.start_sending("job-1")

    # Assert: гонку «отмена или отправка» выиграла отмена
    assert result is None
    assert repo.get("job-1").state is JobState.CANCELLED
    assert repo.get("job-1").attempts == 0


def test_repository_when_cancel_and_start_compete_persists_only_one_transition(db_path, repo):
    repo.add(_job())
    ready = Barrier(2, timeout=10)

    def cancel():
        ready.wait()
        try:
            return repo.cancel("job-1")
        except InvalidTransitionError as exc:
            assert exc.event == "cancel"
            assert exc.from_state == JobState.SENDING.value
            return None

    def start():
        ready.wait()
        return repo.start_sending("job-1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel_future = pool.submit(cancel)
        start_future = pool.submit(start)
        cancelled = cancel_future.result()
        started = start_future.result()

    assert (cancelled is None) != (started is None)
    stored = repo.get("job-1")
    if cancelled is not None:
        assert cancelled.state is stored.state is JobState.CANCELLED
        assert stored.attempts == 0
        transition = ("accepted", "cancelled", "cancel")
    else:
        assert started.state is stored.state is JobState.SENDING
        assert stored.attempts == 1
        transition = ("accepted", "sending", "start_sending")
    assert _events(db_path, "job-1") == [(None, "accepted", "created"), transition]


def test_repository_start_sending_when_job_missing_raises_job_not_found(repo):
    # Arrange / Act / Assert
    with pytest.raises(JobNotFoundError):
        repo.start_sending("missing")


def test_repository_find_by_state_when_jobs_in_different_states_returns_only_matching(repo):
    # Arrange
    for job_id in ("job-a", "job-b", "job-c"):
        repo.add(_job(job_id))
    repo.start_sending("job-b")
    repo.cancel("job-c")

    # Act
    accepted = repo.find_by_state(JobState.ACCEPTED)
    sending = repo.find_by_state(JobState.SENDING)

    # Assert
    assert [job.id for job in accepted] == ["job-a"]
    assert [job.id for job in sending] == ["job-b"]


def test_repository_history_when_job_has_transitions_returns_rows_in_order(repo):
    # Arrange
    repo.add(_job())
    job = repo.start_sending("job-1")
    job.mark_undelivered("provider_timeout")
    repo.save(job)

    # Act
    history = repo.history("job-1")

    # Assert
    assert [(row["to_state"], row["event"]) for row in history] == [
        ("accepted", "created"),
        ("sending", "start_sending"),
        ("undelivered", "failed"),
    ]
    assert history[-1]["error"] == "provider_timeout"


# ---------------------------------------------------------------------------
# Проверка доступности БД (для /healthz)
# ---------------------------------------------------------------------------


def test_repository_ping_when_schema_applied_does_not_raise(repo):
    # Arrange / Act / Assert
    repo.ping()


def test_repository_ping_when_migrations_not_applied_raises_operational_error(tmp_path):
    # Arrange: файл БД есть, таблиц нет
    repo = SQLiteJobRepository(tmp_path / "bare.db")

    # Act / Assert
    with pytest.raises(sqlite3.OperationalError):
        repo.ping()


# ---------------------------------------------------------------------------
# Запуск миграций из командной строки
# ---------------------------------------------------------------------------


def test_migrations_cli_when_run_twice_reports_applied_then_nothing_new(
    tmp_path, monkeypatch, capsys
):
    # Arrange
    from notifications.storage import migrations

    db = tmp_path / "cli.db"
    monkeypatch.setattr("sys.argv", ["migrations", "--db", str(db)])

    # Act
    migrations._main()
    first_output = capsys.readouterr().out
    migrations._main()
    second_output = capsys.readouterr().out

    # Assert
    assert "Применены миграции" in first_output
    assert all(version in first_output for version in MIGRATIONS)
    assert "Новых миграций нет" in second_output
