"""Однонаправленный перенос снимка SQLite после миграции 002 в PostgreSQL."""

import argparse
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from notifications.storage import postgres_url
from notifications.storage.postgres_repository import HISTORY, INSERT_EVENT, INSERT_JOB, restore


def import_sqlite(source: Path, url: str) -> int:
    """Скопировать все Job одной транзакцией. Пропускать только точные повторы."""
    count = 0
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src, psycopg.connect(
        url, row_factory=dict_row, connect_timeout=3
    ) as dst:
        src.row_factory = sqlite3.Row
        src.execute("BEGIN")
        for row in src.execute("SELECT * FROM jobs ORDER BY id"):
            job = dict(row)
            for field in ("created_at", "updated_at"):
                job[field] = datetime.fromisoformat(job[field])
            restore(job)  # Проверить доменные инварианты до записи.
            events = []
            for item in src.execute(
                "SELECT * FROM job_events WHERE job_id = ? ORDER BY id", (job["id"],)
            ):
                event = dict(item)
                del event["id"]  # В целевой БД своя последовательность.
                event["created_at"] = datetime.fromisoformat(event["created_at"])
                events.append(event)

            if dst.execute(INSERT_JOB, job).rowcount:
                for event in events:
                    dst.execute(INSERT_EVENT, event)
                count += 1
            else:
                current = dst.execute(
                    "SELECT * FROM jobs WHERE id = %s FOR UPDATE", (job["id"],)
                ).fetchone()
                if current != job or dst.execute(HISTORY, (job["id"],)).fetchall() != events:
                    raise ValueError("Конфликт Job или истории. Перенос отменён.")
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Файл SQLite")
    args = parser.parse_args()
    try:
        url = postgres_url()
    except ValueError as exc:
        parser.error(str(exc))
    try:
        count = import_sqlite(args.source, url)
    except (sqlite3.Error, psycopg.Error, KeyError, ValueError) as exc:
        raise SystemExit(f"Перенос отменён: {type(exc).__name__}. Проверьте схему и данные.") from None
    print(f"Добавлено Job: {count}")
