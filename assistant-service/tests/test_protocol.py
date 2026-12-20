"""Model protocol v2 and the configured limits."""

import json

import pytest
from pydantic import ValidationError

from app.application.protocol import ALLOWED_ACTIONS, ExecuteSql, FinalAnswer, QueryAndPlot, parse_action
from app.config import Settings

SQL = "SELECT iteration, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration ORDER BY iteration"
FIGURE = {"data": [{"type": "bar", "x": "$iteration", "y": "$mean_ms"}], "layout": {"title": {"text": "Mean latency (ms)"}}}

# The examples in LLM_PROTOCOL.md.
VALID = [
    ({"action": "execute_sql", "sql": SQL}, ExecuteSql),
    ({"action": "query_and_plot", "sql": SQL, "figure": FIGURE}, QueryAndPlot),
    ({"action": "final_answer", "content": "Iteration 2 had the highest mean latency at 48 ms.",
      "artifacts": [{"type": "plotly", "result_id": "r1", "figure": FIGURE}]}, FinalAnswer),
    ({"action": "final_answer", "content": "Which latency measure should I plot?",
      "options": ["Processing", "End-to-end"]}, FinalAnswer),
]


@pytest.mark.parametrize("action,model", VALID, ids=lambda v: v.get("action") if isinstance(v, dict) else "")
def test_documented_actions_parse(action, model):
    assert isinstance(parse_action(json.dumps(action)), model)


INVALID = [
    '{"action":"clarification","content":"Which one?","options":["A","B"]}',  # removed in v2
    '{"action":"execute_sql","sql":"SELECT 1","explanation":"extra field"}',
    '{"action":"execute_sql","sql":""}',
    '{"action":"final_answer","content":"x","options":[]}',
    '```json\n{"action":"execute_sql","sql":"SELECT 1"}\n```',
    'Sure! {"action":"execute_sql","sql":"SELECT 1"}',
    '{"action":"execute_sql","sql":"SELECT 1"}{"action":"execute_sql","sql":"SELECT 2"}',
    '{"action":"execute_sql","sql":"SELECT 1"',
    '[{"action":"execute_sql","sql":"SELECT 1"}]',
]


@pytest.mark.parametrize("text", INVALID)
def test_format_errors_are_rejected(text):
    with pytest.raises(ValidationError):
        parse_action(text)


def test_mode_policy_matches_the_protocol():
    assert ALLOWED_ACTIONS == {
        "normal": {"final_answer"},
        "graph": {"execute_sql", "query_and_plot", "final_answer"},
        "analyze": {"execute_sql", "final_answer"},
    }


def test_default_limits():
    s = Settings()
    assert s.sql_budget == {"normal": 0, "graph": 2, "analyze": 8}
    assert s.model_call_budget == {"normal": 2, "graph": 4, "analyze": 12}
    assert (s.query_timeout_ms, s.query_max_rows, s.query_max_bytes) == (10_000, 10_000, 1_048_576)
    assert (s.preview_max_rows, s.preview_max_bytes) == (50, 8_192)
    assert (s.chart_max_points, s.chart_max_bytes) == (5_000, 524_288)
    assert (s.execution_deadline_s, s.max_format_repairs, s.max_concurrent_executions) == (120, 2, 4)
    assert len(s.synthetic_users) == 2


def test_limits_are_configurable_from_the_environment(monkeypatch):
    monkeypatch.setenv("ASSISTANT_QUERY_TIMEOUT_MS", "5000")
    monkeypatch.setenv("ASSISTANT_SQL_BUDGET", '{"normal":0,"graph":1,"analyze":4}')
    s = Settings()
    assert s.query_timeout_ms == 5000
    assert s.sql_budget["analyze"] == 4


# ── Execution messages and retry arithmetic ──

MALFORMED = [b"null", b"5", b"[]", b'"x"', b"{}", b'{"execution_id": null}', b'{"execution_id": 5}',
             b'{"execution_id": ["a"]}', b'{"execution_id": "not-a-uuid"}', b"not json"]


@pytest.mark.parametrize("body", MALFORMED)
def test_malformed_execution_messages_raise_value_error(body):
    from app.infra.broker import parse_execution

    with pytest.raises(ValueError):
        parse_execution(body)


def test_valid_execution_message():
    from app.infra.broker import parse_execution

    assert parse_execution(b'{"execution_id": "6F9619FF-8B86-D011-B42D-00CF4FC964FF"}') == \
        "6f9619ff-8b86-d011-b42d-00cf4fc964ff"


def test_backoff_never_overflows():
    from app.config import backoff

    assert backoff(0, 0.5, 30) == 0.5 and backoff(3, 0.5, 30) == 4
    assert backoff(10_000, 0.5, 30) == 30  # the exponent is bounded before multiplying


def test_python_m_app_worker_loads_the_worker_once(monkeypatch):
    """`python -m app.worker` must not execute the Worker module a second time as __main__."""
    import asyncio
    import runpy

    import app.bootstrap
    import app.worker

    started = []
    monkeypatch.setattr(asyncio, "run", lambda coro: (started.append(coro.__qualname__), coro.close()))
    entry = runpy.run_module("app.worker", run_name="__main__")
    assert started == ["_main"]
    assert "Worker" not in entry  # the entry point defines nothing of its own to duplicate
    assert app.bootstrap.Worker is app.worker.Worker
