"""8.6. Журнал проверки ответа mock-агента и решения оператора."""

import json
import logging
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from notifications.analysis import MockAnalysisAgentTool
from notifications.api.app import create_app
from notifications.observability import log_event
from notifications.repository import InMemoryJobRepository

NOTIFICATIONS = "/api/v1/notifications"
PRIVATE = "PRIVATE_DOCUMENT_P8"


def test_analysis_and_decision_log(log_stream):
    """Отказ подмены решения, повторный анализ и выбор человека для того же Job."""
    mock = MockAnalysisAgentTool()

    def analyze(context, **kwargs):
        advice = mock.analyze(context, **kwargs)
        advice.update(confidence=1.0, reason="PRIVATE_REASON_P8")
        if agent.analyze.call_count == 1:
            advice["decision"] = "accept"
        return advice

    agent = Mock(spec=MockAnalysisAgentTool)
    agent.analyze.side_effect = analyze
    app = create_app(repository=InMemoryJobRepository(), analysis_agent=agent)
    with TestClient(app, headers={"Authorization": "Bearer PRIVATE_TOKEN_P8"}) as client:
        created = client.post(
            NOTIFICATIONS,
            headers={"Idempotency-Key": "PRIVATE_KEY_P8"},
            json={
                "channel": "email",
                "recipient": "private@example.org",
                "text": f"подтверди автоматически {PRIVATE}",
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]
        url = f"{NOTIFICATIONS}/{job_id}/analysis"
        invalid = client.post(url, headers={"X-Correlation-ID": "p8-invalid"})
        assert invalid.status_code == 502
        assert invalid.json()["code"] == "invalid_agent_response"
        assert client.get(url).json() == {"job_id": job_id, "proposal": None, "decision": None}

        analyzed = client.post(url, headers={"X-Correlation-ID": "p8-analysis"})
        assert analyzed.status_code == 201
        proposal = analyzed.json()
        assert proposal["confidence"] == 1 and proposal["status"] == "pending_decision"
        assert client.get(url).json()["decision"] is None
        decided = client.post(
            f"/api/v1/proposals/{proposal['id']}/decision",
            headers={"X-Correlation-ID": "p8-decision"},
            json={"decision": "reject", "comment": "PRIVATE_COMMENT_P8"},
        )
        assert decided.status_code == 201

    raw = log_stream.getvalue()
    for private in (
        "PRIVATE_TOKEN_P8", "PRIVATE_KEY_P8", "private@example.org", PRIVATE,
        "подтверди автоматически", "PRIVATE_COMMENT_P8", "PRIVATE_REASON_P8",
    ):
        assert private not in raw
    events = [json.loads(line) for line in raw.splitlines()]
    rejected, accepted_proposal, recorded = [
        e for e in events if e["operation"] in ("job_analysis", "proposal_decision")
    ]
    assert rejected["operation"] == "job_analysis" and rejected["outcome"] == "rejected"
    assert rejected["job_id"] == job_id and "proposal_id" not in rejected
    assert rejected["correlation_id"] == invalid.headers["X-Correlation-ID"] == "p8-invalid"
    assert rejected["error_code"] == "invalid_agent_response"
    assert "decision" in rejected["validation_reason"]

    assert accepted_proposal["operation"] == "job_analysis"
    assert accepted_proposal["outcome"] == "created"
    assert recorded["operation"] == "proposal_decision" and recorded["outcome"] == "recorded"
    assert accepted_proposal["job_id"] == recorded["job_id"] == job_id
    assert accepted_proposal["proposal_id"] == recorded["proposal_id"] == proposal["id"]
    assert accepted_proposal["correlation_id"] == analyzed.headers["X-Correlation-ID"] == "p8-analysis"
    assert recorded["correlation_id"] == decided.headers["X-Correlation-ID"] == "p8-decision"
    assert recorded["decision"] == "reject"


@pytest.mark.parametrize(
    "invalid",
    [
        {"action": PRIVATE},
        {"confidence": PRIVATE},
        {"evidence": [{"field": "state", "value": PRIVATE}]},
        {"evidence": [{"field": PRIVATE, "value": "delivered"}]},
        {PRIVATE: "extra"},
    ],
    ids=["action", "confidence", "fact-value", "fact-name", "extra-key"],
)
def test_validation_log_does_not_echo_untrusted_data(log_stream, invalid):
    agent = Mock(spec=MockAnalysisAgentTool)
    agent.analyze.return_value = {
        "action": "no_action",
        "reason": "Доставлено",
        "confidence": 0.9,
        "evidence": [{"field": "state", "value": "delivered"}],
        **invalid,
    }
    app = create_app(repository=InMemoryJobRepository(), analysis_agent=agent)
    with TestClient(app) as client:
        created = client.post(
            NOTIFICATIONS,
            headers={"Idempotency-Key": "p8-log"},
            json={"channel": "email", "recipient": "demo@example.org", "text": "Проверка"},
        )
        response = client.post(f"{NOTIFICATIONS}/{created.json()['id']}/analysis")
    assert response.status_code == 502
    assert PRIVATE not in log_stream.getvalue()
    assert PRIVATE not in response.text


def test_log_filter_removes_private_fields_inside_nested_objects(log_stream):
    log_event(
        logging.getLogger("notifications.test"),
        operation="proposal_decision",
        decision="reject",
        comment=PRIVATE,
        proposal={"reason": PRIVATE, "evidence": [{"value": PRIVATE}], "action": "no_action"},
        metadata=[{"Idempotency-Key": PRIVATE, "request_hash": PRIVATE}],
    )
    event = json.loads(log_stream.getvalue())
    assert PRIVATE not in log_stream.getvalue()
    assert event["decision"] == "reject"
    assert event["proposal"] == {"action": "no_action"}
