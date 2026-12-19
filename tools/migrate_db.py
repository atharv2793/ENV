"""Apply additive database migrations.

    python -m tools.migrate_db
"""
from __future__ import annotations

from storage.db import migrate


def main() -> None:
    applied = migrate()
    if applied:
        print("applied:", ", ".join(applied))
    else:
        print("database is up to date")


if __name__ == "__main__":
    main()
