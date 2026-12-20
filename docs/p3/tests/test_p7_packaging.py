"""Проверки конфигурации воспроизводимого запуска (практика 7, п. 7.5)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_compose_file_defines_app_and_postgres_with_healthchecks():
    compose_path = REPO_ROOT / "docker-compose.yml"
    assert compose_path.is_file()

    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data["services"]
    assert "db" in services
    assert "app" in services

    db = services["db"]
    assert str(db["image"]).startswith("postgres:16")
    assert "healthcheck" in db

    app = services["app"]
    assert app["depends_on"]["db"]["condition"] == "service_healthy"
    assert "DATABASE_URL" in app["environment"]
    assert "postgresql://" in str(app["environment"]["DATABASE_URL"])
    assert "healthcheck" in app
    health_cmd = " ".join(str(x) for x in app["healthcheck"]["test"])
    assert "/api/v1/readyz" in health_cmd


def test_dockerfile_runs_postgres_migrations_and_uvicorn():
    dockerfile_path = REPO_ROOT / "Dockerfile"
    assert dockerfile_path.is_file()

    content = dockerfile_path.read_text(encoding="utf-8")
    assert "requirements.txt" in content
    assert "openapi.yaml" in content
    assert "notifications.storage.postgres_migrations" in content
    assert "uvicorn" in content
    assert "notifications.api.app:app" in content


def test_env_example_contains_required_keys_without_real_secrets():
    env_example = REPO_ROOT / ".env.example"
    assert env_example.is_file()

    keys: dict[str, str] = {}
    for line in env_example.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, _, value = stripped.partition("=")
        keys[name.strip()] = value.strip()

    for required in (
        "POSTGRES_DB",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "APP_PORT",
        "TELEGRAM_PROVIDER_URL",
    ):
        assert required in keys

    # Без личных токенов по умолчанию
    assert keys["TELEGRAM_PROVIDER_URL"] == ""


def test_gitignore_excludes_local_env_file():
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    lines = {line.strip() for line in gitignore.splitlines()}
    assert ".env" in lines
