"""Apply deploy/migrations/*.sql in order, then regenerate the scope views from the catalog.

    python -m app.migrate                       # as assistant_owner (ASSISTANT_OWNER_DATABASE_URL)
    python -m app.migrate --print-source-grants # SQL for the DBA: read access the views need

Runs at deploy time only. The running service never holds DDL rights.
"""

import argparse
import re
import sys
from pathlib import Path

import psycopg
from psycopg import sql

from .config import get_settings
from .domain.catalog import BATCH_COLUMN, GRANTS_TABLE, SCOPE_SCHEMA, Catalog, Relation, load_catalog

MIGRATIONS = Path(__file__).resolve().parent.parent / "deploy" / "migrations"
READER_ROLE = "assistant_reader"
OWNER_ROLE = "assistant_owner"


def apply_migrations(conn: psycopg.Connection) -> list[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS assistant.schema_migrations "
        "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    applied = {row[0] for row in conn.execute("SELECT name FROM assistant.schema_migrations")}
    done = []
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name in applied:
            continue
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO assistant.schema_migrations (name) VALUES (%s)", (path.name,))
        done.append(path.name)
    return done


def view_ddl(relation: Relation, filter_type: str) -> sql.Composed:
    """CREATE VIEW for this relation. filter_type is the source filter column's SQL type.

    The view shows a source row only while the current transaction holds a
    grant for it: grants are keyed by pg_current_xact_id(), which is unique
    for the life of the cluster, so a grant can never be inherited by
    another transaction, even on the same pooled connection.
    """
    if not re.fullmatch(r"[a-z0-9_ ]+(\([0-9, ]+\))?(\[\])?", filter_type):
        raise ValueError(f"unexpected filter column type {filter_type!r}")
    columns = sql.SQL(", ").join(sql.SQL("s.{}").format(sql.Identifier(c)) for c in relation.columns)
    return sql.SQL(
        "CREATE VIEW {schema}.{view} WITH (security_barrier) AS\n"
        "SELECT g.{batch}, {columns}\n"
        "FROM {src_schema}.{src_table} AS s\n"
        "JOIN {schema}.{grants} AS g\n"
        "  ON g.relation = {name}\n"
        " AND g.xid = pg_current_xact_id()\n"
        " AND s.{filter} = g.filter_value::{filter_type}"
    ).format(
        schema=sql.Identifier(SCOPE_SCHEMA),
        view=sql.Identifier(relation.name),
        batch=sql.Identifier(BATCH_COLUMN),
        columns=columns,
        src_schema=sql.Identifier(relation.source_schema),
        src_table=sql.Identifier(relation.source_table),
        grants=sql.Identifier(GRANTS_TABLE),
        name=sql.Literal(relation.name),
        filter=sql.Identifier(relation.filter.column),
        filter_type=sql.SQL(filter_type),
    )


def _column_types(conn: psycopg.Connection, source: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped",
        (source,),
    ).fetchall()
    return dict(rows)


def sync_views(conn: psycopg.Connection, catalog: Catalog) -> list[str]:
    """Drop every view in assistant_scope and create one per catalog relation.

    Fails, changing nothing, if a source table or column named in the catalog
    does not exist, so the catalog cannot drift from the database unnoticed.
    """
    with conn.transaction():
        existing = [r[0] for r in conn.execute(
            "SELECT viewname FROM pg_views WHERE schemaname = %s", (SCOPE_SCHEMA,))]
        for view in existing:
            conn.execute(sql.SQL("DROP VIEW {}.{}").format(sql.Identifier(SCOPE_SCHEMA), sql.Identifier(view)))
        for relation in catalog.relations.values():
            types = _column_types(conn, relation.source)
            if not types:
                raise SystemExit(f"{relation.name}: source table {relation.source} not found or not readable")
            missing = ({relation.filter.column} | set(relation.columns)) - set(types)
            if missing:
                raise SystemExit(f"{relation.name}: columns not in {relation.source}: {sorted(missing)}")
            conn.execute(view_ddl(relation, types[relation.filter.column]))
            conn.execute(sql.SQL("GRANT SELECT ON {}.{} TO {}").format(
                sql.Identifier(SCOPE_SCHEMA), sql.Identifier(relation.name), sql.Identifier(READER_ROLE)))
    return sorted(catalog.relations)


def source_grants(catalog: Catalog) -> str:
    schemas = sorted({r.source_schema for r in catalog.relations.values()})
    lines = [f"GRANT USAGE ON SCHEMA {s} TO {OWNER_ROLE};" for s in schemas]
    lines += [f"GRANT SELECT ON {r.source} TO {OWNER_ROLE};" for r in catalog.relations.values()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m app.migrate")
    parser.add_argument("--print-source-grants", action="store_true")
    args = parser.parse_args(argv)
    settings = get_settings()
    catalog = load_catalog(str(settings.catalog_path))
    if args.print_source_grants:
        print(source_grants(catalog))
        return
    if not settings.owner_database_url:
        sys.exit("ASSISTANT_OWNER_DATABASE_URL is not set")
    with psycopg.connect(settings.owner_database_url.get_secret_value(), autocommit=True) as conn:
        for name in apply_migrations(conn):
            print(f"applied {name}")
        print("views:", ", ".join(sync_views(conn, catalog)))


if __name__ == "__main__":
    main()
