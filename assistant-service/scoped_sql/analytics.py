"""ScopedSqlAnalytics: the reference implementation of the Assistant's analytical
interface (assistant/application/analytics.py), enforcing scope in PostgreSQL.

    analytics = ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(path))

  app_engine     reads etl.batches / etl.analysis_metadata and writes the grants
                 (a role with assistant_app's privileges, deploy: roles.sql)
  reader_engine  assistant_reader, on the PRIMARY: runs the model's SQL, can read
                 only the generated views in assistant_scope (views.py)

Both are SQLAlchemy engines with the psycopg (3) driver: postgresql+psycopg://.

load_context(batch_ids): the batches' runs and analysis availability (the two
ETL metadata queries below: adapt them to the on-prem tables), and each catalog
relation with its view's column types.

run(query, scope, timeout_s), per query:
  1. take a reader connection; READ COMMITTED READ ONLY; read pg_current_xact_id();
  2. on the app engine, insert one grant per selected batch and relation for that
     transaction ID, and commit;
  3. DECLARE a cursor for the SQL and FETCH in chunks, stopping at the row or
     byte limit, so an unbounded result is never materialized;
  4. delete the grants, ROLLBACK, return the connection.

Isolation does not depend on step 4. Grants are keyed by the transaction ID,
which PostgreSQL never reuses, so a grant left behind by a failed cleanup
cannot apply to any later transaction, including one on the same pooled
connection. Leftovers are purged once older than every running transaction.

Before the first query, verify_isolation() checks that the database really
enforces this: the reader is on the primary, is not a superuser and is
read-only by default, cannot touch the grants table or read any source table,
and every view exists. Until it passes, every query is refused.
"""

import datetime as dt
import json
import logging
import math
import time
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import errors
from sqlalchemy import Engine, text

from assistant.application.analytics import Rows
from assistant.application.sql_guard import CheckedSql
from assistant.domain import Availability, Batch, Column, Relation, Scope, ScopeError, SqlFailed

from .catalog import BATCH_COLUMN, GRANTS_TABLE, SCOPE_SCHEMA, Catalog

log = logging.getLogger(__name__)

FETCH_CHUNK = 500


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def _sanitize(exc: psycopg.Error, timeout_s: float) -> str:
    if isinstance(exc, errors.QueryCanceled):
        return f"The query exceeded the {timeout_s:g} s limit. Aggregate or narrow it."
    if isinstance(exc, errors.InsufficientPrivilege):
        return "Not allowed. Query only the listed relations and columns."
    message = (exc.diag.message_primary or "The query failed").strip()
    return message[:300]


def _availability(status: str, row_count: int | None) -> Availability:
    status = status.lower()
    if status == "completed":
        return "empty" if row_count == 0 else "available"
    if status in ("pending", "queued", "running", "processing"):
        return "pending"
    if status == "failed":
        return "failed"
    raise ScopeError(f"Unrecognized analysis status {status!r}")


class ScopedSqlAnalytics:
    def __init__(self, app_engine: Engine, reader_engine: Engine, catalog: Catalog, *,
                 max_rows: int = 10_000, max_bytes: int = 1_048_576):
        self._app = app_engine
        self._reader = reader_engine
        self._catalog = catalog
        self._max_rows = max_rows
        self._max_bytes = max_bytes
        self.problems: list[str] | None = None  # None until verify_isolation() has run

    # ── Context ──

    def load_context(self, batch_ids: list[str]) -> Scope:
        """Batches (in selection order) with per-analysis availability, and the relations."""
        if not batch_ids:
            return Scope(batches=())
        with self._app.connect() as conn:
            types = self._view_types(conn)
            runs = self._runs(conn, batch_ids)
            # ETL metadata: which analyses ran for each batch. Adapt to the on-prem table.
            meta: dict[str, dict[str, Availability]] = {}
            for batch_id, analysis, status, row_count in conn.execute(text(
                    "SELECT batch_id, analysis, status, row_count FROM etl.analysis_metadata "
                    "WHERE batch_id = ANY(:ids)"), {"ids": list(batch_ids)}):
                if analysis not in self._catalog.names:
                    continue  # not approved for the assistant
                analyses = meta.setdefault(batch_id, {})
                if analysis in analyses:
                    raise ScopeError(f"{batch_id} has more than one {analysis} record")
                analyses[analysis] = _availability(status, row_count)
        for batch_id in batch_ids:
            if len(runs.get(batch_id, [])) != 1:
                raise ScopeError(f"{batch_id} maps to {len(runs.get(batch_id, []))} runs")
        batches = tuple(
            Batch(batch_id, {name: meta.get(batch_id, {}).get(name, "missing") for name in self._catalog.relations})
            for batch_id in batch_ids)
        relations = {name: self._relation(name, types[name]) for name in self._catalog.relations if name in types}
        return Scope(batches=batches, relations=relations)

    def _relation(self, name: str, types: dict[str, str]) -> Relation:
        spec = self._catalog.relations[name]
        columns = {BATCH_COLUMN: Column(types[BATCH_COLUMN], description="Batch the row belongs to.")}
        for column, info in spec.columns.items():
            columns[column] = Column(types[column], info.unit, info.description)
        return Relation(name=name, columns=columns, description=spec.description, grouping=tuple(spec.grouping))

    @staticmethod
    def _runs(conn, batch_ids: Sequence[str]) -> dict[str, list[str]]:
        # ETL metadata: batch -> run. Adapt to the on-prem table.
        runs: dict[str, list[str]] = {}
        for batch_id, run_id in conn.execute(text("SELECT batch_id, run_id FROM etl.batches WHERE batch_id = ANY(:ids)"),
                                             {"ids": list(batch_ids)}):
            runs.setdefault(batch_id, []).append(run_id)
        return runs

    def _view_types(self, conn) -> dict[str, dict[str, str]]:
        """Column types of the generated views. A catalog relation without a matching
        view (views.py not run since the catalog changed) is left out."""
        types: dict[str, dict[str, str]] = {}
        for view, column, sql_type in conn.execute(text(
                "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
                "WHERE n.nspname = :schema AND c.relkind = 'v' AND c.relname = ANY(:names) "
                "ORDER BY c.relname, a.attnum"), {"schema": SCOPE_SCHEMA, "names": sorted(self._catalog.names)}):
            types.setdefault(view, {})[column] = sql_type
        expected = {name: {BATCH_COLUMN, *rel.columns} for name, rel in self._catalog.relations.items()}
        return {name: cols for name, cols in types.items() if set(cols) == expected[name]}

    # ── Isolation check ──

    def verify_isolation(self) -> list[str]:
        """Is isolation actually enforced by the database? Records and returns the problems."""
        problems: list[str] = []
        with self._reader.connect() as conn:
            def one(query: str, **args: Any) -> Any:
                return conn.execute(text(query), args).scalar()

            if one("SELECT pg_is_in_recovery()"):
                problems.append("reader is connected to a standby; generated SQL needs the primary")
            if one("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"):
                problems.append("reader role is a superuser or bypasses row security")
            if one("SELECT current_setting('default_transaction_read_only')") != "on":
                problems.append("reader role is not read-only by default")
            grants = f"{SCOPE_SCHEMA}.{GRANTS_TABLE}"
            if one("SELECT has_table_privilege(:t, 'SELECT, INSERT, UPDATE, DELETE')", t=grants):
                problems.append("reader can read or write the grants table")
            for relation in self._catalog.relations.values():
                if one("SELECT has_schema_privilege(:s, 'USAGE') AND has_any_column_privilege(:t, 'SELECT')",
                       s=relation.source_schema, t=relation.source):
                    problems.append(f"reader can read source table {relation.source} directly")
                view = f"{SCOPE_SCHEMA}.{relation.name}"
                if not one("SELECT to_regclass(:v) IS NOT NULL AND has_table_privilege(:v, 'SELECT')", v=view):
                    problems.append(f"view {view} is missing or not readable; run python -m scoped_sql.views")
        self.problems = problems
        if problems:
            log.error("Generated SQL disabled: %s", "; ".join(problems))
        self.purge_stale_grants()
        return problems

    def purge_stale_grants(self) -> int:
        """Delete grants of transactions that have ended. Safe at any time, from any process."""
        with self._app.begin() as conn:
            return conn.execute(text(
                "DELETE FROM assistant_scope.grants WHERE xid < pg_snapshot_xmin(pg_current_snapshot())")).rowcount

    # ── One query ──

    def run(self, query: CheckedSql, scope: Scope, timeout_s: float) -> Rows:
        if self.problems is None:
            self.verify_isolation()
        if self.problems:
            raise SqlFailed("Data queries are disabled: database isolation is not verified.")
        grants = self._grant_rows(scope, sorted(query.relations))
        with self._reader.connect() as conn:
            conn = conn.execution_options(isolation_level="READ COMMITTED", postgresql_readonly=True)
            raw: psycopg.Connection = conn.connection.driver_connection
            try:
                return self._run_on(raw, query, grants, timeout_s)
            except psycopg.Error as exc:
                raw.rollback()
                raise SqlFailed(_sanitize(exc, timeout_s)) from None

    def _grant_rows(self, scope: Scope, relations: Sequence[str]) -> list[tuple[str, str, str]]:
        """(relation, batch_id, filter_value) for every selected batch whose analysis is queryable."""
        wanted = [(name, b.batch_id) for name in relations if name in self._catalog.relations
                  for b in scope.queryable(name)]
        by_run = any(self._catalog.relations[name].filter.by == "run_id" for name, _ in wanted)
        if by_run:
            with self._app.connect() as conn:
                runs = self._runs(conn, sorted({b for _, b in wanted}))
        rows = []
        for name, batch_id in wanted:
            if self._catalog.relations[name].filter.by == "run_id":
                found = runs.get(batch_id, [])
                if len(found) != 1:
                    raise SqlFailed(f"{batch_id} maps to {len(found)} runs")
                rows.append((name, batch_id, found[0]))
            else:
                rows.append((name, batch_id, batch_id))
        return rows

    def _run_on(self, raw: psycopg.Connection, query: CheckedSql, grants: list[tuple[str, str, str]],
                timeout_s: float) -> Rows:
        started = time.monotonic()
        xid = raw.execute("SELECT pg_current_xact_id()::text").fetchone()[0]  # opens the transaction
        self._grant(xid, grants)
        try:
            raw.execute(f"SET LOCAL statement_timeout = {max(1, int(timeout_s * 1000))}")
            # binary=True uses the extended protocol, which refuses more than one
            # statement, so nothing can follow the cursor in the same call.
            raw.execute(f"DECLARE assistant_q NO SCROLL CURSOR FOR {query.text}", binary=True)
            columns: list[str] = []
            types: list[str] = []
            rows: list[list[Any]] = []
            size, truncated = 0, False
            while not truncated:
                if time.monotonic() - started > timeout_s:  # each FETCH has its own statement_timeout
                    raise SqlFailed(f"The query exceeded the {timeout_s:g} s limit. Aggregate or narrow it.")
                cur = raw.execute(f"FETCH {FETCH_CHUNK} FROM assistant_q", binary=True)
                if not columns and cur.description:
                    columns = [d.name for d in cur.description]
                    types = [getattr(raw.adapters.types.get(d.type_code), "name", "unknown") for d in cur.description]
                chunk = cur.fetchall()
                for record in chunk:
                    row = [_jsonable(v) for v in record]
                    size += len(json.dumps(row))
                    if len(rows) >= self._max_rows or size > self._max_bytes:
                        truncated = True
                        break
                    rows.append(row)
                if len(chunk) < FETCH_CHUNK:
                    break
        finally:
            try:
                self._revoke(xid)
            except Exception:  # isolation does not depend on cleanup; purged later
                log.warning("grant cleanup failed for xid %s", xid, exc_info=True)
            raw.rollback()
        return Rows(columns=columns, types=types, rows=rows, truncated=truncated)

    # ── Grants (app engine, committed before the reader's statement) ──

    def _grant(self, xid: str, rows: list[tuple[str, str, str]]) -> None:
        if not rows:
            return
        relations, batches, values = (list(col) for col in zip(*rows))
        with self._app.begin() as conn:
            conn.execute(text(
                "INSERT INTO assistant_scope.grants (xid, relation, batch_id, filter_value) "
                "SELECT CAST(:xid AS xid8), r, b, v "
                "FROM unnest(CAST(:r AS text[]), CAST(:b AS text[]), CAST(:v AS text[])) AS t(r, b, v)"),
                {"xid": xid, "r": relations, "b": batches, "v": values})

    def _revoke(self, xid: str) -> None:
        with self._app.begin() as conn:
            conn.execute(text("DELETE FROM assistant_scope.grants WHERE xid = CAST(:xid AS xid8)"), {"xid": xid})
