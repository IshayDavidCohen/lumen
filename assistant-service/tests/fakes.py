"""In-memory stand-ins for the loop's two dependencies: a model that replays
scripted actions, and analytics that answer from fixed rows. No database,
broker, worker or HTTP."""

import json

from assistant.application.analytics import Rows
from assistant.domain import Batch, Column, Relation, Scope, SqlFailed

ANALYSIS_A = Relation(
    name="analysis_a", description="Latency samples, several per iteration.", grouping=("iteration",),
    columns={"batch_id": Column("text", description="Batch the row belongs to."),
             "iteration": Column("integer", description="Zero-based iteration (file group within the batch)."),
             "latency_ms": Column("double precision", "ms", "Measured latency of one sample.")})
ANALYSIS_B = Relation(
    name="analysis_b", description="Packet loss per iteration.", grouping=("iteration",),
    columns={"batch_id": Column("text", description="Batch the row belongs to."),
             "iteration": Column("integer", description="Zero-based iteration (file group within the batch)."),
             "loss_pct": Column("numeric(5,2)", "%", "Share of packets lost in the iteration.")})
SCOPE = Scope(
    batches=(Batch("batch-0419", {"analysis_a": "available", "analysis_b": "available"}),
             Batch("batch-0420", {"analysis_a": "available", "analysis_b": "missing"})),
    relations={"analysis_a": ANALYSIS_A, "analysis_b": ANALYSIS_B},
)


def scope(*batch_ids: str) -> Scope:
    return Scope(batches=tuple(b for b in SCOPE.batches if b.batch_id in batch_ids), relations=SCOPE.relations)


class Model:
    """complete(messages, timeout_s): replays actions in order and records what it saw."""

    def __init__(self, *actions):
        self.actions = [a if isinstance(a, str) else json.dumps(a) for a in actions]
        self.seen: list[list[dict[str, str]]] = []

    def __call__(self, messages, timeout_s):
        self.seen.append(list(messages))  # the loop keeps appending to its list
        return self.actions.pop(0)


class Analytics:
    """Every query answers with the same rows (None: the database refuses it)."""

    def __init__(self, rows, truncated=False, columns=("batch_id", "iteration", "mean_ms"),
                 types=("text", "int4", "float8")):
        self.rows, self.truncated, self.columns, self.types = rows, truncated, list(columns), list(types)
        self.queries: list[str] = []
        self.timeouts: list[float] = []

    def load_context(self, batch_ids):
        return scope(*batch_ids)

    def run(self, query, scope, timeout_s):
        self.queries.append(query.text)
        self.timeouts.append(timeout_s)
        if self.rows is None:
            raise SqlFailed("relation is not allowed")
        return Rows(columns=self.columns, types=self.types, rows=[list(r) for r in self.rows],
                    truncated=self.truncated)
