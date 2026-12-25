"""Интерактивная проверка HTTP API с локальной заглушкой email и mock-агентом."""

import json
import time
from uuid import uuid4

import httpx


def run(client: httpx.Client) -> None:
    created = client.post(
        "notifications",
        headers={"Idempotency-Key": str(uuid4())},
        json={"channel": "email", "recipient": "demo@example.org", "text": "Проверка доставки"},
    ).raise_for_status()
    job_id = created.json()["id"]
    url = f"notifications/{job_id}"
    for _ in range(50):
        job = client.get(url).raise_for_status().json()
        if job["state"] not in ("accepted", "sending"):
            break
        time.sleep(0.2)
    if job["state"] != "delivered":
        raise SystemExit(f"Ожидалась доставка через заглушку, получено {job['state']}")

    analysis = client.post(f"{url}/analysis").raise_for_status()
    proposal = analysis.json()
    if proposal["job_id"] != job_id or proposal["status"] != "pending_decision":
        raise SystemExit("Ожидалось новое предложение для завершённого задания")
    print("X-Correlation-ID анализа", analysis.headers["X-Correlation-ID"])
    print(json.dumps(proposal, ensure_ascii=False, indent=2))
    choice = input("Принять (accept) или отклонить (reject)? ").strip()
    comment = input("Обоснование решения: ").strip()
    if choice not in ("accept", "reject") or not comment:
        raise SystemExit("Укажите accept или reject и непустой комментарий")

    response = client.post(
        f"proposals/{proposal['id']}/decision",
        json={"decision": choice, "comment": comment},
    ).raise_for_status()
    print("X-Correlation-ID решения", response.headers["X-Correlation-ID"])
    saved = client.get(f"{url}/analysis").raise_for_status().json()
    status = "accepted" if choice == "accept" else "rejected"
    if saved["proposal"] != {**proposal, "status": status} or saved["decision"] != response.json():
        raise SystemExit("При чтении по Job получены другие данные анализа")
    if client.get(url).raise_for_status().json() != job:
        raise SystemExit("Исходный результат доставки изменился")
    print("Сохранено", saved["decision"]["decision"], saved["decision"]["decided_at"])


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", trust_env=False) as client:
        run(client)
