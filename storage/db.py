"""PostgreSQL connection helpers and additive migration runner."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from gateway.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "sql" / "migrations"


def connect(dsn: str | None = None) -> psycopg.Connection:
    return psycopg.connect(dsn or Settings().db_dsn)


def migrate(dsn: str | None = None, migrations_dir=None) -> list[str]:
    """Apply sql/migrations/*.sql in filename order, once each. Additive only."""
    base = Path(migrations_dir) if migrations_dir is not None else MIGRATIONS_DIR
    base.mkdir(parents=True, exist_ok=True)
    applied: list[str] = []
    with connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version TEXT PRIMARY KEY,"
                " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.commit()
        for path in sorted(base.glob("*.sql")):
            version = path.name
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (version,))
                if cur.fetchone():
                    continue
                cur.execute(path.read_text(encoding="utf-8"))
            with conn.cursor() as cur:
                cur.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            conn.commit()
            applied.append(version)
    return applied


def dict_cursor(conn):
    return conn.cursor(row_factory=dict_row)
