"""Runs one checked query as assistant_reader, scoped by the database.

Per query:
  1. take a reader connection; BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY;
     read pg_current_xact_id();
  2. on the app pool, insert one grant per selected batch and relation for that
     transaction ID, and commit;
  3. DECLARE a cursor for the SQL and FETCH in chunks, stopping at the row or
     byte limit, so an unbounded result is never materialized;
  4. delete the grants, ROLLBACK, release the connection.

Isolation does not depend on step 4. Grants are keyed by the transaction ID,
which PostgreSQL never reuses, so a grant left behind by a failed cleanup
cannot apply to any later transaction, including one on the same pooled
connection. Leftovers are purged once older than every running transaction.

Requirements (verified at startup by verify_isolation): the reader connects to
the primary (a standby cannot assign transaction IDs), runs READ COMMITTED
(REPEATABLE READ would not see the grant and fails closed with no rows),
cannot read the grants table or any source table directly.
"""

import asyncio
import contextlib
import datetime as dt
import json
import logging
import math
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import AsyncConnection, errors

from .catalog import BATCH_COLUMN, GRANTS_TABLE, SCOPE_SCHEMA, Catalog
from .config import Settings
from .db import Database
from .etl_access import Scope
from .sql_guard import CheckedSql, describe

log = logging.getLogger(__name__)

FETCH_CHUNK = 500
NUMERIC_TYPES = frozenset({"int2", "int4", "int8", "float4", "float8", "numeric", "oid"})


class SqlFailed(Exception):
    """The database refused or aborted the query. The message is shown to the model."""


@dataclass
class Result:
    result_id: str
    sql: str
    relations: frozenset[str]
    columns: list[str]
    types: list[str]
    rows: list[list[Any]]
    truncated: bool
    batch_ids: list[str] = field(default_factory=list)
    note: str = ""  # service-written transformation note, e.g. "avg(latency_ms) per iteration from analysis_a."

    def is_numeric(self, column: str) -> bool:
        return self.types[self.columns.index(column)] in NUMERIC_TYPES

    def column(self, name: str) -> list[Any]:
        index = self.columns.index(name)
        return [row[index] for row in self.rows]

    def preview(self, max_rows: int, max_bytes: int) -> dict[str, Any]:
        """The compact observation the model sees (LLM_PROTOCOL.md)."""
        rows, size = [], 0
        for row in self.rows[:max_rows]:
            size += len(json.dumps(row))
            if size > max_bytes:
                break
            rows.append(row)
        observation: dict[str, Any] = {
            "result_id": self.result_id,
            "columns": self.columns,
            "rows": rows,
            "row_count": None if self.truncated else len(self.rows),
            "truncated": self.truncated,
        }
        if len(rows) < len(self.rows):
            observation["preview"] = f"first {len(rows)} of {'at least ' if self.truncated else ''}{len(self.rows)} rows"
        return observation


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


def _sanitize(exc: psycopg.Error, timeout_ms: int) -> str:
    if isinstance(exc, errors.QueryCanceled):
        return f"The query exceeded the {timeout_ms / 1000:g} s limit. Aggregate or narrow it."
    if isinstance(exc, errors.InsufficientPrivilege):
        return "Not allowed. Query only the listed relations and columns."
    message = (exc.diag.message_primary or "The query failed").strip()
    return message[:300]


class Executor:
    def __init__(self, db: Database, settings: Settings):
        self._db = db
        self._settings = settings
        # Set by verify_isolation(); generated SQL is refused until it passes.
        self.problems: list[str] = ["isolation not verified"]

    @property
    def enabled(self) -> bool:
        return not self.problems

    # ── Startup check: is isolation actually enforced by the database? ──

    async def verify_isolation(self, catalog: Catalog) -> list[str]:
        problems: list[str] = []
        async with self._db.reader.connection() as conn:
            async def one(query: str, *args: Any) -> Any:
                cur = await conn.execute(query, args or None)
                return (await cur.fetchone())[0]

            if await one("SELECT pg_is_in_recovery()"):
                problems.append("reader is connected to a standby; generated SQL needs the primary")
            if await one("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"):
                problems.append("reader role is a superuser or bypasses row security")
            if await one("SELECT current_setting('default_transaction_read_only')") != "on":
                problems.append("reader role is not read-only by default")
            grants = f"{SCOPE_SCHEMA}.{GRANTS_TABLE}"
            if await one("SELECT has_table_privilege(%s, 'SELECT, INSERT, UPDATE, DELETE')", grants):
                problems.append("reader can read or write the grants table")
            for relation in catalog.relations.values():
                readable = await one(
                    "SELECT has_schema_privilege(%s, 'USAGE') AND has_any_column_privilege(%s, 'SELECT')",
                    relation.source_schema, relation.source,
                )
                if readable:
                    problems.append(f"reader can read source table {relation.source} directly")
                view = f"{SCOPE_SCHEMA}.{relation.name}"
                if not await one("SELECT to_regclass(%s) IS NOT NULL AND has_table_privilege(%s, 'SELECT')", view, view):
                    problems.append(f"view {view} is missing or not readable; run python -m app.migrate")
        self.problems = problems
        if problems:
            log.error("Generated SQL disabled: %s", "; ".join(problems))
        await self.purge_stale_grants()
        return problems

    # ── Grants (app pool, committed before the reader's statement) ──

    async def _grant(self, xid: str, rows: list[tuple[str, str, str]]) -> None:
        if not rows:
            return
        relations, batches, values = (list(col) for col in zip(*rows))
        async with self._db.app.connection() as conn:
            await conn.execute(
                "INSERT INTO assistant_scope.grants (xid, relation, batch_id, filter_value) "
                "SELECT %s::xid8, r, b, v FROM unnest(%s::text[], %s::text[], %s::text[]) AS t(r, b, v)",
                (xid, relations, batches, values),
            )

    async def _revoke(self, xid: str) -> None:
        async with self._db.app.connection() as conn:
            await conn.execute("DELETE FROM assistant_scope.grants WHERE xid = %s::xid8", (xid,))

    async def purge_stale_grants(self) -> int:
        """Delete grants of transactions that have ended. Safe at any time, from any replica."""
        async with self._db.app.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM assistant_scope.grants WHERE xid < pg_snapshot_xmin(pg_current_snapshot())")
            return cur.rowcount

    # ── One query ──

    async def run(self, checked: CheckedSql, scope: Scope, result_id: str) -> Result:
        if not self.enabled:
            raise SqlFailed("Data queries are disabled: database isolation is not verified.")
        s = self._settings
        grants = scope.grant_rows(sorted(checked.relations))
        async with self._db.reader.connection() as conn:
            try:
                async with asyncio.timeout(s.query_timeout_ms / 1000 + 2):  # backstop for the whole fetch loop
                    return await self._run_on(conn, checked, scope, grants, result_id)
            except (asyncio.CancelledError, TimeoutError):
                # The statement may still be running on the server: cancel it and
                # discard the connection (the pool replaces closed connections).
                with contextlib.suppress(Exception):
                    await asyncio.shield(conn.cancel_safe(timeout=2))
                with contextlib.suppress(Exception):
                    await conn.close()
                if asyncio.current_task() and asyncio.current_task().cancelling():
                    raise
                raise SqlFailed(f"The query exceeded the {s.query_timeout_ms / 1000:g} s limit. Aggregate or narrow it.") from None
            except psycopg.Error as exc:
                with contextlib.suppress(Exception):
                    await conn.execute("ROLLBACK")
                raise SqlFailed(_sanitize(exc, s.query_timeout_ms)) from None

    async def _run_on(self, conn: AsyncConnection, checked: CheckedSql, scope: Scope,
                      grants: list[tuple[str, str, str]], result_id: str) -> Result:
        s = self._settings
        await conn.execute("BEGIN ISOLATION LEVEL READ COMMITTED READ ONLY")
        cur = await conn.execute("SELECT pg_current_xact_id()::text")
        xid = (await cur.fetchone())[0]
        await self._grant(xid, grants)
        try:
            await conn.execute(f"SET LOCAL statement_timeout = {int(s.query_timeout_ms)}")
            # binary=True uses the extended protocol, which refuses more than one
            # statement, so nothing can follow the cursor in the same call.
            await conn.execute(f"DECLARE assistant_q NO SCROLL CURSOR FOR {checked.text}", binary=True)
            columns: list[str] = []
            types: list[str] = []
            rows: list[list[Any]] = []
            size, truncated = 0, False
            while not truncated:
                cur = await conn.execute(f"FETCH {FETCH_CHUNK} FROM assistant_q", binary=True)
                if not columns and cur.description:
                    columns = [d.name for d in cur.description]
                    types = [getattr(conn.adapters.types.get(d.type_code), "name", "unknown") for d in cur.description]
                chunk = await cur.fetchall()
                for raw in chunk:
                    row = [_jsonable(v) for v in raw]
                    size += len(json.dumps(row))
                    if len(rows) >= s.query_max_rows or size > s.query_max_bytes:
                        truncated = True
                        break
                    rows.append(row)
                if len(chunk) < FETCH_CHUNK:
                    break
        finally:
            try:
                await self._revoke(xid)
            except Exception:  # isolation does not depend on cleanup; purged later
                log.warning("grant cleanup failed for xid %s", xid, exc_info=True)
        await conn.execute("ROLLBACK")

        if len(set(columns)) != len(columns):
            raise SqlFailed("Give every result column a distinct name (use AS).")
        if BATCH_COLUMN in columns:
            index = columns.index(BATCH_COLUMN)
            batch_ids = list(dict.fromkeys(str(r[index]) for r in rows if r[index] is not None))
        else:
            batch_ids = list(dict.fromkeys(b for _, b, _ in grants))
        return Result(result_id=result_id, sql=checked.text, relations=checked.relations, columns=columns,
                      types=types, rows=rows, truncated=truncated, batch_ids=batch_ids, note=describe(checked))
