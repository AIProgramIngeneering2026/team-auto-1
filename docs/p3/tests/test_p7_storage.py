"""Проверки доступности и переноса. PostgreSQL работает в отдельной схеме на тест."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import quote, urlencode
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from notifications.api.app import create_app
from notifications.errors import IdempotencyConflictError, InvalidTransitionError, JobNotFoundError
from notifications.job import Job, JobState
from notifications.repository import InMemoryJobRepository
from notifications.storage import PostgresJobRepository, SQLiteJobRepository, apply_migrations
from notifications.storage.import_sqlite import import_sqlite
from notifications.storage.postgres_migrations import apply_migrations as migrate

URL = "/api/v1/notifications"
BODY = {"channel": "email", "recipient": "demo@example.org", "text": "Проверка"}
HEADERS = {"Idempotency-Key": "p7-demo"}


def test_probes_recover_without_recreating_app(monkeypatch):
    repo = InMemoryJobRepository()
    ping = repo.ping

    def unavailable():
        raise ConnectionError("secret")

    with TestClient(create_app(repository=repo)) as client:
        for online in (True, False, True):
            monkeypatch.setattr(repo, "ping", ping if online else unavailable)
            live = client.get("/api/v1/livez")
            assert live.status_code == 200 and live.json() == {"status": "ok"}
            for path in ("readyz", "healthz"):
                response = client.get(f"/api/v1/{path}")
                assert response.status_code == (200 if online else 503)
                assert response.json() == {"status": "ok" if online else "degraded"}


def test_invalid_database_url_does_not_fall_back_to_sqlite(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        create_app()


@pytest.fixture
def pg_url():
    base = os.getenv("TEST_DATABASE_URL")
    if not base:
        pytest.skip("Для интеграционных тестов PostgreSQL задайте TEST_DATABASE_URL")
    schema = "p7_" + uuid4().hex
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            options = urlencode({"options": "-csearch_path=" + schema})
            yield base + ("&" if "?" in base else "?") + options
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def repo(pg_url):
    migrate(pg_url)
    return PostgresJobRepository(pg_url)


def test_schema_and_migration_rollback(pg_url, tmp_path):
    client = TestClient(create_app(repository=PostgresJobRepository(pg_url)))
    assert client.get("/api/v1/readyz").status_code == 503
    assert client.get("/api/v1/livez").status_code == 200
    assert migrate(pg_url) == [
        "001_create_jobs.sql",
        "002_idempotency_and_history.sql",
        "003_proposals_and_decisions.sql",
    ]
    assert migrate(pg_url) == []
    assert client.get("/api/v1/readyz").status_code == 200
    (tmp_path / "004.sql").write_text("CREATE TABLE probe (n int); SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(pg_url, tmp_path)
    with psycopg.connect(pg_url) as conn:
        assert conn.execute("SELECT to_regclass('probe')").fetchone() == (None,)
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone() == (3,)


def test_read_only_postgres_is_not_ready(pg_url):
    migrate(pg_url)
    # Добавить параметр к options со схемой, заданной фикстурой.
    read_only = PostgresJobRepository(pg_url + quote(" -cdefault_transaction_read_only=on"))
    with TestClient(create_app(repository=read_only)) as client:
        assert client.get("/api/v1/readyz").status_code == 503
        assert client.get("/api/v1/livez").status_code == 200


def new_job(job_id="one"):
    return Job(job_id, **BODY)


def test_concurrent_idempotency_and_cancellation(repo):
    def create(i):
        return repo.add_idempotent(new_job(str(i)), "key", "a" * 64)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, range(4)))
        assert sum(created for _, created in results) == 1
        job_id = results[0][0].id
        assert {job.id for job, _ in results} == {job_id}
        with pytest.raises(IdempotencyConflictError):
            repo.add_idempotent(new_job(), "key", "b" * 64)
        start = pool.submit(repo.start_sending, job_id)
        cancel = pool.submit(repo.cancel, job_id)
        if start.result() is None:
            assert cancel.result().state is JobState.CANCELLED
        else:
            with pytest.raises(InvalidTransitionError):
                cancel.result()
    assert len(repo.history(job_id)) == 2


def test_postgres_lifecycle_and_recovery(repo):
    with pytest.raises(JobNotFoundError):
        repo.get("missing")
    repo.add(new_job())
    with pytest.raises(ValueError):
        repo.add(new_job())
    assert repo.cancel("one").state is JobState.CANCELLED
    assert repo.start_sending("one") is None
    repo.add(new_job("two"))
    sending = repo.start_sending("two")
    sending.record_retry()
    repo.save(sending)
    repo.save(sending)
    with TestClient(create_app(repository=repo)) as client:
        assert client.get(f"{URL}/two").json()["error"]["code"] == "interrupted"
        created = client.post(URL, json=BODY, headers=HEADERS)
        assert created.status_code == 202
        assert repo.get(created.json()["id"]).state is JobState.DELIVERED
    with pytest.raises(InvalidTransitionError):
        repo.save(sending)
    assert [row["event"] for row in repo.history("two")] == [
        "created", "start_sending", "retry", "interrupted"
    ]


def test_event_failure_rolls_back_transition(repo, pg_url):
    repo.add(new_job())
    with psycopg.connect(pg_url) as conn:
        conn.execute("ALTER TABLE job_events ADD CHECK (event <> 'cancel')")
    with pytest.raises(psycopg.errors.CheckViolation):
        repo.cancel("one")
    assert repo.get("one").state is JobState.ACCEPTED
    assert len(repo.history("one")) == 1


def test_import_and_replay_through_api(repo, pg_url, tmp_path, monkeypatch):
    source = tmp_path / "jobs.db"
    apply_migrations(source)
    old = SQLiteJobRepository(source)
    with TestClient(create_app(repository=old)) as client:
        created = client.post(URL, json=BODY, headers=HEADERS)
        job_id = created.json()["id"]
        original = client.get(f"{URL}/{job_id}").json()
    assert original["state"] == "delivered"
    assert import_sqlite(source, pg_url) == 1
    assert import_sqlite(source, pg_url) == 0
    assert repo.history(job_id) == old.history(job_id)
    assert repo.get(job_id).text == BODY["text"]
    monkeypatch.setenv("DATABASE_URL", pg_url)
    with TestClient(create_app()) as client:
        assert client.get(f"{URL}/{job_id}").json() == original
        replay = client.post(URL, json=BODY, headers=HEADERS)
        assert replay.status_code == 200 and replay.json() == original
    old.add(new_job("!first"))
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("UPDATE job_events SET event = 'changed' WHERE job_id = ?", (job_id,))
        conn.commit()
    with pytest.raises(ValueError):
        import_sqlite(source, pg_url)
    with pytest.raises(JobNotFoundError):
        repo.get("!first")
