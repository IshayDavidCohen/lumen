"""HTTP contract: openapi.yaml, the shared fixtures and this service must agree.

Run from the Lumen repository: the contract and the fixtures live outside the
service (Lumen-Assistant-M0/lumen-assistant/openapi.yaml and
services/fixtures/assistant/, the same files the frontend mock uses).
Fixture files are named <Schema>[.<case>].json.
"""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import TypeAdapter, ValidationError

from types import SimpleNamespace

from fastapi import FastAPI

from assistant import bootstrap
from assistant.presentation import routes, schemas
from dev.app import create_app

REPO = Path(__file__).resolve().parents[2]
OPENAPI_PATH = REPO / "Lumen-Assistant-M0" / "lumen-assistant" / "openapi.yaml"
FIXTURES = REPO / "services" / "fixtures" / "assistant"

SPEC = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))

MODELS = {
    "Create": schemas.Create,
    "Rename": schemas.Rename,
    "Conversation": schemas.Conversation,
    "History": list[schemas.Conversation],
    "Session": schemas.Session,
    "Submit": schemas.Submit,
    "Execution": schemas.Execution,
    "Message": schemas.Message,
    "Content": schemas.Content,
    "Chart": schemas.Chart,
    "Figure": schemas.Figure,
    "Error": schemas.Error,
}

FIXTURE_FILES = sorted(FIXTURES.glob("*.json"))


def validator(schema_name: str) -> Draft202012Validator:
    schema = {"$ref": f"#/components/schemas/{schema_name}", "components": SPEC["components"]}
    return Draft202012Validator(schema, format_checker=FormatChecker())


def schema_of(path: Path) -> str:
    return path.name.split(".")[0]


def test_every_openapi_schema_has_a_pydantic_model():
    assert set(SPEC["components"]["schemas"]) == set(MODELS)


def test_every_request_and_response_schema_has_a_fixture():
    covered = {schema_of(p) for p in FIXTURE_FILES}
    top_level = {"Create", "Rename", "Conversation", "History", "Session", "Submit", "Execution", "Error"}
    assert top_level <= covered, top_level - covered


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_fixture_matches_openapi(path: Path):
    errors = sorted(validator(schema_of(path)).iter_errors(json.loads(path.read_text("utf-8"))), key=str)
    assert not errors, "\n".join(e.message for e in errors)


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_fixture_round_trips_through_pydantic(path: Path):
    data = json.loads(path.read_text("utf-8"))
    adapter = TypeAdapter(MODELS[schema_of(path)])
    assert adapter.dump_python(adapter.validate_python(data), mode="json") == data


# Requests both the contract and the service must reject.
INVALID = [
    ("Submit", {"mode": "graph", "content": "x", "batch_ids": []}),
    ("Submit", {"mode": "analyze", "content": "x", "batch_ids": []}),
    ("Submit", {"mode": "graph", "content": "x", "batch_ids": ["b", "b"]}),
    ("Submit", {"mode": "normal", "content": "", "batch_ids": []}),
    ("Submit", {"mode": "normal", "content": "   ", "batch_ids": []}),
    ("Submit", {"mode": "normal", "content": "\n\t \n", "batch_ids": []}),
    ("Submit", {"mode": "normal", "content": "x" * 4001, "batch_ids": []}),
    ("Submit", {"mode": "chart", "content": "x", "batch_ids": ["b"]}),
    ("Submit", {"mode": "normal", "content": "x", "batch_ids": [], "sql": "x"}),
    ("Submit", {"mode": "normal", "content": "x", "batch_ids": [], "client_request_id": str(uuid4())}),
    ("Submit", {"mode": "normal", "content": None, "batch_ids": []}),
    ("Rename", {"title": ""}),
    ("Rename", {"title": None}),
    ("Create", {"owner_id": "synthetic-user-2"}),
    ("Create", {"title": None}),
    ("Execution", {"execution_id": "e", "status": "paused"}),
    ("Execution", {"execution_id": "e", "status": "running", "stage": None}),
    ("Execution", {"execution_id": "e", "status": "failed", "error": None}),
    ("Content", {"text": "", "artifacts": [], "options": None}),
    ("Chart", {"type": "vega", "figure": {"data": [{}], "layout": {}}, "batch_ids": [], "note": ""}),
    ("Figure", {"data": [], "layout": {}}),
    ("Message", {"id": "m", "role": "user", "mode": "normal", "batch_ids": [], "created_at": "2026-12-20T09:00:00Z",
                 "content": {"text": "x", "artifacts": []}, "execution": {"execution_id": "e", "status": "queued"},
                 "action": "execute_sql"}),
]

VALID_EDGES = [
    ("Submit", {"mode": "normal", "content": "  padded  ", "batch_ids": []}),
    ("Submit", {"mode": "normal", "content": "x" * 4000, "batch_ids": []}),
]


@pytest.mark.parametrize("schema_name,payload", VALID_EDGES, ids=[f"{n}-{i}" for i, (n, _) in enumerate(VALID_EDGES)])
def test_contract_and_models_accept_the_same_edge_cases(schema_name, payload):
    assert not list(validator(schema_name).iter_errors(payload))
    TypeAdapter(MODELS[schema_name]).validate_python(payload)


@pytest.mark.parametrize("schema_name,payload", INVALID, ids=[f"{n}-{i}" for i, (n, _) in enumerate(INVALID)])
def test_contract_and_models_reject_the_same_invalid_payloads(schema_name, payload):
    assert list(validator(schema_name).iter_errors(payload)), "openapi accepted it"
    with pytest.raises(ValidationError):
        TypeAdapter(MODELS[schema_name]).validate_python(payload)


def test_unset_optional_fields_are_omitted_not_null():
    assert schemas.Execution(execution_id="e", status="completed").model_dump(mode="json") == {
        "execution_id": "e",
        "status": "completed",
    }
    assert schemas.Content(text="", artifacts=[]).model_dump(mode="json") == {"text": "", "artifacts": []}


# ── The service exposes exactly the eight operations ─────────


def operations(spec: dict) -> set[tuple[str, str, str, str]]:
    found = set()
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method == "parameters":
                continue
            success = next(code for code in op["responses"] if code.startswith("2"))
            found.add((method.upper(), path, op["operationId"], success))
    return found


def test_service_routes_match_openapi():
    expected = operations(SPEC)
    assert len(expected) == 8
    assert operations(create_app().openapi()) == expected


def test_service_documents_the_contract_schemas():
    # Pydantic's own JSON schema must keep each response model's properties,
    # including models that omit unset fields when serialized.
    generated = create_app().openapi()["components"]["schemas"]
    for name in ("Conversation", "Session", "Execution", "Message", "Content", "Chart"):
        matches = [s for key, s in generated.items() if key == name or key.startswith(f"{name}-")]
        assert matches, name
        for schema in matches:
            assert set(schema["properties"]) == set(SPEC["components"]["schemas"][name]["properties"]), name


# ── Identity and error shape ─────────────────────────────────


@pytest.fixture(autouse=True)
def _unconfigured(monkeypatch):
    monkeypatch.setattr(bootstrap, "container", None)  # no database: routes validate, then answer 503


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


def test_both_synthetic_users_are_accepted(client: TestClient):
    for user in ("synthetic-user-1", "synthetic-user-2"):
        response = client.get("/assistant/conversations", headers={"X-Lumen-Dev-User": user})
        assert response.status_code == 503  # authenticated, then no storage configured in this test


def test_unknown_user_is_rejected_with_lumen_error(client: TestClient):
    response = client.get("/assistant/conversations", headers={"X-Lumen-Dev-User": "mallory"})
    assert response.status_code == 401
    assert response.json() == {"code": "SERVER_ERROR", "message": "Unknown user"}
    assert not list(validator("Error").iter_errors(response.json()))


def submit(client: TestClient, body: dict, key: str | None):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return client.post("/assistant/conversations/conv-0001/messages", json=body, headers=headers)


def graph_body() -> dict:
    return json.loads((FIXTURES / "Submit.graph.json").read_text("utf-8"))


def test_submit_requires_the_idempotency_key_header_like_openapi():
    spec_params = SPEC["paths"]["/assistant/conversations/{conversation_id}/messages"]["post"]["parameters"]
    generated = create_app().openapi()["paths"]["/assistant/conversations/{conversation_id}/messages"]["post"]
    service_params = [p for p in generated["parameters"] if p["in"] == "header"]
    as_tuple = lambda p: (p["in"], p["name"], p["required"], p["schema"]["type"], p["schema"].get("format"))
    assert [as_tuple(p) for p in service_params] == [as_tuple(p) for p in spec_params]


@pytest.mark.parametrize("key", [None, "not-a-uuid"])
def test_missing_or_malformed_idempotency_key_is_a_422(client: TestClient, key):
    response = submit(client, graph_body(), key)
    assert response.status_code == 422
    assert not list(validator("Error").iter_errors(response.json()))


def test_valid_submit_reaches_the_handler(client: TestClient):
    assert submit(client, graph_body(), str(uuid4())).status_code == 503  # no storage configured in this test


@pytest.mark.parametrize("change", [{"batch_ids": []}, {"content": "   "}])
def test_invalid_submit_is_a_422_in_the_contract_error_shape(client: TestClient, change):
    response = submit(client, graph_body() | change, str(uuid4()))
    assert response.status_code == 422
    assert not list(validator("Error").iter_errors(response.json()))


# ── Routes over a fake service (no database) ──

class FakeService:
    def __init__(self):
        self.calls = []

    def submit(self, user, conversation_id, mode, text, batch_ids, key):
        self.calls.append((user, conversation_id, mode, text, batch_ids, key))
        return {"execution_id": "e-1", "status": "queued"}, True

    def get_execution(self, user, execution_id):
        from assistant.domain import NotFound

        raise NotFound("Execution not found")

    def list_conversations(self, user):
        from assistant.domain import Unavailable

        raise Unavailable("connection refused")


def test_routes_call_the_service_and_map_domain_errors(monkeypatch):
    fake = FakeService()
    monkeypatch.setattr(bootstrap, "container", SimpleNamespace(conversations=fake))
    client = TestClient(create_app())
    key = str(uuid4())
    response = submit(client, graph_body(), key)
    assert response.status_code == 202 and response.json() == {"execution_id": "e-1", "status": "queued"}
    body = graph_body()
    assert fake.calls == [("synthetic-user-1", "conv-0001", "graph", body["content"], body["batch_ids"], UUID(key))]
    missing = client.get("/assistant/executions/e-9")
    assert missing.status_code == 404 and missing.json() == {"code": "SERVER_ERROR", "message": "Execution not found"}
    down = client.get("/assistant/conversations")
    assert down.status_code == 503
    assert down.json() == {"code": "SERVER_ERROR", "message": "The assistant database is unavailable. Try again shortly."}


def test_the_router_needs_the_host_to_supply_identity(monkeypatch):
    monkeypatch.setattr(bootstrap, "container", SimpleNamespace(conversations=FakeService()))
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    assert client.get("/assistant/executions/e-1").status_code == 401  # the placeholder refuses everyone
    app.dependency_overrides[routes.current_user] = lambda: "someone"
    assert client.get("/assistant/executions/e-1").status_code == 404  # the host's user reaches the service
