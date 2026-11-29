"""Простой раннер пронумерованных SQL-миграций с таблицей версий.

Запуск из командной строки:
    python3 -m notifications.storage.migrations --db notifications.db
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def apply_migrations(
    db_path: str | Path,
    migrations_dir: str | Path = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Применить все неприменённые *.sql миграции в лексикографическом порядке.

    Каждая миграция и её регистрация в ``schema_migrations`` выполняются
    атомарно в одной транзакции (внутри .sql-файлов не должно быть
    явных BEGIN/COMMIT). Повторный вызов идемпотентен.
    """
    if str(db_path) == ":memory:":
        raise ValueError(
            "apply_migrations требует путь к файлу БД SQLite, а не ':memory:'"
        )

    migrations_path = Path(migrations_dir)
    if not migrations_path.is_dir():
        raise FileNotFoundError(f"директория миграций не найдена: {migrations_path}")

    sql_files = sorted(migrations_path.glob("*.sql"))
    applied_now: list[str] = []

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )

        already_applied = {
            row[0]
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }

        for sql_file in sql_files:
            version = sql_file.name
            if version in already_applied:
                continue

            sql = sql_file.read_text(encoding="utf-8")
            try:
                # executescript делает неявный COMMIT до старта, поэтому BEGIN
                # передаётся в начало скрипта и оставляет транзакцию открытой
                # до записи версии и явного COMMIT.
                conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n")
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, datetime.now(timezone.utc).isoformat()),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            applied_now.append(version)
    finally:
        conn.close()

    return applied_now


def _main() -> None:
    parser = argparse.ArgumentParser(description="Применить SQL-миграции к БД SQLite")
    parser.add_argument("--db", required=True, help="Путь к файлу базы данных SQLite")
    parser.add_argument(
        "--migrations-dir",
        default=str(DEFAULT_MIGRATIONS_DIR),
        help="Директория с *.sql файлами миграций",
    )
    args = parser.parse_args()
    applied = apply_migrations(args.db, args.migrations_dir)
    if applied:
        print("Применены миграции:", ", ".join(applied))
    else:
        print("Новых миграций нет.")


if __name__ == "__main__":
    _main()
