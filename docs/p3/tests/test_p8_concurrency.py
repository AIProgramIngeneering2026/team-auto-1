"""8.5. Параллельные HTTP-запросы и потеря ответа после записи решения."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from notifications.analysis import PostgresProposalRepository, SQLiteProposalRepository
from notifications.api.app import create_app
from notifications.registry import Registry
from notifications.storage import PostgresJobRepository, SQLiteJobRepository, apply_migrations
from notifications.storage.postgres_migrations import apply_migrations as migrate_postgres
from notifications.tools.email import EmailTool
from notifications.tools.stub_adapter import StubAdapter

NOTIFICATIONS = "/api/v1/notifications"
PROPOSALS = "/api/v1/proposals"


@pytest.fixture(params=["sqlite", "postgres"])
def delivery(request, tmp_path):
    if request.param == "postgres":
        url = request.getfixturevalue("pg_url")
        migrate_postgres(url)
        jobs, proposals = PostgresJobRepository(url), PostgresProposalRepository(url)
    else:
        db = tmp_path / "jobs.db"
        apply_migrations(db)
        jobs, proposals = SQLiteJobRepository(db), SQLiteProposalRepository(db)

    adapter = Mock(wraps=StubAdapter("ok"))
    registry = Registry()
    registry.register(EmailTool(adapter))
    app = create_app(repository=jobs, proposal_repository=proposals, registry=registry)
    with TestClient(app) as client:
        created = client.post(
            NOTIFICATIONS,
            headers={"Idempotency-Key": str(uuid4())},
            json={"channel": "email", "recipient": "demo@example.org", "text": "Проверка"},
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        before = client.get(f"{NOTIFICATIONS}/{job_id}").json()
        result = jobs.get(job_id).provider_message_id
        assert before["state"] == "delivered" and result
        adapter.deliver.assert_called_once()

        yield client, proposals, job_id

        assert client.get(f"{NOTIFICATIONS}/{job_id}").json() == before
        assert jobs.get(job_id).provider_message_id == result
        adapter.deliver.assert_called_once()


def _concurrent_posts(client, url, proposals, method, bodies=(None, None)):
    # Оба запроса должны дойти до записи. Для анализа это гарантирует, что
    # оба уже прочитали пустой результат, даже если потоки стартовали не вместе.
    ready = Barrier(2, timeout=10)
    save = getattr(proposals, method)

    def synchronized_save(*args, **kwargs):
        ready.wait()
        return save(*args, **kwargs)

    with (
        patch.object(proposals, method, synchronized_save),
        TestClient(client.app) as peer,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(client.post, url, json=bodies[0])
        second = pool.submit(peer.post, url, json=bodies[1])
        return first.result(), second.result()


def test_concurrent_analysis_returns_the_same_stored_proposal(delivery):
    client, proposals, job_id = delivery
    url = f"{NOTIFICATIONS}/{job_id}/analysis"
    first, second = _concurrent_posts(client, url, proposals, "save_proposal_idempotent")

    assert sorted([first.status_code, second.status_code]) == [200, 201]
    proposal = first.json()
    assert proposal == second.json()
    assert proposal["id"] and proposal["job_id"] == job_id
    assert proposal["attempt"] == 1 and proposal["status"] == "pending_decision"
    assert client.get(url).json() == {"job_id": job_id, "proposal": proposal, "decision": None}


def test_concurrent_opposite_decisions_keep_only_the_winner(delivery):
    client, proposals, job_id = delivery
    url = f"{NOTIFICATIONS}/{job_id}/analysis"
    proposal = client.post(url).json()
    choices = [
        {"decision": "accept", "comment": "Доставка подтверждена"},
        {"decision": "reject", "comment": "Нужна ручная проверка"},
    ]
    responses = _concurrent_posts(
        client, f"{PROPOSALS}/{proposal['id']}/decision", proposals, "save_decision", choices,
    )

    codes = [response.status_code for response in responses]
    assert sorted(codes) == [201, 409]
    assert responses[codes.index(409)].json()["code"] == "decision_conflict"
    winner = codes.index(201)
    decision = responses[winner].json()
    assert decision["decision"] == choices[winner]["decision"]
    assert decision["comment"] == choices[winner]["comment"]
    assert decision["proposal_id"] == proposal["id"] and decision["job_id"] == job_id
    status = "accepted" if decision["decision"] == "accept" else "rejected"
    assert client.get(url).json() == {
        "job_id": job_id,
        "proposal": {**proposal, "status": status},
        "decision": decision,
    }


def test_retry_after_lost_response_returns_original_decision_and_time(delivery):
    client, proposals, job_id = delivery
    url = f"{NOTIFICATIONS}/{job_id}/analysis"
    proposal_id = client.post(url).json()["id"]
    decision_url = f"{PROPOSALS}/{proposal_id}/decision"
    body = {"decision": "accept", "comment": "Проверил доставку"}

    def lose_response(response):
        # Сервис уже ответил, но вызывающий код не получил тело первого ответа.
        raise httpx.ReadTimeout("Ответ потерян", request=response.request)

    with TestClient(client.app) as operator:
        operator.event_hooks["response"].append(lose_response)
        with pytest.raises(httpx.ReadTimeout):
            operator.post(decision_url, json=body)

    stored = proposals.get_decision(proposal_id)
    assert stored is not None
    replay = client.post(decision_url, json=body)
    assert replay.status_code == 200
    assert replay.json() == {
        **body,
        "job_id": job_id,
        "proposal_id": proposal_id,
        "decided_at": stored.decided_at.isoformat(),
    }
    assert client.get(url).json()["decision"] == replay.json()
