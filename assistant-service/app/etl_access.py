"""The only module that knows the ETL metadata tables.

batch_id -> run_id through etl.batches; which analyses exist through
etl.analysis_metadata; how each analysis maps to a relation through the
catalog (catalog.py). Runs as assistant_app, in application code: the model
never reaches these tables.

Adapt the two queries below to the on-prem table and column names (M5).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from psycopg import AsyncConnection

from .catalog import BATCH_COLUMN, SCOPE_SCHEMA, Catalog, Relation

Availability = Literal["available", "empty", "pending", "failed", "missing"]
QUERYABLE: frozenset[str] = frozenset({"available", "empty"})


class ScopeError(Exception):
    """The ETL metadata cannot be mapped unambiguously. The message is safe to show."""


@dataclass(frozen=True)
class BatchContext:
    batch_id: str
    run_id: str
    analyses: dict[str, Availability]


@dataclass(frozen=True)
class RelationInfo:
    relation: Relation
    types: dict[str, str]  # view column -> SQL type, batch_id first


@dataclass(frozen=True)
class Scope:
    batches: tuple[BatchContext, ...]
    relations: dict[str, RelationInfo] = field(default_factory=dict)

    @property
    def batch_ids(self) -> list[str]:
        return [b.batch_id for b in self.batches]

    def queryable(self, relation: str) -> list[BatchContext]:
        return [b for b in self.batches if b.analyses.get(relation) in QUERYABLE]

    def grant_rows(self, relations: Sequence[str]) -> list[tuple[str, str, str]]:
        """(relation, batch_id, filter_value) for every selected batch that has the analysis."""
        rows = []
        for name in sorted(set(relations)):
            info = self.relations.get(name)
            if info is None:
                continue
            for batch in self.queryable(name):
                value = batch.run_id if info.relation.filter.by == "run_id" else batch.batch_id
                rows.append((name, batch.batch_id, value))
        return rows

    def coverage_gaps(self, relations: Sequence[str] | None = None) -> list[str]:
        """One sentence per relation not available for every selected batch (decision 5).

        relations limits the check to those names (e.g. the relations a chart's query read).
        """
        notes = []
        for name in self.relations:
            if relations is not None and name not in relations:
                continue
            by_state: dict[str, list[str]] = {}
            for batch in self.batches:
                state = batch.analyses.get(name, "missing")
                if state != "available":
                    by_state.setdefault(state, []).append(batch.batch_id)
            for state, ids in by_state.items():
                notes.append(f"{name} is {state} for {', '.join(ids)}.")
        return notes


def _availability(status: str, row_count: int | None) -> Availability:
    status = status.lower()
    if status == "completed":
        return "empty" if row_count == 0 else "available"
    if status in ("pending", "queued", "running", "processing"):
        return "pending"
    if status == "failed":
        return "failed"
    raise ScopeError(f"Unrecognized analysis status {status!r}")


async def existing_batches(conn: AsyncConnection, batch_ids: Sequence[str]) -> set[str]:
    cur = await conn.execute("SELECT batch_id FROM etl.batches WHERE batch_id = ANY(%s)", (list(batch_ids),))
    return {row[0] for row in await cur.fetchall()}


async def relation_types(conn: AsyncConnection, catalog: Catalog) -> dict[str, dict[str, str]]:
    """Column types of the generated views, read from the catalog tables.

    A catalog relation without a view means migrate has not run since the
    catalog changed; it is left out (and logged by the caller).
    """
    cur = await conn.execute(
        "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
        "WHERE n.nspname = %s AND c.relkind = 'v' AND c.relname = ANY(%s) ORDER BY c.relname, a.attnum",
        (SCOPE_SCHEMA, sorted(catalog.names)),
    )
    types: dict[str, dict[str, str]] = {}
    for view, column, sql_type in await cur.fetchall():
        types.setdefault(view, {})[column] = sql_type
    expected = {name: {BATCH_COLUMN, *rel.columns} for name, rel in catalog.relations.items()}
    return {name: cols for name, cols in types.items() if set(cols) == expected[name]}


async def resolve_scope(
    conn: AsyncConnection, catalog: Catalog, types: dict[str, dict[str, str]], batch_ids: Sequence[str]
) -> Scope:
    """Batches (in selection order) with their run and per-analysis availability."""
    if not batch_ids:
        return Scope(batches=())
    cur = await conn.execute(
        "SELECT batch_id, run_id FROM etl.batches WHERE batch_id = ANY(%s)", (list(batch_ids),))
    runs: dict[str, list[str]] = {}
    for batch_id, run_id in await cur.fetchall():
        runs.setdefault(batch_id, []).append(run_id)
    cur = await conn.execute(
        "SELECT batch_id, analysis, status, row_count FROM etl.analysis_metadata WHERE batch_id = ANY(%s)",
        (list(batch_ids),),
    )
    meta: dict[str, dict[str, Availability]] = {}
    for batch_id, analysis, status, row_count in await cur.fetchall():
        if analysis not in catalog.names:
            continue  # not approved for the assistant
        analyses = meta.setdefault(batch_id, {})
        if analysis in analyses:
            raise ScopeError(f"{batch_id} has more than one {analysis} record")
        analyses[analysis] = _availability(status, row_count)

    batches = []
    for batch_id in batch_ids:
        found = runs.get(batch_id, [])
        if len(found) != 1:
            raise ScopeError(f"{batch_id} maps to {len(found)} runs")
        analyses = {name: meta.get(batch_id, {}).get(name, "missing") for name in catalog.relations}
        batches.append(BatchContext(batch_id=batch_id, run_id=found[0], analyses=analyses))
    relations = {
        name: RelationInfo(relation=rel, types=types[name])
        for name, rel in catalog.relations.items()
        if name in types
    }
    return Scope(batches=tuple(batches), relations=relations)
