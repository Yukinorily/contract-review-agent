"""v1.2 workflow automation tests: DAG validation and topology, condition
branching and skip propagation, retries with deterministic idempotency keys,
durable approval gates resumable by another engine instance, the contract-review
workflow end to end (both branches), idempotent starts, cancellation, RBAC/API."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import store
from app.config import Settings
from app.main import create_app
from app.workflow_engine import (
    WorkflowDefinitionError,
    WorkflowEngine,
    WorkflowStateError,
    evaluate_condition,
    validate_definition,
)

APP_DIR = Path(__file__).resolve().parent.parent
SAMPLE_DIR = APP_DIR / "sample_contracts"


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "llm_base_url": "https://example.invalid/v1",
        "llm_model": "stub-model",
        "chunk_size": 300,
        "chunk_overlap": 40,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "contract_verify_llm": False,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(tmp_path, **overrides):
    return TestClient(create_app(make_settings(tmp_path, **overrides)))


def make_engine(tmp_path, definitions, handlers=None, **overrides):
    settings = make_settings(tmp_path, **overrides)
    store.init_db(settings.db_path)
    return WorkflowEngine(settings, definitions=definitions, handlers=handlers or {})


def echo_handler(ctx):
    return {"by": ctx.node["id"], "item": ctx.inputs.get("item")}


def join_handler(ctx):
    return {"ran": sorted(ctx.outputs.keys())}


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    client.cookies.clear()  # keep bearer-only API semantics (cookie auth is tested separately)
    return {"Authorization": f"Bearer {response.json()['token']}"}


def upload_contract(client, filename="software_procurement_risky.md", *, headers=None, **data):
    content = (SAMPLE_DIR / filename).read_bytes()
    form = {"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"}
    form.update(data)
    return client.post(
        "/api/contracts",
        headers=headers or {},
        files=[("file", (filename, content, "text/markdown"))],
        data=form,
    )


def wait_run(client, run_id, statuses, timeout=20.0, headers=None):
    deadline = time.time() + timeout
    detail = None
    while time.time() < deadline:
        response = client.get(f"/api/workflow-runs/{run_id}", headers=headers or {})
        assert response.status_code == 200, response.text
        detail = response.json()
        if detail["run"]["status"] in statuses:
            return detail
        time.sleep(0.1)
    raise AssertionError(f"run {run_id} did not reach {statuses}: {detail and detail['run']['status']}")


def step_map(detail):
    return {step["node_id"]: step for step in detail["steps"]}


# --------------------------------------------------------------- unit: engine
def test_definition_validation_rejects_cycles_and_missing_dependencies():
    with pytest.raises(WorkflowDefinitionError):
        validate_definition(
            {
                "id": "cyclic",
                "nodes": [
                    {"id": "a", "handler": "x", "depends_on": ["b"]},
                    {"id": "b", "handler": "x", "depends_on": ["a"]},
                ],
            }
        )
    with pytest.raises(WorkflowDefinitionError):
        validate_definition({"id": "missing_dep", "nodes": [{"id": "a", "handler": "x", "depends_on": ["ghost"]}]})
    with pytest.raises(WorkflowDefinitionError):
        validate_definition({"id": "self_dep", "nodes": [{"id": "a", "handler": "x", "depends_on": ["a"]}]})
    with pytest.raises(WorkflowDefinitionError):
        validate_definition({"id": "no_handler", "nodes": [{"id": "a", "type": "task"}]})
    with pytest.raises(WorkflowDefinitionError):
        validate_definition({"id": "bad_guard", "nodes": [{"id": "a", "handler": "x", "run_if": {"field": "a.b", "operator": "bogus"}}]})

    definition = validate_definition(
        {
            "id": "ordered",
            "name": "拓扑顺序",
            "nodes": [
                {"id": "c", "handler": "x", "depends_on": ["a"]},
                {"id": "a", "handler": "x"},
                {"id": "b", "handler": "x"},
            ],
        }
    )
    order = definition["order"]
    assert sorted(order) == ["a", "b", "c"]
    assert order.index("a") < order.index("c")
    assert len(definition["hash"]) == 12
    # definition hash changes when the structure changes
    changed = validate_definition(
        {
            "id": "ordered",
            "name": "拓扑顺序",
            "nodes": [
                {"id": "c", "handler": "x", "depends_on": ["a", "b"]},
                {"id": "a", "handler": "x"},
                {"id": "b", "handler": "x"},
            ],
        }
    )
    assert changed["hash"] != definition["hash"]


def test_condition_operators_and_missing_fields():
    scope = {"inputs": {"n": 2}, "step": {"count": 3, "label": "high", "empty": None}}
    assert evaluate_condition({"field": "step.count", "operator": "gt", "value": 2}, scope)["result"] is True
    assert evaluate_condition({"field": "step.count", "operator": "lte", "value": 2}, scope)["result"] is False
    assert evaluate_condition({"field": "step.label", "operator": "in", "value": ["high", "medium"]}, scope)["result"] is True
    assert evaluate_condition({"field": "step.label", "operator": "not_equals", "value": "low"}, scope)["result"] is True
    assert evaluate_condition({"field": "step.missing", "operator": "exists"}, scope)["result"] is False
    assert evaluate_condition({"field": "step.empty", "operator": "truthy"}, scope)["result"] is False
    assert evaluate_condition({"field": "step.empty", "operator": "not_truthy"}, scope)["result"] is True
    with pytest.raises(KeyError):
        evaluate_condition({"field": "step.missing", "operator": "equals", "value": 1}, scope)
    with pytest.raises(Exception):
        evaluate_condition({"field": "step.label", "operator": "gt", "value": 1}, scope)


def branch_definition():
    return {
        "id": "branching",
        "name": "分支与聚合",
        "inputs": [{"name": "take_yes", "required": True, "default": True}],
        "nodes": [
            {"id": "route", "type": "condition", "config": {"field": "inputs.take_yes", "operator": "equals", "value": True}},
            {
                "id": "yes", "handler": "echo", "depends_on": ["route"],
                "run_if": {"field": "route.result", "operator": "equals", "value": True},
            },
            {
                "id": "no", "handler": "echo", "depends_on": ["route"],
                "run_if": {"field": "route.result", "operator": "equals", "value": False},
            },
            {"id": "join", "handler": "join", "depends_on": ["yes", "no"], "tolerate_skip": True},
            {"id": "strict_join", "handler": "join", "depends_on": ["yes", "no"]},
        ],
    }


def test_branching_skips_unselected_branch_and_join_tolerates_skip(tmp_path):
    handlers = {"echo": echo_handler, "join": join_handler}
    engine = make_engine(tmp_path, {"branching": branch_definition()}, handlers)

    run = engine.execute(engine.start("branching", {"take_yes": True})["id"])
    assert run["status"] == "completed"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["route"]["status"] == "succeeded" and steps["route"]["output"]["result"] is True
    assert steps["yes"]["status"] == "succeeded"
    assert steps["no"]["status"] == "skipped" and "分支条件未选中" in steps["no"]["error"]
    assert steps["join"]["status"] == "succeeded"
    assert steps["strict_join"]["status"] == "skipped"
    assert run["context"]["join"]["ran"] == sorted(["route", "yes"])

    run_no = engine.execute(engine.start("branching", {"take_yes": False})["id"])
    assert run_no["status"] == "completed"
    steps_no = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run_no["id"])}
    assert steps_no["yes"]["status"] == "skipped"
    assert steps_no["no"]["status"] == "succeeded"
    assert steps_no["join"]["status"] == "succeeded"


def test_retry_reuses_idempotency_key_and_failure_propagates(tmp_path):
    calls: list[tuple[int, str]] = []

    def flaky(ctx):
        calls.append((ctx.attempt, ctx.idempotency_key))
        if ctx.attempt < 2:
            raise RuntimeError("transient")
        return {"ok": True, "key": ctx.idempotency_key}

    def boom(ctx):
        raise ValueError("permanent failure")

    definitions = {
        "retry_ok": {
            "id": "retry_ok",
            "nodes": [
                {"id": "work", "handler": "flaky", "retries": 1, "retry_delay_ms": 1},
                {"id": "done", "handler": "echo", "depends_on": ["work"]},
            ],
        },
        "retry_fail": {
            "id": "retry_fail",
            "nodes": [
                {"id": "work", "handler": "boom", "retries": 2, "retry_delay_ms": 1},
                {"id": "tail", "handler": "echo", "depends_on": ["work"]},
            ],
        },
    }
    engine = make_engine(tmp_path, definitions, {"flaky": flaky, "boom": boom, "echo": echo_handler})

    run = engine.execute(engine.start("retry_ok", {})["id"])
    assert run["status"] == "completed"
    assert len(calls) == 2
    assert calls[0][0] == 1 and calls[1][0] == 2
    assert calls[0][1] == calls[1][1]  # same deterministic idempotency key across attempts
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["work"]["attempts"] == 2 and steps["work"]["status"] == "succeeded"
    assert steps["work"]["idempotency_key"] == calls[0][1]

    failed = engine.execute(engine.start("retry_fail", {})["id"])
    assert failed["status"] == "failed"
    assert "permanent failure" in (failed["error"] or "")
    field_steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, failed["id"])}
    assert field_steps["work"]["status"] == "failed" and field_steps["work"]["attempts"] == 3
    assert field_steps["tail"]["status"] == "skipped"
    events = [event["type"] for event in store.list_workflow_events(engine.db_path, failed["id"])]
    assert events.count("step_retry") == 2 and "run_failed" in events


def gate_definition():
    return {
        "id": "approval_flow",
        "name": "审批门流程",
        "inputs": [{"name": "item", "required": True}],
        "nodes": [
            {"id": "prep", "handler": "echo"},
            {
                "id": "gate",
                "type": "gate",
                "depends_on": ["prep"],
                "config": {"roles": ["legal_reviewer", "admin"], "prompt": "请审批 {prep.by}（{inputs.item}）"},
            },
            {"id": "after", "handler": "echo", "depends_on": ["gate"]},
        ],
    }


def test_gate_suspends_and_is_resumed_by_a_fresh_engine_instance(tmp_path):
    definitions = {"approval_flow": gate_definition()}
    handlers = {"echo": echo_handler}
    engine = make_engine(tmp_path, definitions, handlers)
    run = engine.execute(engine.start("approval_flow", {"item": "合同A"}, actor="alice")["id"])
    assert run["status"] == "waiting_approval" and run["waiting_node"] == "gate"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["prep"]["status"] == "succeeded"
    assert steps["gate"]["status"] == "waiting"
    assert steps["gate"]["approval"]["prompt"] == "请审批 prep（合同A）"
    assert steps["after"]["status"] == "pending"

    # A brand new engine instance against the same SQLite database (another process).
    resumed_engine = make_engine(tmp_path, definitions, handlers)
    finished = resumed_engine.decide(run["id"], approved=True, actor="legal", note="同意")
    assert finished["status"] == "completed"
    assert finished["context"]["gate"]["approved"] is True
    assert finished["context"]["gate"]["decided_by"] == "legal"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["gate"]["status"] == "succeeded"
    assert steps["after"]["status"] == "succeeded"
    events = [event["type"] for event in store.list_workflow_events(engine.db_path, run["id"])]
    assert "run_waiting_approval" in events and "gate_approved" in events and "run_resumed" in events

    # Deciding twice does not re-execute or duplicate anything.
    with pytest.raises(WorkflowStateError):
        resumed_engine.decide(run["id"], approved=True, actor="legal")


def test_gate_rejection_skips_downstream_and_cancel_stops_waiting_run(tmp_path):
    definitions = {"approval_flow": gate_definition()}
    engine = make_engine(tmp_path, definitions, {"echo": echo_handler})
    run = engine.execute(engine.start("approval_flow", {"item": "合同B"})["id"])
    rejected = engine.decide(run["id"], approved=False, actor="legal", note="不同意")
    assert rejected["status"] == "rejected"
    assert "驳回" in (rejected["error"] or "")
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["gate"]["status"] == "rejected" and steps["gate"]["approval"]["approved"] is False
    assert steps["after"]["status"] == "skipped"

    waiting = engine.execute(engine.start("approval_flow", {"item": "合同C"})["id"])
    assert waiting["status"] == "waiting_approval"
    cancelled = engine.cancel(waiting["id"], actor="alice", reason="不需要了")
    assert cancelled["status"] == "cancelled"
    cancelled_steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, waiting["id"])}
    assert cancelled_steps["gate"]["status"] == "cancelled"
    assert cancelled_steps["after"]["status"] == "cancelled"
    with pytest.raises(WorkflowStateError):
        engine.decide(waiting["id"], approved=True, actor="legal")


# ------------------------------------------------------------- API end-to-end
def test_contract_workflow_high_risk_path_end_to_end(tmp_path):
    client = make_client(tmp_path)
    health = client.get("/api/health").json()
    assert health["version"] == "1.3.0"
    automation = health["workflow_automation"]
    assert automation["enabled"] is True
    assert [item["id"] for item in automation["definitions"]] == ["contract_review"]

    definitions = client.get("/api/workflows").json()["workflows"]
    assert len(definitions) == 1
    definition = definitions[0]
    assert definition["id"] == "contract_review" and definition["node_count"] == 7
    node_types = {node["id"]: node["type"] for node in definition["nodes"]}
    assert node_types["risk_gate"] == "condition" and node_types["legal_approval"] == "gate"

    uploaded = upload_contract(client)
    assert uploaded.status_code == 200, uploaded.text
    contract_id = uploaded.json()["contract"]["id"]

    started = client.post("/api/workflows/contract_review/runs", json={"inputs": {"contract_id": contract_id}})
    assert started.status_code == 200, started.text
    run_id = started.json()["run"]["id"]
    assert started.json()["run"]["workflow_id"] == "contract_review"

    waiting = wait_run(client, run_id, {"waiting_approval", "failed"})
    assert waiting["run"]["status"] == "waiting_approval", waiting["run"].get("error")
    assert waiting["run"]["waiting_node"] == "legal_approval"
    steps = step_map(waiting)
    assert steps["parse_contract"]["status"] == "succeeded"
    assert steps["review_contract"]["status"] == "succeeded"
    assert steps["review_contract"]["output"]["findings_count"] >= 1
    assert steps["risk_gate"]["status"] == "succeeded"
    assert steps["risk_gate"]["output"]["result"] is True
    assert steps["legal_approval"]["status"] == "waiting"
    assert "审查" in steps["legal_approval"]["approval"]["prompt"]
    assert {"legal_reviewer", "approver", "admin"} <= set(steps["legal_approval"]["approval"]["roles"])
    assert steps["redline"]["status"] == "pending" and steps["fast_track"]["status"] == "pending"
    assert steps["finalize"]["status"] == "pending"

    decided = client.post(
        f"/api/workflow-runs/{run_id}/decision",
        json={"approved": True, "note": "同意按修订稿推进", "node_id": "legal_approval"},
    )
    assert decided.status_code == 200, decided.text
    finished = wait_run(client, run_id, {"completed", "failed", "rejected"})
    assert finished["run"]["status"] == "completed"
    final_steps = step_map(finished)
    assert final_steps["legal_approval"]["status"] == "succeeded"
    assert final_steps["legal_approval"]["output"]["approved"] is True
    assert final_steps["redline"]["status"] == "succeeded"
    assert final_steps["redline"]["output"]["ready"] is True
    assert final_steps["fast_track"]["status"] == "skipped"
    assert final_steps["finalize"]["status"] == "succeeded"
    assert final_steps["finalize"]["output"]["route"] == "redline"
    assert final_steps["finalize"]["output"]["redline_ready"] is True
    assert final_steps["finalize"]["output"]["review_id"] == steps["review_contract"]["output"]["review_id"]

    event_types = [event["type"] for event in finished["events"]]
    for expected in ("run_created", "run_started", "gate_opened", "run_waiting_approval", "gate_approved", "run_resumed", "run_completed"):
        assert expected in event_types
    assert event_types.count("gate_approved") == 1

    # A second decision on the finished run is rejected (409), never duplicated.
    again = client.post(f"/api/workflow-runs/{run_id}/decision", json={"approved": True})
    assert again.status_code == 409
    redline = client.get(f"/api/contracts/{contract_id}/redline.docx")
    assert redline.status_code == 200

    actions = {item["action"] for item in store.list_audit(client.app.state.settings.db_path, limit=100)}
    assert "workflow_run_started" in actions and "workflow_gate_decision" in actions


def test_contract_workflow_low_risk_fast_track_branch(tmp_path):
    client = make_client(tmp_path)
    uploaded = upload_contract(client, "software_procurement_clean.md")
    contract_id = uploaded.json()["contract"]["id"]
    started = client.post("/api/workflows/contract_review/runs", json={"inputs": {"contract_id": contract_id}})
    run_id = started.json()["run"]["id"]
    waiting = wait_run(client, run_id, {"waiting_approval", "failed"})
    assert waiting["run"]["status"] == "waiting_approval"
    steps = step_map(waiting)
    assert steps["risk_gate"]["output"]["result"] is False

    client.post(f"/api/workflow-runs/{run_id}/decision", json={"approved": True})
    finished = wait_run(client, run_id, {"completed", "failed", "rejected"})
    assert finished["run"]["status"] == "completed"
    final_steps = step_map(finished)
    assert final_steps["fast_track"]["status"] == "succeeded"
    assert final_steps["redline"]["status"] == "skipped"
    assert final_steps["finalize"]["status"] == "succeeded"
    assert final_steps["finalize"]["output"]["route"] == "fast_track"
    assert final_steps["finalize"]["output"]["fast_track"] is True


def test_workflow_idempotency_cancel_and_validation(tmp_path):
    client = make_client(tmp_path)
    contract_id = upload_contract(client).json()["contract"]["id"]
    body = {"inputs": {"contract_id": contract_id}, "idempotency_key": "review-abc-001"}
    first = client.post("/api/workflows/contract_review/runs", json=body)
    second = client.post("/api/workflows/contract_review/runs", json=body)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["run"]["id"] == second.json()["run"]["id"]
    runs = client.get("/api/workflow-runs").json()["runs"]
    assert len(runs) == 1 and runs[0]["id"] == first.json()["run"]["id"]

    run_id = first.json()["run"]["id"]
    wait_run(client, run_id, {"waiting_approval", "failed"})
    cancelled = client.post(f"/api/workflow-runs/{run_id}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["run"]["status"] == "cancelled"
    blocked = client.post(f"/api/workflow-runs/{run_id}/decision", json={"approved": True})
    assert blocked.status_code == 409

    missing = client.post("/api/workflows/contract_review/runs", json={"inputs": {}})
    assert missing.status_code == 422
    unknown = client.post("/api/workflows/nope/runs", json={"inputs": {}})
    assert unknown.status_code == 404
    assert client.get("/api/workflow-runs/wf_missing").status_code == 404
    assert client.get("/api/workflows/contract_review").json()["workflow"]["hash"]


def test_workflow_rbac_gate_roles_and_rejection(tmp_path):
    client = make_client(tmp_path, auth_required=True, seed_demo_users=True)
    alice = login(client, "alice", "alice123")
    bob = login(client, "bob", "bob123")
    legal = login(client, "legal", "legal123")

    uploaded = upload_contract(client, headers=alice)
    assert uploaded.status_code == 200, uploaded.text
    contract_id = uploaded.json()["contract"]["id"]
    started = client.post(
        "/api/workflows/contract_review/runs", headers=alice, json={"inputs": {"contract_id": contract_id}}
    )
    assert started.status_code == 200, started.text
    run_id = started.json()["run"]["id"]
    waiting = wait_run(client, run_id, {"waiting_approval", "failed"}, headers=alice)
    assert waiting["run"]["status"] == "waiting_approval"

    # The initiator (member) can see the run but cannot decide the legal gate.
    assert client.get(f"/api/workflow-runs/{run_id}", headers=alice).status_code == 200
    denied = client.post(f"/api/workflow-runs/{run_id}/decision", headers=alice, json={"approved": True})
    assert denied.status_code == 403
    assert client.get(f"/api/workflow-runs/{run_id}", headers=alice).json()["run"]["status"] == "waiting_approval"

    # Another member neither sees nor cancels someone else's run.
    assert client.get(f"/api/workflow-runs/{run_id}", headers=bob).status_code == 403
    assert client.post(f"/api/workflow-runs/{run_id}/cancel", headers=bob).status_code == 403
    assert client.get("/api/workflow-runs", headers=bob).json()["runs"] == []
    assert any(run["id"] == run_id for run in client.get("/api/workflow-runs", headers=alice).json()["runs"])

    # A legal reviewer sees the run and rejects it.
    assert client.get(f"/api/workflow-runs/{run_id}", headers=legal).status_code == 200
    rejected = client.post(
        f"/api/workflow-runs/{run_id}/decision", headers=legal, json={"approved": False, "note": "风险过高"}
    )
    assert rejected.status_code == 200, rejected.text
    detail = wait_run(client, run_id, {"rejected", "completed", "failed"}, headers=alice)
    assert detail["run"]["status"] == "rejected"
    steps = step_map(detail)
    assert steps["legal_approval"]["status"] == "rejected"
    assert steps["redline"]["status"] == "skipped" and steps["finalize"]["status"] == "skipped"
    assert steps["legal_approval"]["approval"]["actor"] == "legal"
    # Unauthenticated requests are refused when auth is enabled.
    assert client.get(f"/api/workflow-runs/{run_id}").status_code == 401
