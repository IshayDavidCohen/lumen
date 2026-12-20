"""End to end through HTTP and the distributed path: routes -> store + outbox
-> publisher -> RabbitMQ -> worker -> orchestrator -> scripted model -> guard
-> executor -> PostgreSQL. Every response body is validated against openapi.yaml.
Distribution-specific failure cases are in test_distributed.py.
"""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager

import pytest

from app.application.orchestrator import INCOMPLETE
from tests.conftest import make_settings, needs_stack
from tests.stack import USER1, USER2, stack

pytestmark = needs_stack


@asynccontextmanager
async def running(dsns, **overrides):
    async with stack(dsns, **overrides) as s:
        yield s.api


@pytest.fixture
async def api(dsns):
    async with running(dsns) as a:
        yield a


# ── The demonstration (PRODUCT.md) ──

async def test_graph_then_exclude_iteration_2(api):
    cid = await api.conversation()
    assert (await api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
    first = await api.last_reply(cid)
    assert first["content"]["text"] == ""  # decision 4: the chart note carries the explanation
    [chart] = first["content"]["artifacts"]
    assert chart["figure"]["data"] == [{"type": "bar", "name": "batch-0419", "x": [0, 1, 2], "y": [12.0, 15.0, 48.0]}]
    assert chart["batch_ids"] == ["batch-0419"]
    assert chart["note"] == "avg(latency_ms) per batch_id, iteration from analysis_a."

    assert (await api.ask(cid, "Exclude iteration 2"))["status"] == "completed"
    session = await api.session(cid)
    assert session["conversation"]["title"] == "Plot mean latency by iteration"
    second = session["messages"][-1]["content"]["artifacts"][0]
    assert second["figure"]["data"][0]["x"] == [0, 1] and second["figure"]["data"][0]["y"] == [12.0, 15.0]
    assert second["note"].endswith("Filter: iteration NOT IN (2).")
    assert session["messages"][1]["content"]["artifacts"][0] == chart  # the first chart is a snapshot


async def test_analyze_two_batches_finds_the_33_ms_change(api):
    cid = await api.conversation()
    await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
    reply = await api.last_reply(cid)
    text = reply["content"]["text"]
    assert "batch-0420 changed most at iteration 2: 48 ms to 15 ms, a 33 ms difference" in text
    assert text.endswith("does not establish a cause.")  # analysis_b was not part of it: no coverage note
    traces = reply["content"]["artifacts"][0]["figure"]["data"]
    assert [(t["name"], t["y"]) for t in traces] == [("batch-0419", [12.0, 15.0, 48.0]), ("batch-0420", [10.0, 13.0, 15.0])]
    assert "999" not in str(reply)


async def test_coverage_discloses_a_requested_analysis_that_is_unavailable(api):
    cid = await api.conversation()
    await api.ask(cid, "What changed in latency and in analysis_b?", mode="analyze",
                  batches=("batch-0419", "batch-0420"))
    text = (await api.last_reply(cid))["content"]["text"]
    assert text.endswith("Coverage: analysis_b is missing for batch-0420.")


async def test_coverage_discloses_a_queried_analysis_that_is_pending(api):
    cid = await api.conversation()
    await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0422"))
    text = (await api.last_reply(cid))["content"]["text"]
    assert "Coverage: analysis_a is pending for batch-0422." in text
    assert "analysis_b" not in text


async def test_graph_comparison_is_one_chart_with_a_trace_per_batch(api):
    cid = await api.conversation()
    await api.ask(cid, "Plot mean latency by iteration", batches=("batch-0419", "batch-0420"))
    chart = (await api.last_reply(cid))["content"]["artifacts"][0]
    assert [t["name"] for t in chart["figure"]["data"]] == ["batch-0419", "batch-0420"]
    assert chart["figure"]["layout"]["barmode"] == "group"
    assert chart["batch_ids"] == ["batch-0419", "batch-0420"]
    assert "Coverage" not in chart["note"]  # analysis_b was not read


async def test_clarification_normal_mode_and_missing_data(api):
    cid = await api.conversation()
    await api.ask(cid, "Show me something")
    assert (await api.last_reply(cid))["content"]["options"][0] == "Plot mean latency by iteration"
    await api.ask(cid, "Explain what p95 means", mode="normal", batches=())
    assert "95th percentile" in (await api.last_reply(cid))["content"]["text"]
    await api.ask(cid, "Plot mean latency by iteration", batches=("batch-0422",))  # analysis_a pending
    assert "no latency measurements" in (await api.last_reply(cid))["content"]["text"]


# ── Empty results (deterministic explanation, session stays readable) ──

@pytest.mark.parametrize("mode", ["graph", "analyze"])
async def test_empty_result_keeps_session_readable(api, mode):
    cid = await api.conversation()
    await api.ask(cid, "Plot mean latency by iteration")
    original = await api.last_reply(cid)
    result = await api.ask(cid, "Show latency excluding iterations 0, 1 and 2", mode=mode)
    assert result["status"] == "completed"
    session = await api.session(cid)
    assert session["messages"][1] == original
    content = session["messages"][-1]["content"]
    assert "no rows" in content["text"].lower() and content["artifacts"] == []
    assert (await api.ask(cid, "Plot mean latency"))["status"] == "completed"
    assert len((await api.session(cid))["messages"]) == 6


async def test_rows_over_the_preview_byte_limit_still_chart_and_analyze(dsns):
    async with running(dsns, preview_max_bytes=10) as api:  # the model sees no rows, row_count 6
        cid = await api.conversation()
        await api.ask(cid, "Plot mean latency by iteration")
        assert (await api.last_reply(cid))["content"]["artifacts"][0]["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]
        await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        reply = (await api.last_reply(cid))["content"]
        assert "no rows" not in reply["text"].lower() and len(reply["artifacts"]) == 1


async def test_a_first_row_over_the_query_byte_limit_is_never_reported_as_no_rows(dsns):
    async with running(dsns, query_max_bytes=10) as api:  # every row is longer than 10 bytes
        cid = await api.conversation()
        assert (await api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
        graph = (await api.last_reply(cid))["content"]
        await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        analyze = (await api.last_reply(cid))["content"]
        for reply in (graph, analyze):
            text = reply["text"].lower()
            assert "no rows" not in text and "nothing to plot" not in text and "none rows" not in text
            assert "first row" in text and reply["artifacts"] == []


async def test_a_partial_result_too_large_to_preview_is_not_blamed_on_the_first_row(dsns):
    async with running(dsns, query_max_rows=2, preview_max_bytes=10) as api:  # partial, and no row previews
        cid = await api.conversation()
        await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0419", "batch-0420"))
        text = (await api.last_reply(cid))["content"]["text"].lower()
        assert "no rows" not in text and "none rows" not in text and "first row" not in text
        assert "first 0 of at least 2 rows" in text


async def test_only_charts_actually_shown_enter_the_trace(api, admin):
    cid = await api.conversation()
    result = await api.ask(cid, "What changed? #mixed", mode="analyze", batches=("batch-0419", "batch-0420"))
    assert result["status"] == "completed"
    assert len((await api.last_reply(cid))["content"]["artifacts"]) == 1
    [(trace,)] = admin.execute("SELECT trace FROM assistant.messages WHERE execution_id = %s AND role = 'assistant'",
                               (result["execution_id"],)).fetchall()
    assert len(trace["charts"]) == 1  # the rejected answer's valid chart was not kept twice


async def test_the_api_process_opens_no_reader_broker_or_model(dsns):
    from app.bootstrap import ApiContainer

    settings = make_settings(dsns, worker_database_url=None, reader_database_url=None, owner_database_url=None,
                             rabbitmq_url=None, model_provider="openai", model_url=None)
    container = await ApiContainer.open(settings)  # nothing else is needed, or opened
    try:
        assert container.db.reader is None and set(vars(container)) == {"db", "conversations"}
    finally:
        await container.close()


async def test_an_unavailable_database_is_a_503_not_a_500(dsns, admin):
    import psycopg
    from pydantic import SecretStr

    admin.execute("DROP ROLE IF EXISTS assistant_api_test")
    admin.execute("CREATE ROLE assistant_api_test LOGIN PASSWORD 'api-test' IN ROLE assistant_app")
    url = psycopg.conninfo.make_conninfo(dsns.app, user="assistant_api_test", password="api-test")
    try:
        async with running(dsns, api_database_url=SecretStr(url), pool_timeout_s=0.5) as api:
            cid = await api.conversation()
            admin.execute("ALTER ROLE assistant_api_test NOLOGIN")
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'assistant_api_test'")
            for response in (await api.call("GET", "/assistant/conversations", None),
                             await api.call("GET", f"/assistant/conversations/{cid}", None),
                             await api.submit(cid, "Plot mean latency by iteration"),
                             await api.call("POST", "/assistant/conversations", None, json={})):
                assert response.status_code == 503, response.text
                assert response.json() == {"code": "SERVER_ERROR",
                                           "message": "The assistant database is unavailable. Try again shortly."}
            admin.execute("ALTER ROLE assistant_api_test LOGIN")
            for _ in range(30):  # the pool reconnects in the background
                if (await api.call("GET", "/assistant/conversations", None)).status_code == 200:
                    break
                await asyncio.sleep(0.2)
            assert (await api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
    finally:
        admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'assistant_api_test'")
        admin.execute("DROP ROLE IF EXISTS assistant_api_test")


# ── Connection use: one connection per operation (one-slot pools) ──

ONE_SLOT = {"api_pool_max": 1, "worker_pool_max": 1, "pool_timeout_s": 2}


async def test_submit_and_run_with_one_app_connection_each(dsns):
    async with running(dsns, **ONE_SLOT) as api:
        cid = await api.conversation()
        assert (await api.ask(cid, "Plot mean latency by iteration"))["status"] == "completed"
        forbidden = await api.submit(cid, "Plot latency", batches=("batch-0421",))
        assert forbidden.status_code == 403
        unknown = await api.submit(cid, "Plot latency", batches=("batch-9999",))
        assert unknown.status_code == 404
        other = await api.submit(cid, "Plot latency", user=USER2)
        assert other.status_code == 404  # ownership still first


async def test_identical_concurrent_submissions_make_one_execution_and_one_event(dsns, admin):
    async with running(dsns, api_pool_max=2, pool_timeout_s=2) as api:
        cid = await api.conversation()
        key = str(uuid.uuid4())
        replies = await asyncio.gather(*(api.submit(cid, "Plot mean latency by iteration", key=key) for _ in range(6)))
        assert {r.status_code for r in replies} == {202}
        assert len({r.json()["execution_id"] for r in replies}) == 1
        assert admin.execute("SELECT count(*) FROM synthetic_outbox.events").fetchone() == (1,)
        await api.wait(replies[0].json()["execution_id"])


async def test_concurrent_submissions_beyond_the_pool_size_do_not_starve(dsns):
    async with running(dsns, api_pool_max=2, pool_timeout_s=2) as api:
        cids = [await api.conversation() for _ in range(6)]
        replies = await asyncio.gather(*(api.submit(c, "Plot mean latency by iteration") for c in cids))
        assert [r.status_code for r in replies] == [202] * 6
        for r in replies:
            assert (await api.wait(r.json()["execution_id"], timeout=30))["status"] == "completed"


# ── Contract behavior ──

async def test_idempotency_key(api):
    cid = await api.conversation()
    key = str(uuid.uuid4())
    first = await api.submit(cid, "Plot mean latency by iteration", key=key)
    again = await api.submit(cid, "Plot mean latency by iteration", key=key)
    assert first.status_code == again.status_code == 202
    assert again.json()["execution_id"] == first.json()["execution_id"]
    conflicting = await api.submit(cid, "Plot something else", key=key)
    assert conflicting.status_code == 422
    await api.wait(first.json()["execution_id"])
    assert len((await api.session(cid))["messages"]) == 2


async def test_one_active_reply_cancel_and_delete(api):
    cid = await api.conversation()
    r = await api.submit(cid, "Plot latency #slow")
    eid = r.json()["execution_id"]
    assert (await api.submit(cid, "Another")).status_code == 409
    assert (await api.call("DELETE", f"/assistant/conversations/{cid}", None)).status_code == 409
    await asyncio.sleep(0.2)  # running, waiting on the model
    for _ in range(2):  # safe to repeat
        cancelled = await api.call("POST", f"/assistant/executions/{eid}/cancel", "Execution")
        assert cancelled.json() == {"execution_id": eid, "status": "cancelled"}
    await api.wait(eid)
    await asyncio.sleep(0.5)  # the worker stops; nothing late may land
    assert api.stack.provider().active == 0  # the model request was abandoned
    reply = await api.last_reply(cid)
    assert reply["execution"]["status"] == "cancelled" and reply["content"] == {"text": "", "artifacts": []}
    assert (await api.call("DELETE", f"/assistant/conversations/{cid}", None)).status_code == 204
    assert (await api.call("GET", f"/assistant/conversations/{cid}", None)).status_code == 404


async def test_cancel_during_sql_stops_the_query(api, admin):
    cid = await api.conversation()
    eid = (await api.submit(cid, "#sql-slow", mode="analyze")).json()["execution_id"]
    for _ in range(50):
        if admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' "
                         "AND state = 'active'").fetchone() == (1,):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("query never started")
    await api.call("POST", f"/assistant/executions/{eid}/cancel", "Execution")
    await asyncio.sleep(1.0)  # the monitor polls every 0.2 s here
    assert admin.execute("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' "
                         "AND state = 'active'").fetchone() == (0,)
    assert admin.execute("SELECT count(*) FROM assistant_scope.grants").fetchone() == (0,)
    assert (await api.wait(eid))["status"] == "cancelled"


async def test_cancel_after_completion_keeps_the_result(api):
    cid = await api.conversation()
    done = await api.ask(cid, "Plot mean latency by iteration")
    r = await api.call("POST", f"/assistant/executions/{done['execution_id']}/cancel", "Execution")
    assert r.json()["status"] == "completed"


async def test_deadline(dsns):
    async with running(dsns, execution_deadline_s=1) as api:
        cid = await api.conversation()
        result = await api.ask(cid, "#slow")
        assert result["status"] == "failed" and result["error"].startswith("Timed out after 1 s")


# ── Authorization and isolation ──

async def test_other_users_cannot_see_or_touch_a_conversation(api):
    cid = await api.conversation()
    eid = (await api.submit(cid, "Plot mean latency by iteration")).json()["execution_id"]
    for method, path in [("GET", f"/assistant/conversations/{cid}"),
                         ("PATCH", f"/assistant/conversations/{cid}"),
                         ("DELETE", f"/assistant/conversations/{cid}"),
                         ("GET", f"/assistant/executions/{eid}"),
                         ("POST", f"/assistant/executions/{eid}/cancel")]:
        kw = {"json": {"title": "x"}} if method == "PATCH" else {}
        assert (await api.call(method, path, None, USER2, **kw)).status_code == 404, path
    assert (await api.submit(cid, "hi", user=USER2)).status_code == 404
    history = (await api.call("GET", "/assistant/conversations", "History", USER2)).json()
    assert cid not in [c["id"] for c in history]
    await api.wait(eid)


async def test_batch_authorization_at_submission(api):
    cid = await api.conversation()
    forbidden = await api.submit(cid, "Plot latency", batches=("batch-0421",))
    assert forbidden.status_code == 403 and "batch-0421" in forbidden.json()["message"]
    unknown = await api.submit(cid, "Plot latency", batches=("batch-9999",))
    assert unknown.status_code == 404


async def test_concurrent_users_get_only_their_own_numbers(api):
    mine, theirs = await api.conversation(USER1), await api.conversation(USER2)
    a, b = await asyncio.gather(
        api.ask(mine, "What changed?", mode="analyze", batches=("batch-0419",), user=USER1),
        api.ask(theirs, "What changed?", mode="analyze", batches=("batch-0421",), user=USER2))
    assert a["status"] == b["status"] == "completed"
    my_text = (await api.last_reply(mine))["content"]["text"]
    their_text = (await api.last_reply(theirs, USER2))["content"]["text"]
    assert "48 ms" in my_text and "999" not in my_text
    assert "999 ms" in their_text and "48" not in their_text


async def test_revoked_access_hides_the_whole_turn(api, admin):
    cid = await api.conversation()
    await api.ask(cid, "Plot mean latency by iteration")
    await api.ask(cid, "Explain what p95 means", mode="normal", batches=())
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    session = await api.session(cid)
    assert [m["content"]["text"] for m in session["messages"] if m["role"] == "user"] == ["Explain what p95 means"]
    assert session["conversation"]["title"] == "Untitled conversation"
    history = (await api.call("GET", "/assistant/conversations", "History")).json()
    assert history[0]["title"] == "Untitled conversation"
    result = await api.ask(cid, "What else?", mode="normal", batches=())
    assert result["status"] == "completed"
    assert (await api.submit(cid, "Plot latency", batches=("batch-0419",))).status_code == 403


async def test_switching_batches_keeps_the_earlier_turn_out_of_the_model_context(api, admin):
    cid = await api.conversation()
    await api.ask(cid, "What changed? A-only question", mode="analyze", batches=("batch-0419",))
    seen = []
    provider = api.stack.provider()
    original = provider.complete

    async def capture(messages, *, timeout):
        seen.append(json.dumps(messages))
        return await original(messages, timeout=timeout)

    provider.complete = capture
    await api.ask(cid, "What changed?", mode="analyze", batches=("batch-0420",))
    assert seen and all("A-only question" not in m and "48 ms" not in m for m in seen)
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    session = await api.session(cid)  # the B turn could not have used A: it stays visible
    assert [m["batch_ids"] for m in session["messages"]] == [["batch-0420"], ["batch-0420"]]


async def test_fully_inaccessible_conversation_is_listed_as_restricted_and_deletable(api, admin):
    cid = await api.conversation()
    await api.ask(cid, "Plot mean latency by iteration")
    await api.call("PATCH", f"/assistant/conversations/{cid}", "Conversation", json={"title": "Latency at iteration 2"})
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER1,))
    history = (await api.call("GET", "/assistant/conversations", "History")).json()
    assert [c["title"] for c in history] == ["Restricted conversation"]  # custom title hidden too
    session = await api.session(cid)
    assert session["conversation"]["title"] == "Restricted conversation" and session["messages"] == []
    assert (await api.call("DELETE", f"/assistant/conversations/{cid}", None)).status_code == 204


# ── Model failures (LLM_PROTOCOL.md, Failure handling) ──

async def test_malformed_json_is_repaired_once(api):
    cid = await api.conversation()
    assert (await api.ask(cid, "#malformed Plot mean latency by iteration"))["status"] == "completed"
    assert (await api.last_reply(cid))["content"]["artifacts"]


async def test_malformed_json_after_repairs_fails(api):
    cid = await api.conversation()
    result = await api.ask(cid, "#malformed-always")
    assert result == {"execution_id": result["execution_id"], "status": "failed",
                      "error": "The model returned an invalid response."}


async def test_provider_failure_then_retry_recovers(api):
    cid = await api.conversation()
    assert (await api.ask(cid, "#fail Plot mean latency by iteration"))["error"].startswith("Simulated model failure")
    assert (await api.ask(cid, "#fail Plot mean latency by iteration"))["status"] == "completed"


@pytest.mark.parametrize("request_text", ["#repeat", "#budget"])
async def test_stalls_and_exhausted_budgets_end_with_a_disclosed_summary(api, request_text):
    cid = await api.conversation()
    assert (await api.ask(cid, request_text, mode="analyze"))["status"] == "completed"
    text = (await api.last_reply(cid))["content"]["text"]
    assert text.startswith("I ran out of steps") and INCOMPLETE in text


@pytest.mark.parametrize("request_text", ["#literal", "#foreign"])
async def test_invalid_figures_get_feedback_and_the_model_corrects_them(api, request_text):
    cid = await api.conversation()
    assert (await api.ask(cid, request_text + " latency"))["status"] == "completed"
    chart = (await api.last_reply(cid))["content"]["artifacts"][0]
    assert chart["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]


async def test_oversized_chart_asks_for_aggregation(dsns):
    async with running(dsns, chart_max_points=5) as api:
        cid = await api.conversation()
        assert (await api.ask(cid, "#raw latency"))["status"] == "completed"
        chart = (await api.last_reply(cid))["content"]["artifacts"][0]
        assert sum(len(t["x"]) for t in chart["figure"]["data"]) == 3  # aggregated after feedback
