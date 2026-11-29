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

    Возвращает список версий, применённых в этом запуске. Повторный вызов
    идемпотентен и возвращает пустой список.
    """
    migrations_path = Path(migrations_dir)
    if not migrations_path.is_dir():
        raise FileNotFoundError(f"директория миграций не найдена: {migrations_path}")

    sql_files = sorted(migrations_path.glob("*.sql"))
    applied_now: list[str] = []

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        conn.commit()

        already_applied = {
            row[0]
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }

        for sql_file in sql_files:
            version = sql_file.name
            if version in already_applied:
                continue

            sql = sql_file.read_text(encoding="utf-8")
            with conn:
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, datetime.now(timezone.utc).isoformat()),
                )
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
