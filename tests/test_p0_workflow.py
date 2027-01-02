"""v1.3 P0-2: workflow hardening -- node timeouts, gate TTL expiry,
crash-recovery reset and the durable side-effect idempotency registry."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from app import store
from app.config import Settings
from app.workflow_engine import (
    WorkflowDefinitionError,
    WorkflowEngine,
    WorkflowStateError,
    validate_definition,
)


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
    }
    values.update(overrides)
    return Settings(**values)


def make_engine(tmp_path, definitions, handlers=None):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    return WorkflowEngine(settings, definitions=definitions, handlers=handlers or {}), settings


def test_node_timeout_fails_and_retries_then_run_fails(tmp_path):
    attempts = {"n": 0}

    def slow(ctx):
        attempts["n"] += 1
        time.sleep(0.4)
        return {"done": True}

    definitions = {
        "timeout_demo": {
            "id": "timeout_demo",
            "nodes": [
                {
                    "id": "slow_step",
                    "type": "task",
                    "title": "慢节点",
                    "handler": "slow",
                    "timeout_seconds": 0.08,
                    "retries": 1,
                    "retry_delay_ms": 0,
                }
            ],
        }
    }
    engine, _ = make_engine(tmp_path, definitions, {"slow": slow})
    run = engine.start("timeout_demo", {})
    final = engine.execute(run["id"])
    assert final["status"] == "failed"
    assert "超时" in (final["error"] or "")
    steps = store.list_workflow_steps(engine.db_path, run["id"])
    step = steps[0]
    assert step["status"] == "failed"
    assert step["attempts"] == 2
    assert "节点执行超时" in (step["error"] or "")
    events = [event["type"] for event in store.list_workflow_events(engine.db_path, run["id"])]
    assert "step_retry" in events and "step_failed" in events and "run_failed" in events


def test_fast_node_within_timeout_succeeds(tmp_path):
    def quick(ctx):
        return {"ok": True}

    definitions = {
        "fast_demo": {
            "id": "fast_demo",
            "nodes": [{"id": "quick", "type": "task", "handler": "quick", "timeout_seconds": 5}],
        }
    }
    engine, _ = make_engine(tmp_path, definitions, {"quick": quick})
    run = engine.start("fast_demo", {})
    final = engine.execute(run["id"])
    assert final["status"] == "completed"


def test_validation_rejects_bad_timeout_and_ttl():
    with pytest.raises(WorkflowDefinitionError):
        validate_definition(
            {"id": "bad_timeout", "nodes": [{"id": "a", "type": "task", "handler": "x", "timeout_seconds": -1}]}
        )
    with pytest.raises(WorkflowDefinitionError):
        validate_definition(
            {"id": "bad_timeout2", "nodes": [{"id": "a", "type": "task", "handler": "x", "timeout_seconds": "fast"}]}
        )
    with pytest.raises(WorkflowDefinitionError):
        validate_definition(
            {
                "id": "bad_ttl",
                "nodes": [{"id": "g", "type": "gate", "config": {"prompt": "ok?", "ttl_seconds": -5}}],
            }
        )
    good = validate_definition(
        {
            "id": "good",
            "nodes": [
                {"id": "a", "type": "task", "handler": "x", "timeout_seconds": 30},
                {"id": "g", "type": "gate", "depends_on": ["a"], "config": {"prompt": "ok?", "ttl_seconds": 60}},
            ],
        }
    )
    nodes = {node["id"]: node for node in good["nodes"]}
    assert nodes["a"]["timeout_seconds"] == 30.0
    assert nodes["g"]["ttl_seconds"] == 60.0


def test_gate_ttl_expires_and_blocks_late_approval(tmp_path):
    def echo(ctx):
        return {"ok": True}

    definitions = {
        "ttl_demo": {
            "id": "ttl_demo",
            "nodes": [
                {"id": "prep", "type": "task", "handler": "echo"},
                {
                    "id": "approve",
                    "type": "gate",
                    "title": "限时审批",
                    "depends_on": ["prep"],
                    "config": {"prompt": "限时确认：{prep.ok}", "roles": ["approver"], "ttl_seconds": 0.25},
                },
                {"id": "after", "type": "task", "handler": "echo", "depends_on": ["approve"]},
            ],
        }
    }
    engine, _ = make_engine(tmp_path, definitions, {"echo": echo})
    assert engine.expire_gates() == []
    run = engine.start("ttl_demo", {})
    waiting = engine.execute(run["id"])
    assert waiting["status"] == "waiting_approval"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["approve"]["status"] == "waiting"
    approval = steps["approve"]["approval"]
    assert approval["ttl_seconds"] == 0.25 and approval["expires_at"]

    # Not yet expired -> sweep keeps the run waiting.
    assert engine.expire_gates() == []
    time.sleep(0.35)
    expired = engine.expire_gates()
    assert expired == [run["id"]]

    final = store.get_workflow_run(engine.db_path, run["id"])
    assert final["status"] == "failed"
    assert "超时" in (final["error"] or "")
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["approve"]["status"] == "expired"
    assert steps["after"]["status"] == "skipped"
    assert "gate_expired" in {event["type"] for event in store.list_workflow_events(engine.db_path, run["id"])}

    # A late approval is rejected with a state error instead of resurrecting the run.
    with pytest.raises(WorkflowStateError):
        engine.decide(run["id"], approved=True, actor="approver")


def test_late_approval_expires_gate_inline(tmp_path):
    def echo(ctx):
        return {"ok": True}

    definitions = {
        "ttl_decide": {
            "id": "ttl_decide",
            "nodes": [
                {
                    "id": "approve",
                    "type": "gate",
                    "depends_on": [],
                    "config": {"prompt": "确认?", "ttl_seconds": 0.15},
                }
            ],
        }
    }
    engine, _ = make_engine(tmp_path, definitions, {"echo": echo})
    run = engine.start("ttl_decide", {})
    assert engine.execute(run["id"])["status"] == "waiting_approval"
    time.sleep(0.25)
    with pytest.raises(WorkflowStateError) as excinfo:
        engine.decide(run["id"], approved=True, actor="approver")
    assert "超时" in str(excinfo.value)
    assert store.get_workflow_run(engine.db_path, run["id"])["status"] == "failed"


def test_effect_registry_makes_side_effects_replay_safe(tmp_path):
    calls = {"n": 0}

    def charge(ctx):
        def action():
            calls["n"] += 1
            return {"charge_id": f"chg-{calls['n']}", "amount": 100}

        result = ctx.run_effect("payment", action)
        if ctx.attempt == 1:
            raise RuntimeError("worker crashed after paying")
        return result

    definitions = {
        "effect_demo": {
            "id": "effect_demo",
            "inputs": [{"name": "order", "required": True}],
            "nodes": [
                {"id": "pay", "type": "task", "handler": "charge", "retries": 1, "retry_delay_ms": 0},
                {"id": "ship", "type": "task", "handler": "ship", "depends_on": ["pay"]},
            ],
        }
    }
    shipped = []
    engine, _ = make_engine(
        tmp_path, definitions, {"charge": charge, "ship": lambda ctx: {"shipped": shipped.append(ctx.output_of("pay")) or 1}}
    )
    run = engine.start("effect_demo", {"order": "o-1"})
    final = engine.execute(run["id"])
    assert final["status"] == "completed"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["pay"]["status"] == "succeeded"
    assert steps["pay"]["attempts"] == 2
    # The action ran once even though the node executed two attempts.
    assert calls["n"] == 1
    assert steps["pay"]["output"] == {"charge_id": "chg-1", "amount": 100}
    assert shipped == [{"charge_id": "chg-1", "amount": 100}]
    effects = store.list_workflow_effects(engine.db_path, run["id"])
    assert len(effects) == 1 and effects[0]["kind"] == "payment" and effects[0]["node_id"] == "pay"
    # The persisted effect survives a simulated process restart.
    assert store.get_workflow_effect(engine.db_path, effects[0]["key"])["result"]["charge_id"] == "chg-1"


def test_reset_for_recovery_requeues_stuck_running_step(tmp_path):
    def echo(ctx):
        return {"ok": True}

    definitions = {
        "recover_demo": {
            "id": "recover_demo",
            "nodes": [
                {"id": "a", "type": "task", "handler": "echo"},
                {"id": "b", "type": "task", "handler": "echo", "depends_on": ["a"]},
            ],
        }
    }
    engine, _ = make_engine(tmp_path, definitions, {"echo": echo})
    run = engine.start("recover_demo", {})
    store.update_workflow_step(engine.db_path, run["id"], "a", status="running", attempts=1, started_at=None)
    store.update_workflow_run(engine.db_path, run["id"], status="running", current_node="a")

    recovered = engine.reset_for_recovery(run["id"])
    assert recovered["status"] == "queued"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["a"]["status"] == "pending" and steps["a"]["attempts"] == 0
    # The interrupted attempt was refunded, so it runs again and completes the run.
    final = engine.execute(run["id"])
    assert final["status"] == "completed"
    steps = {step["node_id"]: step for step in store.list_workflow_steps(engine.db_path, run["id"])}
    assert steps["a"]["attempts"] == 1 and steps["a"]["status"] == "succeeded"
