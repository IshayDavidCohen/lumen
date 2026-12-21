"""The analytical interface: everything the Assistant needs from your data layer.

The investigation loop, prompt construction, model protocol and chart binding
depend only on this. scoped_sql/ is the reference implementation (catalog,
generated views, transaction-keyed grants, a read-only reader role); replace it
with your backend's own by supplying an object with these two methods.

Contract for any implementation (the safety guarantees):

  load_context(batch_ids)
      The selected batches, in selection order, with each approved analysis's
      availability, and the relations the model may query: name, description,
      columns (batch_id first) with SQL type, unit and description, grouping
      keys. Only approved relations and columns; never physical table names,
      run IDs or anything the user may not read. ScopeError if the metadata is
      ambiguous. Authorization has already been checked by the caller.

  run(query, scope, timeout_s)
      Execute query.text, which the SQL guard (sql_guard.py) has already
      accepted: one read-only SELECT over the relation names in query.relations.
      It MUST:
        - see only rows of the scope's batches whose analysis is queryable
          (scope.queryable(relation)), enforced by the database, not by
          rewriting or trusting the SQL;
        - run read-only, without access to anything outside the relations;
        - stop after timeout_s;
        - stop reading at its row and byte limits and report truncated=True;
        - name column types as PostgreSQL does (int4, float8, numeric, text, ...);
        - raise SqlFailed with a message safe to show the model if the
          database refuses or aborts the query.
      Never pass query.text to an unrestricted session.
"""

from dataclasses import dataclass
from typing import Any, Protocol

from ..domain import Scope
from .sql_guard import CheckedSql


@dataclass
class Rows:
    columns: list[str]
    types: list[str]
    rows: list[list[Any]]  # JSON-serializable values
    truncated: bool  # a row or byte limit stopped the read


class Analytics(Protocol):
    def load_context(self, batch_ids: list[str]) -> Scope: ...

    def run(self, query: CheckedSql, scope: Scope, timeout_s: float) -> Rows: ...
