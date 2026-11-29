import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient

from notifications.api.app import create_app
from notifications.dispatcher import Dispatcher
from notifications.registry import default_registry
from notifications.storage.migrations import apply_migrations
from notifications.storage.sqlite_repository import SQLiteJobRepository


URL = "/api/v1/notifications"
BODY = {"channel": "email", "recipient": "test@example.com", "text": "Hello"}
HEADERS = {"Idempotency-Key": "test-key"}


def assert_error(response, status, code, field=None):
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


def test_api_job_lifecycle_and_errors(tmp_path):
    db = tmp_path / "jobs.db"
    apply_migrations(db)
    repo = SQLiteJobRepository(db)
    registry = default_registry()
    dispatcher = Dispatcher(registry=registry, repository=repo)
    app = create_app(repo, registry, dispatcher, auto_dispatch=False)

    with TestClient(app) as client:
        created = client.post(URL, json={**BODY, "state": "delivered"}, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]
        assert created.json()["state"] == "accepted"

        job_url = f"{URL}/{job_id}"
        status = client.get(job_url)
        assert status.status_code == 200
        assert status.json()["state"] == "accepted"

        dispatcher.dispatch(job_id)
        result = client.get(job_url)
        assert result.status_code == 200
        assert result.json()["state"] == "delivered"
        assert result.json()["attempts"] == 1

        invalid = client.post(URL, json={**BODY, "recipient": 42}, headers=HEADERS)
        assert_error(invalid, 400, "invalid_params", "recipient")
        assert_error(client.get(f"{URL}/missing"), 404, "notification_not_found")
        assert_error(client.post(f"{job_url}/cancel"), 409, "cannot_cancel")


def test_idempotency_survives_restart(tmp_path):
    db = tmp_path / "jobs.db"
    apply_migrations(db)
    with TestClient(create_app(SQLiteJobRepository(db))) as client:
        created = client.post(URL, json=BODY, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]

    with TestClient(create_app(SQLiteJobRepository(db))) as client:
        replay = client.post(URL, json=BODY, headers=HEADERS)
        assert replay.status_code == 200
        assert replay.json()["id"] == job_id
        assert replay.json()["state"] == "delivered"
        assert replay.json()["attempts"] == 1
        conflict = client.post(URL, json={**BODY, "text": "Changed"}, headers=HEADERS)
        assert_error(conflict, 409, "idempotency_conflict")

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT id FROM jobs").fetchall() == [(job_id,)]
        assert conn.execute(
            "SELECT count(*) FROM job_events WHERE job_id = ? AND to_state = 'sending'",
            (job_id,),
        ).fetchone() == (1,)


def test_migrations_create_schema_on_empty_database(tmp_path):
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    versions = apply_migrations(db)
    assert versions == ["001_create_jobs.sql", "002_idempotency_and_history.sql"]
    assert apply_migrations(db) == []

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(version,) for version in versions]
        assert conn.execute("SELECT id, idempotency_key, request_hash FROM jobs").fetchall() == []
        assert conn.execute("SELECT job_id, to_state FROM job_events").fetchall() == []
