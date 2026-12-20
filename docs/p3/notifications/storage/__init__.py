"""Выбор хранилища уведомлений."""

import os

from notifications.repository import JobRepository
from notifications.storage.migrations import apply_migrations
from notifications.storage.postgres_repository import PostgresJobRepository
from notifications.storage.sqlite_repository import SQLiteJobRepository

__all__ = [
    "SQLiteJobRepository", "PostgresJobRepository", "apply_migrations",
    "configured_repository", "postgres_url",
]


def postgres_url() -> str:
    url = os.getenv("DATABASE_URL", "")
    if not url.startswith(("postgresql://", "postgres://")):
        raise ValueError("Задайте DATABASE_URL с адресом PostgreSQL.")
    return url


def configured_repository() -> JobRepository:
    if "DATABASE_URL" in os.environ:
        return PostgresJobRepository(postgres_url())
    return SQLiteJobRepository(os.environ.get("NOTIFICATIONS_DB", "notifications.db"))
