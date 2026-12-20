"""The orchestrator alone, with in-memory fakes for its ports: no FastAPI,
PostgreSQL or RabbitMQ. The database-backed behavior is in test_api_db.py."""

import json
import uuid

from app.application.orchestrator import Orchestrator
from app.config import Settings
from app.domain.errors import SqlFailed, Unavailable
from app.domain.models import Job, Outcome, Result, Scope, Turn
from tests.test_prompt_model import CATALOG, SCOPE

SQL = "SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a GROUP BY 1, 2"
FIGURE = {"data": [{"type": "bar", "x": "$iteration", "y": "$mean_ms", "group": "$batch_id"}]}


class Executions:
    def __init__(self, turns=(), fail_writes=0):
        self.turns, self.fail_writes = list(turns), fail_writes
        self.stages, self.completed, self.failed = [], [], []
        self.history_limits = []

    async def owns(self, job):
        return True

    async def set_stage(self, job, stage):
        self.stages.append(stage)
        return True

    async def complete(self, job, content, trace):
        if self.fail_writes:
            self.fail_writes -= 1
            raise Unavailable("down")
        self.completed.append((content, trace))
        return True

    async def fail(self, job, error):
        self.failed.append(error)
        return True

    async def written(self, job, status):
        return False

    async def history(self, job, limit):
        self.history_limits.append(limit)
        return self.turns[-limit:]


class Analytics:
    def __init__(self, rows, truncated=False):
        self.rows, self.truncated, self.queries = rows, truncated, []

    async def load_scope(self, catalog, batch_ids):
        return Scope(batches=tuple(b for b in SCOPE.batches if b.batch_id in batch_ids), relations=SCOPE.relations)

    async def run(self, checked, scope, result_id):
        self.queries.append(checked.text)
        if self.rows is None:
            raise SqlFailed("relation is not allowed")
        return Result(result_id=result_id, sql=checked.text, relations=checked.relations,
                      columns=["batch_id", "iteration", "mean_ms"], types=["text", "int4", "float8"],
                      rows=self.rows, truncated=self.truncated, batch_ids=["batch-0419"], note="mean latency per iteration")


class Model:
    def __init__(self, *actions):
        self.actions, self.seen = [json.dumps(a) for a in actions], []

    async def complete(self, messages, *, timeout):
        self.seen.append(list(messages))  # the orchestrator keeps appending to its list
        return self.actions.pop(0)


class Authorizer:
    def __init__(self, readable=("batch-0419", "batch-0420")):
        self.ids = set(readable)

    async def readable(self, user, batch_ids):
        return self.ids & set(batch_ids)


def job(mode="graph", request="Plot mean latency by iteration", batches=("batch-0419",)) -> Job:
    return Job(execution_id=str(uuid.uuid4()), claim_token=uuid.uuid4(), conversation_id=str(uuid.uuid4()),
               owner_id="u1", sequence=4, mode=mode, batch_ids=list(batches), request=request)


def orchestrator(executions, analytics, model, authorizer=None, **settings) -> Orchestrator:
    values = {"retry_backoff_initial_s": 0.01, "retry_backoff_max_s": 0.01, **settings}
    return Orchestrator(executions, analytics, model, authorizer or Authorizer(), CATALOG, Settings(**values))


async def test_a_graph_request_completes_with_a_chart():
    executions = Executions()
    analytics = Analytics([["batch-0419", 0, 12.0], ["batch-0419", 1, 15.0]])
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    assert await orchestrator(executions, analytics, model).run(job()) == Outcome.SAVED
    assert executions.stages == ["Building chart"]
    (content, trace), = executions.completed
    assert content["artifacts"][0]["figure"]["data"][0]["y"] == [12.0, 15.0]
    assert trace["queries"] == [{"result_id": "r1", "sql": analytics.queries[0]}]
    assert len(trace["charts"]) == 1


async def test_an_empty_result_is_answered_without_another_model_call():
    executions, model = Executions(), Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    assert await orchestrator(executions, Analytics([]), model).run(job()) == Outcome.SAVED
    (content, trace), = executions.completed
    assert content["artifacts"] == [] and "nothing to plot" in content["text"]
    assert len(model.seen) == 1 and trace["charts"] == []


async def test_a_refused_query_is_observed_and_the_model_answers():
    model = Model({"action": "execute_sql", "sql": SQL},
                  {"action": "final_answer", "content": "I could not read that data."})
    executions = Executions()
    assert await orchestrator(executions, Analytics(None), model).run(job(mode="analyze")) == Outcome.SAVED
    assert "relation is not allowed" in model.seen[1][-1]["content"]
    assert executions.completed[0][0]["text"].startswith("I could not read that data.")


async def test_revoked_access_fails_before_any_model_call():
    executions, model = Executions(), Model()
    outcome = await orchestrator(executions, Analytics([]), model, Authorizer(readable=())).run(job())
    assert outcome == Outcome.SAVED and model.seen == []
    assert executions.failed == ["You no longer have access to batch-0419."]


async def test_history_is_filtered_by_access_then_by_selection():
    turns = [Turn("analyze", ["batch-0421"], "revoked", "completed", "x"),
             Turn("analyze", ["batch-0420"], "other batch", "completed", "y"),
             Turn("analyze", ["batch-0419"], "same batch", "completed", "z")]
    executions = Executions(turns)
    model = Model({"action": "final_answer", "content": "ok"})
    await orchestrator(executions, Analytics([]), model, prompt_history_turns=2).run(job(mode="analyze"))
    context = model.seen[0][1]["content"]
    assert executions.history_limits == [4]
    assert "same batch" in context and "other batch" not in context and "revoked" not in context


async def test_an_unavailable_database_while_saving_is_retried_then_unsaved():
    analytics = Analytics([["batch-0419", 0, 12.0]])
    retried = Executions(fail_writes=1)
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    assert await orchestrator(retried, analytics, model).run(job()) == Outcome.SAVED
    down = Executions(fail_writes=99)
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    assert await orchestrator(down, analytics, model, persist_attempts=3).run(job()) == Outcome.UNSAVED
    assert down.fail_writes == 96  # three attempts, inference not repeated


async def test_a_chart_discloses_gaps_in_analyses_the_request_named():
    executions = Executions()
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    request = "Plot mean latency by iteration next to analysis_b"
    await orchestrator(executions, Analytics([["batch-0419", 0, 12.0]]), model).run(
        job(request=request, batches=("batch-0419", "batch-0420")))
    note = executions.completed[0][0]["artifacts"][0]["note"]
    assert note.endswith("analysis_b is missing for batch-0420.")  # analysis_a is complete; not mentioned
    assert "analysis_a is" not in note


async def test_a_corrected_figure_reuses_the_result_without_spending_a_query():
    executions = Executions()
    analytics = Analytics([["batch-0419", 0, 12.0]])
    bad = {"data": [{"type": "bar", "x": "$iteration", "y": "$nope"}]}
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": bad},
                  {"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    assert await orchestrator(executions, analytics, model, sql_budget={"normal": 0, "graph": 1, "analyze": 8}).run(
        job()) == Outcome.SAVED
    assert len(analytics.queries) == 1 and executions.completed[0][0]["artifacts"]


async def test_a_first_row_over_the_byte_limit_is_not_answered_as_no_rows():
    executions = Executions()
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE},
                  {"action": "final_answer", "content": "The rows are too wide to read; I aggregated nothing."})
    assert await orchestrator(executions, Analytics([], truncated=True), model).run(job()) == Outcome.SAVED
    observed = model.seen[1][-1]["content"]
    assert "first row" in observed  # the model is told why, and can narrow the query
    text = executions.completed[0][0]["text"]
    assert "No rows matched" not in text and "nothing to plot" not in text


async def test_a_final_answer_never_calls_an_oversized_result_empty():
    executions = Executions()
    artifact = {"type": "plotly", "result_id": "r1", "figure": FIGURE}
    model = Model({"action": "execute_sql", "sql": SQL},
                  {"action": "final_answer", "content": "See the chart.", "artifacts": [artifact]},
                  {"action": "final_answer", "content": "The result is too wide to chart."})
    await orchestrator(executions, Analytics([], truncated=True), model).run(job(mode="graph"))
    assert "first row" in model.seen[2][-1]["content"]  # rejected with the reason, not omitted as empty
    text = executions.completed[0][0]["text"]
    assert "returned no rows" not in text and text.startswith("The result is too wide to chart.")
