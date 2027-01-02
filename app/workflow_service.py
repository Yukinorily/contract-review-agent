"""Workflow automation service layer (v1.2).

Wires the generic :mod:`app.workflow_engine` to concrete business handlers
(currently the contract-review workflow) and exposes run management helpers
used by the HTTP API: start, inspect, approve/reject a gate, cancel, list.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Callable

from . import contracts, store
from .config import APP_DIR, Settings
from .workflow_engine import (
    ACTIVE_RUN_STATUSES,
    DEFAULT_GATE_ROLES,
    NodeContext,
    WorkflowEngine,
    WorkflowNotFound,
    WorkflowStateError,
    public_definition,
)

WORKFLOWS_DIR = APP_DIR / "workflows"
PRIVILEGED_VIEW_ROLES = {"approver", "admin", "legal_reviewer"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ handlers
def _contract_or_raise(ctx: NodeContext) -> dict:
    contract_id = str(ctx.inputs.get("contract_id") or "").strip()
    if not contract_id:
        raise ValueError("缺少 contract_id")
    contract = store.get_contract(ctx.settings.db_path, contract_id)
    if contract is None:
        raise ValueError(f"合同不存在: {contract_id}")
    return contract


def handle_contract_parse(ctx: NodeContext) -> dict:
    contract = _contract_or_raise(ctx)
    clauses = store.get_contract_clauses(ctx.settings.db_path, contract["id"])
    playbook = contracts.load_playbook(contract["contract_type"])
    return {
        "contract_id": contract["id"],
        "filename": contract["filename"],
        "contract_type": contract["contract_type"],
        "stance": contract["stance"],
        "clause_count": len(clauses),
        "playbook_version": playbook.get("version"),
        "rule_count": len(playbook.get("rules") or []),
        "title": playbook.get("title") or contract["contract_type"],
    }


def handle_contract_review(ctx: NodeContext) -> dict:
    contract = _contract_or_raise(ctx)
    result = contracts.run_contract_review(
        ctx.settings, contract, actor=ctx.actor, force=bool(ctx.inputs.get("force"))
    )
    findings = result.get("findings") or []
    risk = {"high": 0, "medium": 0, "low": 0}
    for item in findings:
        severity = item.get("severity")
        if severity in risk:
            risk[severity] += 1
    review = result.get("review") or {}
    return {
        "review_id": review.get("id"),
        "mode": review.get("mode"),
        "status": review.get("status"),
        "findings_count": len(findings),
        "risk_counts": risk,
        "high_risk": risk["high"],
        "summary": review.get("summary") or "",
        "warning": review.get("warning"),
        "cached": bool(result.get("cached")),
    }


def handle_contract_redline(ctx: NodeContext) -> dict:
    contract = _contract_or_raise(ctx)
    content = contracts.build_redline(ctx.settings, contract, include_pending=True)
    return {
        "ready": True,
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest()[:16],
        "download": f"/api/contracts/{contract['id']}/redline.docx",
    }


def handle_contract_fast_track(ctx: NodeContext) -> dict:
    review = ctx.output_of("review_contract")
    return {
        "fast_track": True,
        "note": "未发现高风险条款，进入快速审批通道（仍须法务/审批人最终确认）",
        "findings_count": review.get("findings_count", 0),
    }


def handle_contract_finalize(ctx: NodeContext) -> dict:
    review = ctx.output_of("review_contract")
    redline = ctx.output_of("redline")
    fast = ctx.output_of("fast_track")
    risk = review.get("risk_counts") or {}
    route = "redline" if redline.get("ready") else ("fast_track" if fast.get("fast_track") else "unknown")
    conclusion = (
        f"审查完成：共发现 {review.get('findings_count', 0)} 项问题"
        f"（高 {risk.get('high', 0)} / 中 {risk.get('medium', 0)} / 低 {risk.get('low', 0)}），"
        f"模式 {review.get('mode') or '-'}；审批通过，后续路径：{route}。"
    )
    return {
        "review_id": review.get("review_id"),
        "findings_count": review.get("findings_count", 0),
        "high_risk": review.get("high_risk", 0),
        "route": route,
        "redline_ready": bool(redline.get("ready")),
        "redline_download": redline.get("download"),
        "fast_track": bool(fast.get("fast_track")),
        "conclusion": conclusion,
    }


CONTRACT_HANDLERS: dict[str, Callable[[NodeContext], dict]] = {
    "contract.parse": handle_contract_parse,
    "contract.review": handle_contract_review,
    "contract.redline": handle_contract_redline,
    "contract.fast_track": handle_contract_fast_track,
    "contract.finalize": handle_contract_finalize,
}


# -------------------------------------------------------------------- engine
def build_engine(
    settings: Settings,
    *,
    handlers: dict[str, Callable[[NodeContext], dict]] | None = None,
    definitions_dir: str | None = None,
    definitions: dict[str, dict] | None = None,
) -> WorkflowEngine:
    handler_map = dict(CONTRACT_HANDLERS)
    if handlers:
        handler_map.update(handlers)
    return WorkflowEngine(
        settings,
        definitions_dir=definitions_dir if definitions_dir is not None else WORKFLOWS_DIR,
        definitions=definitions,
        handlers=handler_map,
    )


def execute_run_safely(engine: WorkflowEngine, run_id: str) -> None:
    """Advance a run; unexpected engine errors are recorded on the run, never raised.

    Only runs in ``queued`` / ``running`` are advanced: a queued execution job
    that arrives after the run already reached a gate (e.g. a duplicate
    recovery job) must not re-enter a ``waiting_approval`` run.
    """
    try:
        current = store.get_workflow_run(engine.db_path, run_id)
        if current is None:
            return
        if current["status"] not in {"queued", "running"}:
            return
        engine.execute(run_id)
    except Exception as exc:  # noqa: BLE001 - last-resort guard for worker execution
        error = f"{type(exc).__name__}: {str(exc)[:400]}"
        try:
            store.update_workflow_run(
                engine.db_path, run_id, status="failed", error=error, finished_at=_now_iso()
            )
            store.add_workflow_event(engine.db_path, run_id, "run_failed", payload={"error": error})
        except Exception:  # noqa: BLE001 - nothing else we can do here
            pass


# Backwards-compatible alias (v1.2 name).
_execute_safely = execute_run_safely


def _enqueue_execute(settings: Settings, run_id: str, *, idempotency_key: str | None = None) -> dict:
    """Submit workflow execution to the durable job queue (P0-1)."""
    from . import job_handlers

    return job_handlers.submit(
        settings,
        job_handlers.KIND_WORKFLOW_EXECUTE,
        {"run_id": run_id},
        idempotency_key=idempotency_key,
    )


def expire_stale_gates(settings: Settings, engine: WorkflowEngine | None = None) -> list[str]:
    """Expire waiting approval gates past their TTL (called by sweeps / read paths)."""
    engine = engine or build_engine(settings)
    try:
        return engine.expire_gates()
    except Exception:  # noqa: BLE001 - expiry sweep must never break reads
        return []


def recover_interrupted(
    settings: Settings, engine: WorkflowEngine | None = None
) -> dict:
    """Startup scan (P0-2): resume runs left in ``running``/``queued`` with no live job.

    Also expires overdue approval gates. Idempotent: runs that already have a
    queued/running ``workflow.execute`` job are skipped.
    """
    engine = engine or build_engine(settings)
    expired = expire_stale_gates(settings, engine=engine)
    active_run_ids: set[str] = set()
    for job in store.list_jobs(settings.db_path, kind="workflow.execute", limit=500):
        if job["status"] in {"queued", "running"}:
            active_run_ids.add(str((job.get("payload") or {}).get("run_id") or ""))
    recovered: list[str] = []
    seen: set[str] = set()
    for status in ("running", "queued"):
        for run in store.list_workflow_runs(engine.db_path, status=status, limit=200):
            if run["id"] in active_run_ids or run["id"] in seen:
                continue
            seen.add(run["id"])
            engine.reset_for_recovery(run["id"])
            _enqueue_execute(
                settings, run["id"], idempotency_key=f"wf:{run['id']}:recover:{uuid.uuid4().hex[:8]}"
            )
            store.audit(
                settings.db_path,
                "system",
                "workflow_run_recovered",
                {"run_id": run["id"], "previous_status": status},
                "recovered",
            )
            recovered.append(run["id"])
    return {"recovered": recovered, "expired_gates": expired}


# ------------------------------------------------------------- definitions
def list_workflows(settings: Settings, engine: WorkflowEngine | None = None) -> list[dict]:
    engine = engine or build_engine(settings)
    return [public_definition(item) for item in engine.definitions().values()]


def get_workflow(settings: Settings, workflow_id: str, engine: WorkflowEngine | None = None) -> dict:
    engine = engine or build_engine(settings)
    return public_definition(engine.get_definition(workflow_id))


# ------------------------------------------------------------------ run API
def _run_summary(run: dict, workflow_names: dict[str, str]) -> dict:
    return {
        "id": run["id"],
        "workflow_id": run["workflow_id"],
        "workflow_name": workflow_names.get(run["workflow_id"], run["workflow_id"]),
        "workflow_version": run.get("workflow_version"),
        "title": run.get("title"),
        "status": run["status"],
        "created_by": run.get("created_by"),
        "created_at": run.get("created_at"),
        "updated_at": run.get("updated_at"),
        "finished_at": run.get("finished_at"),
        "waiting_node": run.get("waiting_node"),
        "current_node": run.get("current_node"),
        "error": run.get("error"),
        "inputs": run.get("inputs") or {},
    }


def start_run(
    settings: Settings,
    workflow_id: str,
    inputs: dict | None,
    *,
    actor: str = "system",
    title: str | None = None,
    idempotency_key: str | None = None,
    background: bool = True,
    engine: WorkflowEngine | None = None,
) -> dict:
    engine = engine or build_engine(settings)
    definition = engine.get_definition(workflow_id)
    normalized = engine.normalize_inputs(definition, inputs)
    key = (idempotency_key or "").strip() or None
    if key:
        existing = store.get_workflow_run_by_idempotency(engine.db_path, key)
        if existing:
            return get_run_detail(settings, existing["id"], engine=engine)
    run = engine.start(
        workflow_id, normalized, actor=actor, title=title, idempotency_key=key
    )
    store.audit(
        settings.db_path,
        actor,
        "workflow_run_started",
        {
            "run_id": run["id"],
            "workflow_id": workflow_id,
            "workflow_version": definition["version"],
            "definition_hash": definition["hash"],
            "inputs": normalized,
        },
        "queued",
    )
    if background:
        _enqueue_execute(settings, run["id"], idempotency_key=f"wf:{run['id']}:run")
    else:
        engine.execute(run["id"])
    return get_run_detail(settings, run["id"], engine=engine)


def _waiting_gate(engine: WorkflowEngine, run: dict) -> tuple[dict, dict]:
    definition = engine.get_definition(run["workflow_id"])
    steps = [step for step in store.list_workflow_steps(engine.db_path, run["id"]) if step["status"] == "waiting"]
    if not steps:
        raise WorkflowStateError("没有待处理的审批节点")
    nodes = {node["id"]: node for node in definition["nodes"]}
    gate_step = steps[0]
    return nodes.get(gate_step["node_id"]) or {}, gate_step


def can_decide_gate(user: dict | None, gate_node: dict) -> bool:
    """Anonymous demo user or roles listed in the gate config (default approver set)."""
    if not user or user.get("anonymous"):
        return True
    roles = (gate_node.get("config") or {}).get("roles") or list(DEFAULT_GATE_ROLES)
    return user.get("role") in roles


def decide_run(
    settings: Settings,
    run_id: str,
    *,
    approved: bool,
    actor: str,
    note: str | None = None,
    node_id: str | None = None,
    user: dict | None = None,
    background: bool = True,
    engine: WorkflowEngine | None = None,
    resume: bool | None = None,
) -> dict:
    engine = engine or build_engine(settings)
    expire_stale_gates(settings, engine=engine)
    run = store.get_workflow_run(engine.db_path, run_id)
    if run is None:
        raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
    if run["status"] in {"completed", "failed", "rejected", "cancelled"}:
        raise WorkflowStateError(f"运行已结束（{run['status']}），不能再审批")
    if run["status"] != "waiting_approval":
        raise WorkflowStateError(f"当前运行状态为 {run['status']}，不在等待审批")
    gate_node, gate_step = _waiting_gate(engine, run)
    if node_id and gate_step["node_id"] != node_id:
        raise WorkflowStateError(f"节点 {node_id} 当前不是等待审批的节点")
    if not can_decide_gate(user, gate_node):
        raise PermissionError("当前角色无权审批该节点")
    should_resume_inline = approved and (resume if resume is not None else not background)
    updated = engine.decide(
        run_id,
        approved=approved,
        actor=actor,
        note=note,
        node_id=gate_step["node_id"],
        resume=should_resume_inline,
    )
    store.audit(
        settings.db_path,
        actor,
        "workflow_gate_decision",
        {
            "run_id": run_id,
            "node_id": gate_step["node_id"],
            "approved": bool(approved),
            "note": (note or "")[:200],
        },
        "approved" if approved else "rejected",
    )
    if approved and not should_resume_inline:
        _enqueue_execute(settings, run_id)
    return get_run_detail(settings, run_id, engine=engine)


def cancel_run(
    settings: Settings,
    run_id: str,
    *,
    actor: str,
    reason: str = "用户取消",
    user: dict | None = None,
    engine: WorkflowEngine | None = None,
) -> dict:
    engine = engine or build_engine(settings)
    run = store.get_workflow_run(engine.db_path, run_id)
    if run is None:
        raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
    privileged = not user or user.get("anonymous") or user.get("role") in {"approver", "admin"}
    if not privileged and run.get("created_by") != (user or {}).get("username"):
        raise PermissionError("只有发起人或管理员可以取消该运行")
    engine.cancel(run_id, actor=actor, reason=reason)
    store.audit(settings.db_path, actor, "workflow_run_cancelled", {"run_id": run_id, "reason": reason}, "cancelled")
    return get_run_detail(settings, run_id, engine=engine)


def list_runs(
    settings: Settings,
    *,
    limit: int = 30,
    workflow_id: str | None = None,
    status: str | None = None,
    user: dict | None = None,
    engine: WorkflowEngine | None = None,
) -> list[dict]:
    engine = engine or build_engine(settings)
    expire_stale_gates(settings, engine=engine)
    try:
        workflows = engine.definitions()
    except Exception:  # noqa: BLE001 - a broken definition must not break listing
        workflows = {}
    names = {key: value.get("name") or key for key, value in workflows.items()}
    privileged = (
        not user
        or user.get("anonymous")
        or user.get("role") in PRIVILEGED_VIEW_ROLES
    )
    creator = None if privileged else user.get("username")
    runs = store.list_workflow_runs(
        engine.db_path, limit=limit, workflow_id=workflow_id, created_by=creator, status=status
    )
    items = []
    for run in runs:
        summary = _run_summary(run, names)
        steps = store.list_workflow_steps(engine.db_path, run["id"])
        summary["step_counts"] = {
            "total": len(steps),
            "succeeded": sum(1 for step in steps if step["status"] == "succeeded"),
            "waiting": sum(1 for step in steps if step["status"] == "waiting"),
            "skipped": sum(1 for step in steps if step["status"] == "skipped"),
            "failed": sum(1 for step in steps if step["status"] == "failed"),
            "pending": sum(1 for step in steps if step["status"] == "pending"),
        }
        summary["is_active"] = run["status"] in ACTIVE_RUN_STATUSES
        items.append(summary)
    return items


def get_run_detail(settings: Settings, run_id: str, engine: WorkflowEngine | None = None) -> dict:
    engine = engine or build_engine(settings)
    expire_stale_gates(settings, engine=engine)
    run = store.get_workflow_run(engine.db_path, run_id)
    if run is None:
        raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
    steps = store.list_workflow_steps(engine.db_path, run_id)
    events = store.list_workflow_events(engine.db_path, run_id)
    effects = [
        {key: item.get(key) for key in ("key", "node_id", "kind", "created_at")}
        for item in store.list_workflow_effects(engine.db_path, run_id)
    ]
    workflow_meta = None
    try:
        workflow_meta = public_definition(engine.get_definition(run["workflow_id"]))
    except WorkflowNotFound:
        workflow_meta = None
    return {
        "run": run,
        "steps": steps,
        "events": events,
        "effects": effects,
        "workflow": workflow_meta,
        "is_active": run["status"] in ACTIVE_RUN_STATUSES,
    }
