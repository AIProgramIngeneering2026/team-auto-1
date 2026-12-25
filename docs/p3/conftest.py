"""Общие фикстуры интеграционных тестов сервиса уведомлений."""

import io
import logging
import os
from urllib.parse import urlencode
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from notifications.observability import JsonFormatter


@pytest.fixture
def pg_url():
    """Каждый тест получает свою пустую схему, включая отдельную историю миграций."""
    base = os.getenv("TEST_DATABASE_URL")
    if not base:
        pytest.skip("Для интеграционных тестов PostgreSQL задайте TEST_DATABASE_URL")
    schema = "test_" + uuid4().hex
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            options = urlencode({"options": "-csearch_path=" + schema})
            yield base + ("&" if "?" in base else "?") + options
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def log_stream():
    """Перехватывает JSON-строки журнала пакета notifications в память."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(JsonFormatter())
    pkg_logger = logging.getLogger("notifications")
    prev_level = pkg_logger.level
    pkg_logger.setLevel(logging.INFO)
    pkg_logger.addHandler(handler)
    try:
        yield buf
    finally:
        pkg_logger.removeHandler(handler)
        pkg_logger.setLevel(prev_level)
