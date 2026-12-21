"""The investigation loop alone: an in-memory model and in-memory analytics.
No FastAPI, PostgreSQL, RabbitMQ, Celery or worker."""

import json
import subprocess
import sys
import time

import pytest

from assistant.application.investigate import INCOMPLETE, investigate
from assistant.domain import Failed, Limits, ProviderError, Stopped, Turn
from tests.fakes import Analytics, Model, scope

SQL = "SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a GROUP BY 1, 2"
FIGURE = {"data": [{"type": "bar", "x": "$iteration", "y": "$mean_ms", "group": "$batch_id"}]}
ROWS = [["batch-0419", 0, 12.0], ["batch-0419", 1, 15.0], ["batch-0419", 2, 48.0],
        ["batch-0420", 0, 10.0], ["batch-0420", 1, 13.0], ["batch-0420", 2, 15.0]]


def ask(model, analytics, mode="graph", question="Plot mean latency by iteration", batches=("batch-0419",),
        history=(), checkpoint=lambda: None, **limits):
    return investigate(question, mode, list(history), scope(*batches), complete=model, analytics=analytics,
                       limits=Limits(**limits), checkpoint=checkpoint)


def test_normal_mode_answers_without_data():
    model = Model({"action": "final_answer", "content": "p95 is the 95th percentile."})
    analytics = Analytics(ROWS)
    reply = ask(model, analytics, mode="normal", question="What is p95?")
    assert reply.content == {"text": "p95 is the 95th percentile.", "artifacts": []}
    context = json.loads(model.seen[0][1]["content"].split("\n", 1)[1])
    assert context["relations"] == [] and context["allowed_actions"] == ["final_answer"]
    assert analytics.queries == []


def test_normal_mode_cannot_query_or_attach_figures():
    model = Model({"action": "execute_sql", "sql": SQL}, {"action": "final_answer", "content": "Fine."})
    reply = ask(model, Analytics(ROWS), mode="normal")
    assert "execute_sql is not allowed" in model.seen[1][-2]["content"]  # then the reserved summary call
    assert reply.content["text"] == f"Fine.\n\n{INCOMPLETE}"


def test_a_graph_request_completes_with_a_chart_and_a_trace():
    analytics = Analytics(ROWS[:3])
    reply = ask(Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE}), analytics)
    chart, = reply.content["artifacts"]
    assert chart["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0] and chart["batch_ids"] == ["batch-0419"]
    assert reply.trace["queries"] == [{"result_id": "r1", "sql": SQL}]
    assert reply.trace["charts"][0]["sql"] == SQL and reply.trace["charts"][0]["figure"]["data"] == FIGURE["data"]
    assert analytics.timeouts == [10]  # query_timeout_s


def test_a_follow_up_sees_the_previous_chart_and_requeries():
    first = ask(Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE}), Analytics(ROWS[:3]))
    history = [Turn("graph", ["batch-0419"], "Plot mean latency by iteration", "completed",
                    first.content["text"], first.trace["charts"])]
    narrowed = SQL.replace("GROUP BY", "WHERE iteration <> 2 GROUP BY")
    model = Model({"action": "query_and_plot", "sql": narrowed, "figure": FIGURE})
    reply = ask(model, Analytics(ROWS[:2]), question="Exclude iteration 2", history=history)
    context = json.loads(model.seen[0][1]["content"].split("\n", 1)[1])
    assert context["history"][0]["charts"][0]["sql"] == SQL  # the SQL behind the chart, not its arrays
    assert context["history"][0]["charts"][0]["figure"]["data"][0]["y"] == "$mean_ms"
    assert reply.content["artifacts"][0]["figure"]["data"][0]["x"] == [0, 1]


def test_multi_step_analyze_queries_then_answers_with_coverage():
    artifact = {"type": "plotly", "result_id": "r1", "figure": FIGURE}
    model = Model({"action": "execute_sql", "sql": SQL},
                  {"action": "execute_sql", "sql": "SELECT count(*) AS n FROM analysis_b"},
                  {"action": "final_answer", "content": "Iteration 2 changed most.", "artifacts": [artifact]})
    analytics = Analytics(ROWS)
    reply = ask(model, analytics, mode="analyze", question="What changed?", batches=("batch-0419", "batch-0420"))
    assert len(analytics.queries) == 2
    observation = json.loads(model.seen[1][-1]["content"].split("\n", 1)[1])
    assert observation["result_id"] == "r1" and observation["row_count"] == 6
    assert reply.content["text"].startswith("Iteration 2 changed most.")
    assert reply.content["text"].endswith("Coverage: analysis_b is missing for batch-0420.")
    assert len(reply.content["artifacts"]) == 1 and len(reply.trace["queries"]) == 2


def test_clarification_returns_options():
    model = Model({"action": "final_answer", "content": "Which graph?", "options": ["Latency", "Loss"]})
    reply = ask(model, Analytics(ROWS), question="Make a graph")
    assert reply.content == {"text": "Which graph?", "artifacts": [], "options": ["Latency", "Loss"]}


def test_malformed_output_is_repaired_then_fails():
    model = Model("```json\n{}\n```", {"action": "final_answer", "content": "ok"})
    assert ask(model, Analytics(ROWS), mode="analyze").content["text"] == "ok"
    assert model.seen[1][-1]["content"].startswith("SERVICE: invalid response")
    always = Model("Sure!", "Sure!", "Sure!")
    with pytest.raises(Failed, match="The model returned an invalid response."):
        ask(always, Analytics(ROWS), mode="analyze")


def test_repeated_sql_and_exhausted_budgets_end_with_a_disclosed_summary():
    repeat = {"action": "execute_sql", "sql": SQL}
    model = Model(repeat, repeat, repeat, {"action": "final_answer", "content": "Partial evidence only."})
    reply = ask(model, Analytics(ROWS), mode="analyze")
    assert "already ran as r1" in model.seen[2][-1]["content"]
    assert reply.content["text"] == f"Partial evidence only.\n\n{INCOMPLETE}"
    budget = Model(*[{"action": "execute_sql", "sql": f"{SQL} HAVING count(*) > {i}"} for i in range(3)],
                   {"action": "final_answer", "content": "Summary."})
    analytics = Analytics(ROWS)
    reply = ask(budget, analytics, mode="analyze", model_call_budget={"normal": 2, "graph": 4, "analyze": 4})
    assert len(analytics.queries) == 3 and reply.content["text"].endswith(INCOMPLETE)


def test_an_empty_result_is_answered_without_another_model_call():
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    reply = ask(model, Analytics([]))
    assert reply.content["artifacts"] == [] and "nothing to plot" in reply.content["text"]
    assert len(model.seen) == 1 and reply.trace["charts"] == []


def test_a_refused_query_is_observed_and_the_model_answers():
    model = Model({"action": "execute_sql", "sql": SQL},
                  {"action": "final_answer", "content": "I could not read that data."})
    reply = ask(model, Analytics(None), mode="analyze")
    assert "relation is not allowed" in model.seen[1][-1]["content"]
    assert reply.content["text"].startswith("I could not read that data.")


def test_sql_outside_the_scope_never_reaches_the_analytics():
    model = Model({"action": "execute_sql", "sql": "SELECT * FROM etl.analysis_a"},
                  {"action": "execute_sql", "sql": "DELETE FROM analysis_a"},
                  {"action": "final_answer", "content": "Refused."})
    analytics = Analytics(ROWS)
    ask(model, analytics, mode="analyze")
    assert analytics.queries == []


def test_a_chart_discloses_gaps_in_analyses_the_request_named():
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    reply = ask(model, Analytics(ROWS[:1]), question="Plot mean latency by iteration next to analysis_b",
                batches=("batch-0419", "batch-0420"))
    note = reply.content["artifacts"][0]["note"]
    assert note.endswith("analysis_b is missing for batch-0420.") and "analysis_a is" not in note


def test_a_corrected_figure_reuses_the_result_without_spending_a_query():
    bad = {"data": [{"type": "bar", "x": "$iteration", "y": "$nope"}]}
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": bad},
                  {"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    analytics = Analytics(ROWS[:1])
    reply = ask(model, analytics, sql_budget={"normal": 0, "graph": 1, "analyze": 8})
    assert len(analytics.queries) == 1 and reply.content["artifacts"]


def test_unknown_result_ids_are_rejected_with_the_known_ones():
    foreign = {"type": "plotly", "result_id": "r9", "figure": FIGURE}
    model = Model({"action": "final_answer", "content": "See.", "artifacts": [foreign]},
                  {"action": "query_and_plot", "sql": SQL, "figure": FIGURE})
    reply = ask(model, Analytics(ROWS[:1]))
    assert "Unknown result r9. Results from this reply: none." in model.seen[1][-1]["content"]
    assert reply.content["artifacts"]


def test_oversized_charts_are_refused_with_feedback():
    raw = {"data": [{"type": "scatter", "mode": "markers", "x": "$iteration", "y": "$mean_ms"}]}
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": raw},
                  {"action": "final_answer", "content": "Too many points; aggregate first."})
    ask(model, Analytics(ROWS), chart_max_points=5)
    assert "the limit is 5" in model.seen[1][-1]["content"]


def test_a_truncated_result_is_never_called_empty():
    model = Model({"action": "query_and_plot", "sql": SQL, "figure": FIGURE},
                  {"action": "final_answer", "content": "The rows are too wide to read."})
    reply = ask(model, Analytics([], truncated=True))
    assert "first row" in model.seen[1][-1]["content"]
    assert "No rows matched" not in reply.content["text"] and "nothing to plot" not in reply.content["text"]
    artifact = {"type": "plotly", "result_id": "r1", "figure": FIGURE}
    model = Model({"action": "execute_sql", "sql": SQL},
                  {"action": "final_answer", "content": "See the chart.", "artifacts": [artifact]},
                  {"action": "final_answer", "content": "The result is too wide to chart."})
    reply = ask(model, Analytics([], truncated=True))
    assert "first row" in model.seen[2][-1]["content"]
    assert "returned no rows" not in reply.content["text"]


def test_duplicate_column_names_are_rejected():
    model = Model({"action": "execute_sql", "sql": SQL}, {"action": "final_answer", "content": "ok"})
    ask(model, Analytics([[1, 2]], columns=("n", "n"), types=("int8", "int8")), mode="analyze")
    assert "distinct name" in model.seen[1][-1]["content"]


def test_checkpoint_runs_before_every_model_call_and_query_and_can_stop_the_run():
    calls = []
    model = Model({"action": "execute_sql", "sql": SQL}, {"action": "final_answer", "content": "ok"})
    ask(model, Analytics(ROWS), mode="analyze", checkpoint=lambda: calls.append(len(model.seen)))
    assert calls == [0, 1, 1]  # before call 1, before the query, before call 2

    def stop():
        raise Stopped

    model = Model({"action": "execute_sql", "sql": SQL})
    with pytest.raises(Stopped):
        ask(model, Analytics(ROWS), mode="analyze", checkpoint=stop)
    assert model.seen == []


def test_model_failures_and_the_deadline_end_as_failed():
    def down(messages, timeout_s):
        raise ProviderError("The model could not be reached")

    with pytest.raises(Failed, match="could not be reached"):
        ask(down, Analytics(ROWS))
    with pytest.raises(Failed, match="Timed out"):
        ask(Model(), Analytics(ROWS), execution_deadline_s=0)


def test_limits_reject_a_lease_shorter_than_one_step_plus_the_save():
    assert Limits().lease_s > Limits().model_timeout_s + Limits().persist_window_s
    with pytest.raises(ValueError, match="lease_s"):
        Limits(lease_s=60)
    with pytest.raises(ValueError, match="lease_s"):
        Limits(model_timeout_s=110)


def test_the_core_imports_without_infrastructure():
    code = ("import sys, assistant.application.investigate, assistant.application.conversations, "
            "assistant.application.process_execution; "
            "loaded = {m.split('.')[0] for m in sys.modules}; "
            "print(sorted(loaded & {'sqlalchemy', 'psycopg', 'celery', 'kombu', 'aio_pika', 'httpx', "
            "'fastapi', 'scoped_sql', 'dev', 'app'}))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"


def test_a_model_call_cut_short_by_the_deadline_reports_the_deadline():
    def times_out(messages, timeout_s):
        time.sleep(timeout_s)
        raise ProviderError("The model did not answer in time")

    with pytest.raises(Failed, match="Timed out after 1 s"):
        ask(times_out, Analytics(ROWS), execution_deadline_s=1)
