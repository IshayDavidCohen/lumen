"""Live checks against the running compose stack (project lumen-assistant), made as the
frontend makes them (Origin http://localhost:5173, Content-Type, Idempotency-Key).
Every response is validated against openapi.yaml. Prints PASS/FAIL per check.

    python3 scripts/live/api_check.py [section ...]     # from assistant-service/; all by default

Sections: cors demo controls worker-stopped worker-killed api-down db-down revoked
m4-model m4-cancel m4-idempotency m4-restart m4-oversize. The resilience sections stop,
kill and restart compose services, and revoked/m4-* change synthetic data. They need
Python 3.10+ with PyYAML and jsonschema, and the docker CLI. Synthetic stack only."""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import jsonschema
import yaml

BASE = "http://localhost:8100"
ORIGIN = "http://localhost:5173"
REPO = Path(__file__).resolve().parents[3]
SPEC = yaml.safe_load((REPO / "Lumen-Assistant-M0/lumen-assistant/openapi.yaml").read_text())
COMPOSE = ["docker", "compose", "-p", "lumen-assistant", "-f", str(REPO / "assistant-service/compose.yaml")]
RESULTS: list[tuple[str, bool, str]] = []
ONLY = set(sys.argv[1:])


def schema_ok(name: str, body) -> list[str]:
    schema = {"$ref": f"#/components/schemas/{name}", "components": SPEC["components"]}
    return [e.message for e in jsonschema.Draft7Validator(schema).iter_errors(body)]


def call(method: str, path: str, body=None, *, key: str | None = None, origin: str = ORIGIN, timeout=10):
    headers = {"Origin": origin}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as r:
            raw, status, h = r.read(), r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        raw, status, h = e.read(), e.code, dict(e.headers)
    payload = json.loads(raw) if raw else None
    if status >= 400:
        errors = schema_ok("Error", payload)
        assert not errors, (path, status, errors, payload)
    return status, payload, h


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    return ok


def valid(name: str, schema: str, body) -> None:
    errors = schema_ok(schema, body)
    check(f"{name}: matches {schema}", not errors, "; ".join(errors[:3]))


def conversation() -> str:
    status, body, _ = call("POST", "/assistant/conversations", {})
    valid("create conversation", "Conversation", body)
    return body["id"]


def submit(cid: str, content: str, mode="graph", batches=("batch-0419",), key=None):
    return call("POST", f"/assistant/conversations/{cid}/messages",
                {"mode": mode, "content": content, "batch_ids": list(batches)}, key=key or str(uuid.uuid4()))


def wait(eid: str, until=("completed", "failed", "cancelled"), timeout=45.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status, body, _ = call("GET", f"/assistant/executions/{eid}")
        if body["status"] in until or time.monotonic() > deadline:
            valid(f"execution {body['status']}", "Execution", body)
            return body
        time.sleep(0.3)


def ask(cid: str, content: str, mode="graph", batches=("batch-0419",)) -> tuple[dict, dict]:
    status, body, _ = submit(cid, content, mode, batches)
    assert status == 202, (status, body)
    valid(f"submit '{content[:30]}'", "Execution", body)
    done = wait(body["execution_id"])
    status, session, _ = call("GET", f"/assistant/conversations/{cid}")
    valid("session", "Session", session)
    return done, session["messages"][-1]


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], check=True, capture_output=True)


def psql(sql: str) -> str:
    return subprocess.run([*COMPOSE, "exec", "-T", "db", "psql", "-U", "postgres", "-d", "lumen", "-Atc", sql],
                          check=True, capture_output=True, text=True).stdout.strip()


def section(name: str) -> bool:
    if ONLY and name not in ONLY:
        return False
    print(f"\n── {name} ──", flush=True)
    return True


# ── CORS ──
if section("cors"):
    paths = [("/assistant/conversations", "GET"), ("/assistant/conversations", "POST"),
             ("/assistant/conversations/x", "PATCH"), ("/assistant/conversations/x", "DELETE"),
             ("/assistant/conversations/x/messages", "POST"), ("/assistant/executions/x/cancel", "POST")]
    for path, method in paths:
        req = urllib.request.Request(BASE + path, method="OPTIONS", headers={
            "Origin": ORIGIN, "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "content-type,idempotency-key"})
        with urllib.request.urlopen(req) as r:
            h = {k.lower(): v for k, v in r.headers.items()}
        allowed = h.get("access-control-allow-origin") == ORIGIN and method in h.get("access-control-allow-methods", "")
        headers_ok = {"content-type", "idempotency-key"} <= {x.strip().lower() for x in
                                                              h.get("access-control-allow-headers", "").split(",")}
        check(f"preflight {method} {path}", allowed and headers_ok, str(h))
    _, _, h = call("GET", "/assistant/conversations")
    check("actual response carries Access-Control-Allow-Origin", h.get("access-control-allow-origin") == ORIGIN)
    try:
        urllib.request.urlopen(urllib.request.Request(BASE + "/assistant/conversations", method="OPTIONS", headers={
            "Origin": "http://127.0.0.1:5173", "Access-Control-Request-Method": "GET"}))
        check("other origins are not allowed (127.0.0.1:5173)", False, "preflight accepted")
    except urllib.error.HTTPError as e:
        check("other origins are not allowed (127.0.0.1:5173)", e.code == 400)

# ── Demonstration (batch-0419, batch-0420) ──
if section("demo"):
    status, history, _ = call("GET", "/assistant/conversations")
    valid("history", "History", history)
    cid = conversation()
    done, reply = ask(cid, "Plot mean latency by iteration")
    fig = reply["content"]["artifacts"][0]["figure"] if reply["content"]["artifacts"] else {}
    check("graph 0419: completed with one chart", done["status"] == "completed" and bool(fig))
    check("graph 0419: x is iterations 0..2", fig.get("data", [{}])[0].get("x") == [0, 1, 2], str(fig.get("data")))
    _, session, _ = call("GET", f"/assistant/conversations/{cid}")
    check("title derived from the first message", session["conversation"]["title"] == "Plot mean latency by iteration")
    done, reply = ask(cid, "Exclude iteration 2")
    xs = reply["content"]["artifacts"][0]["figure"]["data"][0]["x"] if reply["content"]["artifacts"] else None
    check("follow-up 'Exclude iteration 2' re-plots without it", done["status"] == "completed" and xs == [0, 1], str(xs))
    done, reply = ask(cid, "Plot mean latency by iteration", batches=("batch-0419", "batch-0420"))
    traces = reply["content"]["artifacts"][0]["figure"]["data"] if reply["content"]["artifacts"] else []
    check("graph 0419 + 0420: one trace per batch", [t.get("name") for t in traces] == ["batch-0419", "batch-0420"],
          str([t.get("name") for t in traces]))
    done, reply = ask(cid, "What changed between these batches?", mode="analyze", batches=("batch-0419", "batch-0420"))
    check("analyze 0419 + 0420: completed with text", done["status"] == "completed" and bool(reply["content"]["text"]),
          reply["content"]["text"][:80])
    done, reply = ask(cid, "What does p95 latency mean?", mode="normal", batches=())
    check("normal mode: text, no charts", done["status"] == "completed" and reply["content"]["artifacts"] == []
          and bool(reply["content"]["text"]))
    cid2 = conversation()
    done, reply = ask(cid2, "Make a graph")
    check("clarification: options offered", bool(reply["content"].get("options")), str(reply["content"]))
    status, body, _ = submit(cid2, "Plot mean latency by iteration", batches=("batch-0401",))
    check("a mock-only batch (batch-0401) is a readable 404", status == 404 and "Unknown batch" in body["message"],
          str(body))
    status, body, _ = submit(cid2, "Plot", batches=())
    check("graph without batches is 422", status == 422, str(body))

# ── Controls ──
if section("controls"):
    cid = conversation()
    status, first, _ = submit(cid, "Plot mean latency by iteration #slow")
    eid = first["execution_id"]
    running = wait(eid, until=("running",))
    check("#slow is running with a stage", running["status"] == "running" and bool(running.get("stage")), str(running))
    _, session, _ = call("GET", f"/assistant/conversations/{cid}")
    pending = session["messages"][-1]["execution"]
    check("reload mid-reply: the session shows the pending reply", pending["status"] == "running", str(pending))
    status, body, _ = submit(cid, "Another question")
    check("a second submit while running is 409", status == 409, str(body))
    status, body, _ = call("DELETE", f"/assistant/conversations/{cid}")
    check("delete while running is 409", status == 409, str(body))
    status, body, _ = call("POST", f"/assistant/executions/{eid}/cancel", {})
    check("Stop: cancelled", status == 200 and body["status"] == "cancelled", str(body))
    status, body, _ = call("POST", f"/assistant/executions/{eid}/cancel", {})
    check("Stop again: unchanged", status == 200 and body["status"] == "cancelled")
    time.sleep(1.5)
    check("cancelled stays cancelled (the worker wrote nothing)", wait(eid)["status"] == "cancelled")
    key = str(uuid.uuid4())
    status, a, _ = submit(cid, "Plot mean latency by iteration #fail", key=key)
    failed = wait(a["execution_id"])
    check("#fail: failed with a message", failed["status"] == "failed" and "Retry" in failed.get("error", ""),
          str(failed))
    status, b, _ = submit(cid, "Plot mean latency by iteration #fail", key=key)
    check("same Idempotency-Key replays the same execution", status == 202 and b["execution_id"] == a["execution_id"])
    status, b, _ = submit(cid, "Something else", key=key)
    check("same key, different body is 422", status == 422, str(b))
    done, reply = ask(cid, "Plot mean latency by iteration #fail")
    check("Retry (same request, new key) completes", done["status"] == "completed", str(done))
    status, body, _ = call("PATCH", f"/assistant/conversations/{cid}", {"title": "Renamed in M3"})
    check("rename", status == 200 and body["title"] == "Renamed in M3")
    status, body, _ = call("PATCH", f"/assistant/conversations/{cid}", {"title": "   "})
    check("blank rename is 422", status == 422, str(body))
    status, _, _ = call("DELETE", f"/assistant/conversations/{cid}")
    check("delete when idle is 204", status == 204)
    status, body, _ = call("GET", f"/assistant/conversations/{cid}")
    check("deleted conversation is 404", status == 404)

# ── Resilience ──
if section("worker-stopped"):
    cid = conversation()
    compose("stop", "worker")
    status, body, _ = submit(cid, "Plot mean latency by iteration")
    time.sleep(3)
    check("worker stopped: the reply stays queued", wait(body["execution_id"], until=("queued",))["status"] == "queued")
    compose("start", "worker")
    check("worker started: the queued reply completes", wait(body["execution_id"])["status"] == "completed")

if section("worker-killed"):
    cid = conversation()
    status, body, _ = submit(cid, "Plot mean latency by iteration #slow")
    wait(body["execution_id"], until=("running",))
    compose("kill", "worker")
    started = time.monotonic()
    failed = wait(body["execution_id"], until=("failed",), timeout=10)
    check("worker killed: still running while the lease lasts", failed["status"] == "running", str(failed))
    # A worker comes back: the unacknowledged message is redelivered and skipped (never re-run), and
    # the recovery task Beat schedules fails the execution once its lease (120 s) has expired.
    compose("start", "worker")
    failed = wait(body["execution_id"], until=("failed",), timeout=200)
    check(f"worker killed: failed by recovery after the lease ({time.monotonic() - started:.0f} s)",
          failed["status"] == "failed" and "Retry to run it again" in failed.get("error", ""), str(failed))
    done, _ = ask(cid, "Plot mean latency by iteration")
    check("Retry after the crash completes", done["status"] == "completed")

if section("api-down"):
    cid = conversation()
    compose("stop", "api")
    try:
        call("GET", "/assistant/conversations", timeout=3)
        check("API down: connection refused (frontend shows 'Unable to connect')", False)
    except (urllib.error.URLError, ConnectionError, OSError):
        check("API down: connection refused (frontend shows 'Unable to connect')", True)
    compose("start", "api")
    for _ in range(40):
        try:
            if call("GET", f"/assistant/conversations/{cid}", timeout=2)[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.5)
    check("API back: data persisted, submissions work", ask(cid, "Plot mean latency by iteration")[0]["status"]
          == "completed")

if section("db-down"):
    cid = conversation()
    compose("stop", "db")
    status, body, _ = call("GET", "/assistant/conversations", timeout=40)
    check("database down: 503 with a readable message", status == 503
          and body["message"] == "The assistant database is unavailable. Try again shortly.", f"{status} {body}")
    compose("start", "db")
    for _ in range(60):
        try:
            if call("GET", f"/assistant/conversations/{cid}", timeout=5)[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    check("database back: submissions complete", ask(cid, "Plot mean latency by iteration")[0]["status"]
          == "completed")

if section("revoked"):
    cid = conversation()
    ask(cid, "Plot mean latency by iteration", batches=("batch-0420",))
    psql("DELETE FROM synthetic_auth.batch_access WHERE user_id = 'synthetic-user-1' AND batch_id = 'batch-0420'")
    try:
        status, history, _ = call("GET", "/assistant/conversations")
        listed = next((c for c in history if c["id"] == cid), None)
        check("revoked: listed as 'Restricted conversation'", listed and listed["title"] == "Restricted conversation",
              str(listed))
        status, session, _ = call("GET", f"/assistant/conversations/{cid}")
        check("revoked: its turns are hidden", status == 200 and session["messages"] == [], str(session)[:200])
        status, body, _ = submit(cid, "Plot mean latency by iteration", batches=("batch-0420",))
        check("revoked: submitting for that batch is 403", status == 403, str(body))
    finally:
        psql("INSERT INTO synthetic_auth.batch_access (user_id, batch_id) VALUES ('synthetic-user-1', 'batch-0420') "
             "ON CONFLICT DO NOTHING")
    status, session, _ = call("GET", f"/assistant/conversations/{cid}")
    check("access restored: the turns are visible again", len(session["messages"]) == 2)


# ── M4 regression (IMPLEMENTATION.md) ──
INCOMPLETE_PREFIX = "I ran out of steps"


def text_of(reply: dict) -> str:
    return reply["content"]["text"] if reply.get("content") else ""


if section("m4-model"):
    cid = conversation()
    done, reply = ask(cid, f"#malformed Plot mean latency by iteration {uuid.uuid4().hex[:4]}")
    check("malformed JSON is repaired once: completes with a chart", done["status"] == "completed"
          and len(reply["content"]["artifacts"]) == 1, str(done))
    done, reply = ask(cid, "#malformed-always")
    check("malformed JSON after repairs: fails with a readable error",
          done["status"] == "failed" and done.get("error") == "The model returned an invalid response.", str(done))
    done, reply = ask(conversation(), "Make a graph")  # clarifies only before any chart
    check("clarification: options, no chart", done["status"] == "completed" and reply["content"].get("options")
          and not reply["content"]["artifacts"], str(reply["content"])[:200])
    done, reply = ask(cid, "#repeat", mode="analyze")
    check("repeated SQL: stops and discloses an incomplete answer", done["status"] == "completed"
          and text_of(reply).startswith(INCOMPLETE_PREFIX), text_of(reply)[:200])
    done, reply = ask(cid, "Show latency excluding iterations 0, 1 and 2")
    check("empty result (graph): says no rows, draws nothing", "no rows" in text_of(reply).lower()
          and reply["content"]["artifacts"] == [], text_of(reply)[:200])
    done, reply = ask(cid, "Show latency excluding iterations 0, 1 and 2", mode="analyze")
    check("empty result (analyze): says no rows", "no rows" in text_of(reply).lower(), text_of(reply)[:200])
    first, _ = ask(cid, "Plot mean latency by iteration")  # produces r1 in an earlier reply
    done, reply = ask(cid, "#foreign latency")  # cites r9, unknown in this reply
    check("unknown/expired result ID: rejected, the model corrects it",
          done["status"] == "completed" and reply["content"]["artifacts"][0]["figure"]["data"][0]["y"]
          == [12.0, 15.0, 48.0], str(reply["content"])[:200])
    status, session, _ = call("GET", f"/assistant/conversations/{cid}")
    check("session stays readable after every failure mode", status == 200
          and all(m["role"] in ("user", "assistant") for m in session["messages"]), str(status))

if section("m4-cancel"):
    cid = conversation()
    status, body, _ = submit(cid, f"Plot mean latency by iteration #wait {uuid.uuid4().hex[:4]}")
    eid = body["execution_id"]
    wait(eid, until=("running",), timeout=10)
    time.sleep(0.4)  # inside the 1.5 s model call
    status, cancelled, _ = call("POST", f"/assistant/executions/{eid}/cancel")
    check("cancel during inference: cancelled", status == 200 and cancelled["status"] == "cancelled", str(cancelled))
    time.sleep(4)  # the model call would have finished by now
    _, after, _ = call("GET", f"/assistant/executions/{eid}")
    _, session, _ = call("GET", f"/assistant/conversations/{cid}")
    reply = session["messages"][-1]
    check("late completion after cancel: still cancelled, nothing written",
          after["status"] == "cancelled" and not (reply.get("content") or {}).get("artifacts"), str(after))
    status, body, _ = submit(cid, f"#sql-slow {uuid.uuid4().hex[:4]}", mode="analyze")
    eid = body["execution_id"]
    wait(eid, until=("running",), timeout=10)
    time.sleep(1.5)
    active = psql("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' AND state = 'active'")
    call("POST", f"/assistant/executions/{eid}/cancel")
    for _ in range(30):  # the query runs to its 10 s limit; the next checkpoint stops the run
        left = psql("SELECT count(*) FROM pg_stat_activity WHERE usename = 'assistant_reader' AND state = 'active'")
        if left == "0":
            break
        time.sleep(0.5)
    grants = psql("SELECT count(*) FROM assistant_scope.grants")
    check("cancel during SQL: the query ends at its time limit, scope grants removed",
          active == "1" and left == "0" and grants == "0", f"active {active} -> {left}, grants {grants}")
    time.sleep(1)
    _, session, _ = call("GET", f"/assistant/conversations/{cid}")
    check("cancel during SQL: stays cancelled, nothing written", wait(eid, timeout=5)["status"] == "cancelled"
          and session["messages"][-1]["content"] == {"text": "", "artifacts": []})
    done, _ = ask(cid, "Plot mean latency by iteration")
    status, again, _ = call("POST", f"/assistant/executions/{done['execution_id']}/cancel")
    check("cancel after completion keeps the result", again["status"] == "completed", str(again))

if section("m4-idempotency"):
    import concurrent.futures
    cid = conversation()
    key = str(uuid.uuid4())
    body = {"mode": "graph", "content": "Plot mean latency by iteration", "batch_ids": ["batch-0419"]}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: call("POST", f"/assistant/conversations/{cid}/messages", body, key=key),
                                range(4)))
    ids = {r[1]["execution_id"] for r in replies if r[0] in (200, 202)}
    check("double submission (4 concurrent, same key): one execution", len(ids) == 1
          and all(r[0] in (200, 202) for r in replies), str([(r[0], r[1]) for r in replies]))
    wait(ids.pop())
    _, session, _ = call("GET", f"/assistant/conversations/{cid}")
    check("double submission: one turn stored", len(session["messages"]) == 2, str(len(session["messages"])))
    status, replay, _ = call("POST", f"/assistant/conversations/{cid}/messages", body, key=key)
    check("same key after completion: replays the same execution", status in (200, 202)
          and replay["execution_id"] == replies[0][1]["execution_id"], str(replay))

if section("m4-restart"):
    cid = conversation()
    status, body, _ = submit(cid, f"Plot mean latency by iteration #hold {uuid.uuid4().hex[:4]}")
    held = body["execution_id"]
    wait(held, until=("running",), timeout=10)
    compose("restart", "rabbitmq")
    status, body, _ = submit(conversation(), "Plot mean latency by iteration")
    after = body["execution_id"]
    check("broker restart: the held reply completes", wait(held, timeout=90)["status"] == "completed")
    check("broker restart: a reply submitted meanwhile completes", wait(after, timeout=90)["status"] == "completed")
    compose("restart", "api", "worker", "beat", "outbox-publisher")
    for _ in range(60):
        try:
            if call("GET", "/assistant/conversations")[0] == 200:
                break
        except Exception:
            time.sleep(0.5)
    done, _ = ask(cid, "Plot mean latency by iteration")
    check("full service restart: history persisted, new replies complete", done["status"] == "completed"
          and len(call("GET", f"/assistant/conversations/{cid}")[1]["messages"]) == 4)

if section("m4-oversize"):
    compose("stop", "worker")
    subprocess.run([*COMPOSE, "run", "-d", "--rm", "--name", "assistant-worker-m4", "-e",
                    'ASSISTANT_LIMITS={"chart_max_points": 5}', "worker"], check=True, capture_output=True)
    try:
        cid = conversation()
        done, reply = ask(cid, f"#raw latency {uuid.uuid4().hex[:4]}")
        points = sum(len(t["x"]) for t in reply["content"]["artifacts"][0]["figure"]["data"])
        check("oversized chart (12 points over a 5-point limit): aggregated after feedback",
              done["status"] == "completed" and points == 3, f"{done['status']} {points}")
    finally:
        subprocess.run(["docker", "rm", "-f", "assistant-worker-m4"], capture_output=True)
        compose("start", "worker")

failed = [r for r in RESULTS if not r[1]]
print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
sys.exit(1 if failed else 0)
