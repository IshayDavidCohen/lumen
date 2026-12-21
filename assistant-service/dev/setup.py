"""Local development and tests only: creates the Assistant's tables and the
reference implementation's grants table and views, as assistant_owner.

    ASSISTANT_OWNER_DATABASE_URL=postgresql://assistant_owner:...@db/lumen python -m dev.setup

Production applies assistant/schema.sql with its own migration tool and runs
python -m scoped_sql.views at deploy time.
"""

import os
from pathlib import Path

import psycopg
from psycopg import sql

from scoped_sql import views
from scoped_sql.catalog import Catalog

SERVICE = Path(__file__).resolve().parents[1]
CATALOG = SERVICE / "dev" / "catalog.toml"


def migrate(conn: psycopg.Connection, catalog: Catalog, app_role: str = "assistant_app") -> None:
    """Idempotent: the tables once, the views every time (the catalog may have changed)."""
    if conn.execute("SELECT to_regclass('assistant.messages')").fetchone()[0] is None:
        with conn.transaction():
            conn.execute((SERVICE / "assistant" / "schema.sql").read_text(encoding="utf-8"))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA assistant TO {r}; GRANT SELECT, INSERT, UPDATE, DELETE "
                                 "ON assistant.conversations, assistant.messages TO {r}").format(
                r=sql.Identifier(app_role)))
    conn.execute(views.SCHEMA.read_text(encoding="utf-8"))
    views.sync_views(conn, catalog)


def main() -> None:
    with psycopg.connect(os.environ["ASSISTANT_OWNER_DATABASE_URL"], autocommit=True) as conn:
        migrate(conn, Catalog.load(CATALOG))
    print("assistant tables and scope views ready")


if __name__ == "__main__":
    main()
