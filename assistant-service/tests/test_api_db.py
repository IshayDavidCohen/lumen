"""End to end through HTTP: dev API -> assistant -> synthetic outbox -> delivery
-> process_execution -> scripted model -> guard -> scoped_sql -> PostgreSQL.
Every response body is validated against openapi.yaml. Delivery is in-process
(tests/stack.py); the same path through real Celery and RabbitMQ is in
test_celery_stack.py.
"""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg.conninfo import make_conninfo

from assistant.application.investigate import INCOMPLETE
from assistant.presentation.routes import UNAVAILABLE
from tests.conftest import needs_db
from tests.stack import USER1, USER2, local

pytestmark = needs_db


@pytest.fixture
def api(dsns):
    with local(dsns) as a:
        yield a


# ── The demonstration (PRODUCT.md) ──

def test_graph_then_exclude_iteration_2(api):
    cid = api.conversation()
    assert (api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
    first = api.last_reply(cid)
    assert first["content"]["text"] == ""  # decision 4: the chart note carries the explanation
    [chart] = first["content"]["artifacts"]
    assert chart["figure"]["data"] == [{"type": "bar", "name": "batch-0419", "x": [0, 1, 2], "y": [12.0, 15.0, 48.0]}]
    assert chart["batch_ids"] == ["batch-0419"]
    assert chart["note"] == "avg(latency_ms) per batch_id, iteration from analysis_a."

    assert (api.ask(cid, "Exclude iteration 2"))["status"] == "completed"
    session = api.session(cid)
    assert session["conversation"]["title"] == "Plot mean latency by iteration"
    second = session["messages"][-1]["content"]["artifacts"][0]
    assert second["figure"]["data"][0]["x"] == [0, 1] and second["figure"]["data"][0]["y"] == [12.0, 15.0]
    assert second["note"].endswith("Filter: iteration NOT IN (2).")
    assert session["messages"][1]["content"]["artifacts"][0] == chart  # the first chart is a snapshot


def test_analyze_two_batches_finds_the_33_ms_change(api):
    cid = api.conversation()
    api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
    reply = api.last_reply(cid)
    text = reply["content"]["text"]
    assert "batch-0420 changed most at iteration 2: 48 ms to 15 ms, a 33 ms difference" in text
    assert text.endswith("does not establish a cause.")  # analysis_b was not part of it: no coverage note
    traces = reply["content"]["artifacts"][0]["figure"]["data"]
    assert [(t["name"], t["y"]) for t in traces] == [("batch-0419", [12.0, 15.0, 48.0]), ("batch-0420", [10.0, 13.0, 15.0])]
    assert "999" not in str(reply)


def test_coverage_discloses_a_requested_analysis_that_is_unavailable(api):
    cid = api.conversation()
    api.ask(cid, "What changed in latency and in analysis_b?", mode="analyze",
                  batches=("batch-0419", "batch-0420"))
    text = (api.last_reply(cid))["content"]["text"]
    assert text.endswith("Coverage: analysis_b is missing for batch-0420.")


def test_coverage_discloses_a_queried_analysis_that_is_pending(api):
    cid = api.conversation()
    api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0422"))
    text = (api.last_reply(cid))["content"]["text"]
    assert "Coverage: analysis_a is pending for batch-0422." in text
    assert "analysis_b" not in text


def test_graph_comparison_is_one_chart_with_a_trace_per_batch(api):
    cid = api.conversation()
    api.ask(cid, "Plot mean latency by iteration", batches=("batch-0419", "batch-0420"))
    chart = (api.last_reply(cid))["content"]["artifacts"][0]
    assert [t["name"] for t in chart["figure"]["data"]] == ["batch-0419", "batch-0420"]
    assert chart["figure"]["layout"]["barmode"] == "group"
    assert chart["batch_ids"] == ["batch-0419", "batch-0420"]
    assert "Coverage" not in chart["note"]  # analysis_b was not read


def test_clarification_normal_mode_and_missing_data(api):
    cid = api.conversation()
    api.ask(cid, "Show me something")
    assert (api.last_reply(cid))["content"]["options"][0] == "Plot mean latency by iteration"
    api.ask(cid, "Explain what p95 means", mode="normal", batches=())
    assert "95th percentile" in (api.last_reply(cid))["content"]["text"]
    api.ask(cid, "Plot mean latency by iteration", batches=("batch-0422",))  # analysis_a pending
    assert "no latency measurements" in (api.last_reply(cid))["content"]["text"]


# ── Empty results (deterministic explanation, session stays readable) ──

@pytest.mark.parametrize("mode", ["graph", "analyze"])
def test_empty_result_keeps_session_readable(api, mode):
    cid = api.conversation()
    api.ask(cid, "Plot mean latency by iteration")
    original = api.last_reply(cid)
    result = api.ask(cid, "Show latency excluding iterations 0, 1 and 2", mode=mode)
    assert result["status"] == "completed"
    session = api.session(cid)
    assert session["messages"][1] == original
    content = session["messages"][-1]["content"]
    assert "no rows" in content["text"].lower() and content["artifacts"] == []
    assert (api.ask(cid, "Plot mean latency"))["status"] == "completed"
    assert len((api.session(cid))["messages"]) == 6


def test_rows_over_the_preview_byte_limit_still_chart_and_analyze(dsns):
    with local(dsns, preview_max_bytes=10) as api:  # the model sees no rows, row_count 6
        cid = api.conversation()
        api.ask(cid, "Plot mean latency by iteration")
        assert (api.last_reply(cid))["content"]["artifacts"][0]["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]
        api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        reply = (api.last_reply(cid))["content"]
        assert "no rows" not in reply["text"].lower() and len(reply["artifacts"]) == 1


def test_a_first_row_over_the_query_byte_limit_is_never_reported_as_no_rows(dsns):
    with local(dsns, query_max_bytes=10) as api:  # every row is longer than 10 bytes
        cid = api.conversation()
        assert (api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
        graph = (api.last_reply(cid))["content"]
        api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        analyze = (api.last_reply(cid))["content"]
        for reply in (graph, analyze):
            text = reply["text"].lower()
            assert "no rows" not in text and "nothing to plot" not in text and "none rows" not in text
            assert "first row" in text and reply["artifacts"] == []


def test_a_partial_result_too_large_to_preview_is_not_blamed_on_the_first_row(dsns):
    with local(dsns, query_max_rows=2, preview_max_bytes=10) as api:  # partial, and no row previews
        cid = api.conversation()
        api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        text = (api.last_reply(cid))["content"]["text"].lower()
        assert "no rows" not in text and "none rows" not in text and "first row" not in text
        assert "first 0 of at least 2 rows" in text


def test_only_charts_actually_shown_enter_the_trace(api, admin):
    cid = api.conversation()
    result = api.ask(cid, "What changed? #mixed", mode="analyze", batches=("batch-0419", "batch-0420"))
    assert result["status"] == "completed"
    assert len((api.last_reply(cid))["content"]["artifacts"]) == 1
    [(trace,)] = admin.execute("SELECT trace FROM assistant.messages WHERE execution_id = %s AND role = 'assistant'",
                               (result["execution_id"],)).fetchall()
    assert len(trace["charts"]) == 1  # the rejected answer's valid chart was not kept twice


def test_an_unavailable_database_is_a_503_not_a_500(dsns, admin):
    admin.execute("DROP ROLE IF EXISTS assistant_api_test")
    admin.execute("CREATE ROLE assistant_api_test LOGIN PASSWORD 'api-test' IN ROLE assistant_app")
    url = make_conninfo(dsns.app, user="assistant_api_test", password="api-test", connect_timeout=2)
    try:
        with local(dsns, app_url=url, engine_kw={"pool_timeout": 0.5, "pool_pre_ping": True}) as api:
            cid = api.conversation()
            admin.execute("ALTER ROLE assistant_api_test NOLOGIN")
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'assistant_api_test'")
            for response in (api.call("GET", "/assistant/conversations", None),
                             api.call("GET", f"/assistant/conversations/{cid}", None),
                             api.submit(cid, "Plot mean latency by iteration"),
                             api.call("POST", "/assistant/conversations", None, json={})):
                assert response.status_code == 503, response.text
                assert response.json() == {"code": "SERVER_ERROR", "message": UNAVAILABLE}
            admin.execute("ALTER ROLE assistant_api_test LOGIN")
            assert api.call("GET", "/assistant/conversations", None).status_code == 200  # reconnects on demand
            assert api.ask(cid, "Plot mean latency by iteration")["status"] == "completed"
    finally:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'assistant_api_test'")
        admin.execute("DROP ROLE IF EXISTS assistant_api_test")


# ── Connection use: one connection at a time (one-slot pool) ──

ONE_SLOT = {"engine_kw": {"pool_size": 1, "max_overflow": 0, "pool_timeout": 2}}


def test_submit_and_run_with_one_app_connection(dsns):
    with local(dsns, **ONE_SLOT) as api:
        cid = api.conversation()
        assert api.ask(cid, "Plot mean latency by iteration")["status"] == "completed"
        assert api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))["status"] \
            == "completed"
        forbidden = api.submit(cid, "Plot latency", batches=("batch-0421",))
        assert forbidden.status_code == 403
        unknown = api.submit(cid, "Plot latency", batches=("batch-9999",))
        assert unknown.status_code == 404
        other = api.submit(cid, "Plot latency", user=USER2)
        assert other.status_code == 404  # ownership still first


def test_identical_concurrent_submissions_make_one_execution_and_one_event(dsns, admin):
    with local(dsns, engine_kw={"pool_size": 2, "max_overflow": 0, "pool_timeout": 5}) as api:
        cid = api.conversation()
        key = str(uuid.uuid4())
        with ThreadPoolExecutor(6) as pool:
            replies = list(pool.map(lambda _: api.submit(cid, "Plot mean latency by iteration", key=key), range(6)))
        assert {r.status_code for r in replies} == {202}
        assert len({r.json()["execution_id"] for r in replies}) == 1
        assert admin.execute("SELECT count(*) FROM synthetic_outbox.events").fetchone() == (1,)


def test_concurrent_submissions_beyond_the_pool_size_do_not_starve(dsns):
    with local(dsns, engine_kw={"pool_size": 2, "max_overflow": 0, "pool_timeout": 5}) as api:
        cids = [api.conversation() for _ in range(6)]
        with ThreadPoolExecutor(6) as pool:
            replies = list(pool.map(lambda c: api.submit(c, "Plot mean latency by iteration"), cids))
        assert [r.status_code for r in replies] == [202] * 6
        api.deliver()
        for r in replies:
            assert api.wait(r.json()["execution_id"])["status"] == "completed"


# ── Contract behavior ──

def test_idempotency_key(api):
    cid = api.conversation()
    key = str(uuid.uuid4())
    first = api.submit(cid, "Plot mean latency by iteration", key=key)
    again = api.submit(cid, "Plot mean latency by iteration", key=key)
    assert first.status_code == again.status_code == 202
    assert again.json()["execution_id"] == first.json()["execution_id"]
    conflicting = api.submit(cid, "Plot something else", key=key)
    assert conflicting.status_code == 422
    api.deliver()
    api.wait(first.json()["execution_id"])
    assert len((api.session(cid))["messages"]) == 2


def test_one_active_reply_cancel_and_delete(dsns):
    with local(dsns, model_timeout_s=2) as api:
        cid = api.conversation()
        eid = api.submit(cid, "Plot latency #slow").json()["execution_id"]
        assert api.submit(cid, "Another").status_code == 409
        assert api.call("DELETE", f"/assistant/conversations/{cid}", None).status_code == 409
        api.deliver_in_background()
        api.wait(eid, until={"running"})  # waiting on the model
        for _ in range(2):  # safe to repeat
            assert api.cancel(eid) == {"execution_id": eid, "status": "cancelled"}
        api.join()  # the model call times out; the run stops at its checkpoint
        reply = api.last_reply(cid)
        assert reply["execution"]["status"] == "cancelled" and reply["content"] == {"text": "", "artifacts": []}
        assert api.call("DELETE", f"/assistant/conversations/{cid}", None).status_code == 204
        assert api.call("GET", f"/assistant/conversations/{cid}", None).status_code == 404


def test_cancel_during_sql_stops_at_the_query_limit_and_writes_nothing(dsns, admin):
    with local(dsns, query_timeout_s=1) as api:
        cid = api.conversation()
        eid = api.submit(cid, "#sql-slow", mode="analyze").json()["execution_id"]
        api.deliver_in_background()
        for _ in range(50):
            if admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' "
                             "AND state = 'active'").fetchone() == (1,):
                break
            time.sleep(0.1)
        else:
            pytest.fail("query never started")
        api.cancel(eid)
        api.join()  # the query ends at its statement timeout; the next checkpoint stops the run
        assert len(api.model.prompts) == 1  # no model call after the cancellation
        assert admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' "
                             "AND state = 'active'").fetchone() == (0,)
        assert admin.execute("SELECT count(*) FROM assistant_scope.grants").fetchone() == (0,)
        assert api.execution(eid)["status"] == "cancelled"


def test_cancel_after_completion_keeps_the_result(api):
    cid = api.conversation()
    done = api.ask(cid, "Plot mean latency by iteration")
    r = api.call("POST", f"/assistant/executions/{done['execution_id']}/cancel", "Execution")
    assert r.json()["status"] == "completed"


def test_deadline(dsns):
    with local(dsns, execution_deadline_s=1) as api:
        cid = api.conversation()
        result = api.ask(cid, "#slow")
        assert result["status"] == "failed" and result["error"].startswith("Timed out after 1 s")


# ── Authorization and isolation ──

def test_other_users_cannot_see_or_touch_a_conversation(api):
    cid = api.conversation()
    eid = (api.submit(cid, "Plot mean latency by iteration")).json()["execution_id"]
    for method, path in [("GET", f"/assistant/conversations/{cid}"),
                         ("PATCH", f"/assistant/conversations/{cid}"),
                         ("DELETE", f"/assistant/conversations/{cid}"),
                         ("GET", f"/assistant/executions/{eid}"),
                         ("POST", f"/assistant/executions/{eid}/cancel")]:
        kw = {"json": {"title": "x"}} if method == "PATCH" else {}
        assert (api.call(method, path, None, USER2, **kw)).status_code == 404, path
    assert (api.submit(cid, "hi", user=USER2)).status_code == 404
    history = (api.call("GET", "/assistant/conversations", "History", USER2)).json()
    assert cid not in [c["id"] for c in history]
    api.deliver()
    api.wait(eid)


def test_batch_authorization_at_submission(api):
    cid = api.conversation()
    forbidden = api.submit(cid, "Plot latency", batches=("batch-0421",))
    assert forbidden.status_code == 403 and "batch-0421" in forbidden.json()["message"]
    unknown = api.submit(cid, "Plot latency", batches=("batch-9999",))
    assert unknown.status_code == 404


def test_concurrent_users_get_only_their_own_numbers(api):
    from assistant import bootstrap

    mine, theirs = api.conversation(USER1), api.conversation(USER2)
    a = api.submit(mine, "What changed?", mode="analyze", batches=("batch-0419",), user=USER1).json()
    b = api.submit(theirs, "What changed?", mode="analyze", batches=("batch-0421",), user=USER2).json()
    api.pending()  # delivered by hand, concurrently
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(bootstrap.container.process_execution.execute,
                                 [a["execution_id"], b["execution_id"]]))
    assert outcomes == ["completed", "completed"]
    my_text = api.last_reply(mine)["content"]["text"]
    their_text = api.last_reply(theirs, USER2)["content"]["text"]
    assert "48 ms" in my_text and "999" not in my_text
    assert "999 ms" in their_text and "48" not in their_text


def test_revoked_access_hides_the_whole_turn(api, admin):
    cid = api.conversation()
    api.ask(cid, "Plot mean latency by iteration")
    api.ask(cid, "Explain what p95 means", mode="normal", batches=())
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    session = api.session(cid)
    assert [m["content"]["text"] for m in session["messages"] if m["role"] == "user"] == ["Explain what p95 means"]
    assert session["conversation"]["title"] == "Untitled conversation"
    history = (api.call("GET", "/assistant/conversations", "History")).json()
    assert history[0]["title"] == "Untitled conversation"
    result = api.ask(cid, "What else?", mode="normal", batches=())
    assert result["status"] == "completed"
    assert (api.submit(cid, "Plot latency", batches=("batch-0419",))).status_code == 403


def test_switching_batches_keeps_the_earlier_turn_out_of_the_model_context(api, admin):
    cid = api.conversation()
    api.ask(cid, "What changed? A-only question", mode="analyze", batches=("batch-0419",))
    api.model.prompts.clear()
    api.ask(cid, "What changed?", mode="analyze", batches=("batch-0420",))
    seen = api.model.prompts
    assert seen and all("A-only question" not in m and "48 ms" not in m for m in seen)
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    session = api.session(cid)  # the B turn could not have used A: it stays visible
    assert [m["batch_ids"] for m in session["messages"]] == [["batch-0420"], ["batch-0420"]]


def test_fully_inaccessible_conversation_is_listed_as_restricted_and_deletable(api, admin):
    cid = api.conversation()
    api.ask(cid, "Plot mean latency by iteration")
    api.call("PATCH", f"/assistant/conversations/{cid}", "Conversation", json={"title": "Latency at iteration 2"})
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    history = (api.call("GET", "/assistant/conversations", "History")).json()
    assert [c["title"] for c in history] == ["Restricted conversation"]  # custom title hidden too
    session = api.session(cid)
    assert session["conversation"]["title"] == "Restricted conversation" and session["messages"] == []
    assert (api.call("DELETE", f"/assistant/conversations/{cid}", None)).status_code == 204


# ── Model failures (LLM_PROTOCOL.md, Failure handling) ──

def test_malformed_json_is_repaired_once(api):
    cid = api.conversation()
    assert (api.ask(cid, "#malformed Plot mean latency by iteration"))["status"] == "completed"
    assert (api.last_reply(cid))["content"]["artifacts"]


def test_malformed_json_after_repairs_fails(api):
    cid = api.conversation()
    result = api.ask(cid, "#malformed-always")
    assert result == {"execution_id": result["execution_id"], "status": "failed",
                      "error": "The model returned an invalid response."}


def test_provider_failure_then_retry_recovers(api):
    cid = api.conversation()
    assert (api.ask(cid, "#fail Plot mean latency by iteration"))["error"].startswith("Simulated model failure")
    assert (api.ask(cid, "#fail Plot mean latency by iteration"))["status"] == "completed"


@pytest.mark.parametrize("request_text", ["#repeat", "#budget"])
def test_stalls_and_exhausted_budgets_end_with_a_disclosed_summary(api, request_text):
    cid = api.conversation()
    assert (api.ask(cid, request_text, mode="analyze"))["status"] == "completed"
    text = (api.last_reply(cid))["content"]["text"]
    assert text.startswith("I ran out of steps") and INCOMPLETE in text


@pytest.mark.parametrize("request_text", ["#literal", "#foreign"])
def test_invalid_figures_get_feedback_and_the_model_corrects_them(api, request_text):
    cid = api.conversation()
    assert (api.ask(cid, request_text + " latency"))["status"] == "completed"
    chart = (api.last_reply(cid))["content"]["artifacts"][0]
    assert chart["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]


def test_oversized_chart_asks_for_aggregation(dsns):
    with local(dsns, chart_max_points=5) as api:
        cid = api.conversation()
        assert (api.ask(cid, "#raw latency"))["status"] == "completed"
        chart = (api.last_reply(cid))["content"]["artifacts"][0]
        assert sum(len(t["x"]) for t in chart["figure"]["data"]) == 3  # aggregated after feedback
