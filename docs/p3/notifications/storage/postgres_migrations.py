"""Версионированные миграции PostgreSQL. Подключение из DATABASE_URL."""

from pathlib import Path

import psycopg

from notifications.storage import postgres_url

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations" / "postgres"


def apply_migrations(url: str, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    if not migrations_dir.is_dir():
        raise FileNotFoundError(migrations_dir)

    applied = []
    with psycopg.connect(url, connect_timeout=3) as conn:
        # Миграторы, запущенные одновременно, последовательно проверяют версии.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('notifications.migrations'))")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        versions = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        for path in sorted(migrations_dir.glob("*.sql")):
            if path.name in versions:
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied


if __name__ == "__main__":
    try:
        versions = apply_migrations(postgres_url())
    except ValueError:
        raise SystemExit("Задайте DATABASE_URL с адресом PostgreSQL.") from None
    except psycopg.Error as exc:
        raise SystemExit(f"Ошибка миграции PostgreSQL: {type(exc).__name__}") from None
    print("Применены миграции:", ", ".join(versions) or "нет новых")
