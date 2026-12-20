"""Shared by the ui_*.py checks: seeds conversations through the live API."""
import json
import time
import urllib.request
import uuid

API = "http://localhost:8100/assistant"
APP = "http://localhost:5173"


def call(method, path, body=None, key=None):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(API + path, data=data, method=method, headers=headers)) as r:
        return json.load(r) if r.status != 204 else None


def seeded(turns):
    """A conversation with completed turns: [(mode, text, batch_ids), ...]."""
    cid = call("POST", "/conversations", {})["id"]
    for mode, text, batches in turns:
        eid = call("POST", f"/conversations/{cid}/messages",
                   {"mode": mode, "content": text, "batch_ids": list(batches)}, key=str(uuid.uuid4()))["execution_id"]
        while call("GET", f"/executions/{eid}")["status"] not in ("completed", "failed", "cancelled"):
            time.sleep(0.3)
    return cid


DEMO = [("graph", "Plot mean latency by iteration", ["batch-0419"]),
        ("graph", "Plot mean latency by iteration", ["batch-0419", "batch-0420"]),
        ("analyze", "What changed between these batches?", ["batch-0419", "batch-0420"])]
