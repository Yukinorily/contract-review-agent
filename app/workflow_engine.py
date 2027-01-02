"""Declarative workflow automation engine (v1.2).

Design goals (borrowed from production DAG engines such as Temporal, OpenBizFlow
and AI-Workflow-Automation-Platform):

- **Workflow-as-data**: workflows are YAML/JSON definitions (nodes, edges,
  guards) validated and content-hashed; the engine itself knows nothing about
  contract review or any other domain.
- **Durable state**: every state transition is written to SQLite
  (``workflow_runs`` / ``workflow_steps`` / ``workflow_events``), so a run can be
  inspected, replayed and resumed by a different process.
- **Human-in-the-loop gates**: a ``gate`` node suspends the run in
  ``waiting_approval`` -- the wait itself is persisted, not a blocked thread --
  and an approval decision resumes execution from that node.
- **Branching**: ``condition`` nodes plus ``run_if`` guards; unselected branches
  are marked ``skipped`` and propagate downstream; join nodes must opt in with
  ``tolerate_skip: true``.
- **Retries + idempotency**: task nodes may declare ``retries`` /
  ``retry_delay_ms``; every attempt receives a deterministic
  ``idempotency_key`` derived from the run, node and upstream outputs so side
  effects can be de-duplicated.
- **Failure is a first-class outcome**: a failed node skips downstream nodes
  and marks the run ``failed`` with the original error.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from . import store, tracing
from .config import Settings

TERMINAL_RUN_STATUSES = {"completed", "failed", "rejected", "cancelled"}
ACTIVE_RUN_STATUSES = {"queued", "running", "waiting_approval"}
TERMINAL_STEP_STATUSES = {"succeeded", "failed", "skipped", "rejected", "cancelled", "expired"}
NODE_TYPES = {"task", "condition", "gate"}
DEFAULT_GATE_ROLES = ("legal_reviewer", "approver", "admin")
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,48}$")
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_\-]+)*)\}")
_OPERATORS = {
    "equals", "not_equals", "gt", "gte", "lt", "lte", "in", "not_in",
    "contains", "exists", "truthy", "not_truthy",
}


class WorkflowError(ValueError):
    """Base error for workflow definition / execution problems."""


class WorkflowDefinitionError(WorkflowError):
    """Invalid or cyclic workflow definition."""


class WorkflowNotFound(WorkflowError):
    """Run or workflow id does not exist."""


class WorkflowStateError(WorkflowError):
    """The run is not in a state that allows the requested transition."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------- helpers
def resolve_path(scope: Any, path: str) -> Any:
    """Resolve a dotted path such as ``review_contract.risk_counts.high``."""
    if not isinstance(path, str) or not path.strip():
        raise KeyError(str(path))
    current = scope
    for part in path.strip().split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, (list, tuple)) and part.lstrip("-").isdigit():
            index = int(part)
            if -len(current) <= index < len(current):
                current = current[index]
            else:
                raise KeyError(path)
        else:
            raise KeyError(path)
    return current


def render_template(text: str, scope: Any) -> str:
    """Render ``{dotted.path}`` placeholders; a missing path raises KeyError."""

    def _replace(match: re.Match) -> str:
        value = resolve_path(scope, match.group(1))
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "-"
        return str(value)

    return _PLACEHOLDER_RE.sub(_replace, str(text or ""))


def evaluate_condition(config: dict, scope: Any) -> dict:
    """Evaluate a condition / guard mapping against the run scope.

    Returns ``{"result": bool, "field": ..., "operator": ..., "actual": ...}``.
    Missing fields raise KeyError unless the operator is ``exists`` / ``truthy``
    / ``not_truthy``.
    """
    field_name = str(config.get("field") or "").strip()
    operator = str(config.get("operator") or "equals").strip().lower()
    expected = config.get("value")
    if operator not in _OPERATORS:
        raise WorkflowError(f"不支持的条件运算符: {operator}")
    try:
        actual = resolve_path(scope, field_name)
        found = True
    except KeyError:
        actual, found = None, False
    if operator == "exists":
        result = found
    elif operator == "truthy":
        result = found and bool(actual)
    elif operator == "not_truthy":
        result = not (found and bool(actual))
    elif not found:
        raise KeyError(f"条件字段不存在: {field_name}")
    elif operator == "equals":
        result = actual == expected
    elif operator == "not_equals":
        result = actual != expected
    elif operator in {"gt", "gte", "lt", "lte"}:
        try:
            left, right = float(actual), float(expected)
        except (TypeError, ValueError) as exc:
            raise WorkflowError(f"数值比较失败: {field_name}={actual!r} vs {expected!r}") from exc
        result = {
            "gt": left > right,
            "gte": left >= right,
            "lt": left < right,
            "lte": left <= right,
        }[operator]
    elif operator == "in":
        result = actual in (expected if isinstance(expected, (list, tuple, set, str)) else [expected])
    elif operator == "not_in":
        result = actual not in (expected if isinstance(expected, (list, tuple, set, str)) else [expected])
    elif operator == "contains":
        try:
            result = expected in actual
        except TypeError:
            result = False
    else:  # pragma: no cover - guarded by _OPERATORS
        raise WorkflowError(f"不支持的条件运算符: {operator}")
    return {
        "result": bool(result),
        "field": field_name,
        "operator": operator,
        "actual": actual if found else None,
    }


def topological_order(nodes: list[dict]) -> list[str]:
    """Kahn topological sort; raises WorkflowDefinitionError on cycles."""
    ids = [node["id"] for node in nodes]
    index = {node_id: position for position, node_id in enumerate(ids)}
    indegree = {node_id: 0 for node_id in ids}
    children: dict[str, list[str]] = {node_id: [] for node_id in ids}
    for node in nodes:
        for dep in node.get("depends_on") or []:
            if dep not in index:
                raise WorkflowDefinitionError(f"节点 {node['id']} 依赖了不存在的节点 {dep}")
            if dep == node["id"]:
                raise WorkflowDefinitionError(f"节点 {node['id']} 不能依赖自身")
            indegree[node["id"]] += 1
            children[dep].append(node["id"])
    ready = [node_id for node_id in ids if indegree[node_id] == 0]
    order: list[str] = []
    while ready:
        ready.sort(key=lambda item: index[item])
        current = ready.pop(0)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if len(order) != len(ids):
        cyclic = [node_id for node_id in ids if node_id not in set(order)]
        raise WorkflowDefinitionError(f"工作流定义存在环: {', '.join(cyclic)}")
    return order


def validate_definition(raw: dict, *, source: str = "") -> dict:
    """Validate and normalize a workflow definition; returns a new dict."""
    if not isinstance(raw, dict):
        raise WorkflowDefinitionError("工作流定义必须是对象")
    workflow_id = str(raw.get("id") or "").strip()
    if not _ID_RE.match(workflow_id):
        raise WorkflowDefinitionError("工作流 id 只允许小写字母开头的 [a-z0-9_]，长度 1-49")
    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise WorkflowDefinitionError("工作流必须至少包含一个节点")
    nodes: list[dict] = []
    seen: set[str] = set()
    for position, item in enumerate(raw_nodes):
        if not isinstance(item, dict):
            raise WorkflowDefinitionError(f"第 {position + 1} 个节点必须是对象")
        node_id = str(item.get("id") or "").strip()
        if not _ID_RE.match(node_id):
            raise WorkflowDefinitionError(f"节点 id 不合法: {node_id!r}")
        if node_id in seen:
            raise WorkflowDefinitionError(f"节点 id 重复: {node_id}")
        seen.add(node_id)
        node_type = str(item.get("type") or "task").strip().lower()
        if node_type not in NODE_TYPES:
            raise WorkflowDefinitionError(f"节点 {node_id} 类型不支持: {node_type}")
        depends_on = item.get("depends_on") or []
        if not isinstance(depends_on, list) or any(not isinstance(dep, str) for dep in depends_on):
            raise WorkflowDefinitionError(f"节点 {node_id} 的 depends_on 必须是字符串列表")
        run_if = item.get("run_if")
        if run_if is not None:
            if not isinstance(run_if, dict) or not str(run_if.get("field") or "").strip():
                raise WorkflowDefinitionError(f"节点 {node_id} 的 run_if 需要 field/operator/value")
            operator = str(run_if.get("operator") or "equals").lower()
            if operator not in _OPERATORS:
                raise WorkflowDefinitionError(f"节点 {node_id} 的 run_if 运算符不支持: {operator}")
            run_if = {"field": str(run_if["field"]), "operator": operator, "value": run_if.get("value")}
        config = item.get("config") or {}
        if not isinstance(config, dict):
            raise WorkflowDefinitionError(f"节点 {node_id} 的 config 必须是对象")
        handler = item.get("handler")
        if node_type == "task" and not (isinstance(handler, str) and handler.strip()):
            raise WorkflowDefinitionError(f"task 节点 {node_id} 需要 handler")
        if node_type == "condition":
            if not str(config.get("field") or "").strip():
                raise WorkflowDefinitionError(f"condition 节点 {node_id} 需要 config.field")
            if str(config.get("operator") or "equals").lower() not in _OPERATORS:
                raise WorkflowDefinitionError(f"condition 节点 {node_id} 的运算符不支持")
        roles = config.get("roles")
        if roles is not None and (not isinstance(roles, list) or any(not isinstance(r, str) for r in roles)):
            raise WorkflowDefinitionError(f"节点 {node_id} 的 config.roles 必须是字符串列表")
        retries = item.get("retries", 0)
        retry_delay_ms = item.get("retry_delay_ms", 0)
        if not isinstance(retries, int) or not 0 <= retries <= 5:
            raise WorkflowDefinitionError(f"节点 {node_id} 的 retries 需要是 0-5 的整数")
        if not isinstance(retry_delay_ms, int) or not 0 <= retry_delay_ms <= 30000:
            raise WorkflowDefinitionError(f"节点 {node_id} 的 retry_delay_ms 需要是 0-30000 的整数")
        timeout_seconds = item.get("timeout_seconds", 0) or 0
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0 <= timeout_seconds <= 3600:
            raise WorkflowDefinitionError(f"节点 {node_id} 的 timeout_seconds 需要是 0-3600 的数字（0 表示不限制）")
        ttl_seconds = 0
        if node_type == "gate":
            ttl_seconds = config.get("ttl_seconds", 0) or 0
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or not 0 <= ttl_seconds <= 604800:
                raise WorkflowDefinitionError(f"审批门 {node_id} 的 config.ttl_seconds 需要是 0-604800 的数字（0 表示不超时）")
        nodes.append(
            {
                "id": node_id,
                "type": node_type,
                "title": str(item.get("title") or node_id),
                "description": str(item.get("description") or ""),
                "depends_on": list(dict.fromkeys(depends_on)),
                "run_if": run_if,
                "tolerate_skip": bool(item.get("tolerate_skip", False)),
                "retries": retries,
                "retry_delay_ms": retry_delay_ms,
                "timeout_seconds": float(timeout_seconds),
                "ttl_seconds": float(ttl_seconds),
                "handler": str(handler).strip() if handler else None,
                "config": config,
            }
        )
    order = topological_order(nodes)
    inputs_spec: list[dict] = []
    for item in raw.get("inputs") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise WorkflowDefinitionError("inputs 条目需要 name")
        spec = {
            "name": str(item["name"]).strip(),
            "label": str(item.get("label") or item["name"]),
            "required": bool(item.get("required", False)),
            "type": str(item.get("type") or "string"),
        }
        if "default" in item:
            spec["default"] = item["default"]
        inputs_spec.append(spec)
    definition = {
        "id": workflow_id,
        "name": str(raw.get("name") or workflow_id),
        "version": str(raw.get("version") or "r1"),
        "description": str(raw.get("description") or ""),
        "inputs": inputs_spec,
        "nodes": nodes,
        "order": order,
        "source": source,
    }
    canonical = json.dumps(
        {key: definition[key] for key in ("id", "version", "inputs", "nodes")},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    definition["hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return definition


def load_definitions(directory: Path | str | None) -> dict[str, dict]:
    """Load every ``*.yaml`` / ``*.yml`` / ``*.json`` definition in a directory."""
    definitions: dict[str, dict] = {}
    if not directory:
        return definitions
    folder = Path(directory)
    if not folder.exists():
        return definitions
    for path in sorted(folder.iterdir()):
        suffix = path.suffix.lower()
        if suffix not in {".yaml", ".yml", ".json"}:
            continue
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
        definition = validate_definition(raw, source=path.name)
        if definition["id"] in definitions:
            raise WorkflowDefinitionError(f"工作流 id 重复: {definition['id']} ({path.name})")
        definitions[definition["id"]] = definition
    return definitions


def public_definition(definition: dict) -> dict:
    """Definition view returned by the API (includes derived topology)."""
    return {
        "id": definition["id"],
        "name": definition["name"],
        "version": definition["version"],
        "description": definition["description"],
        "hash": definition["hash"],
        "source": definition.get("source") or "",
        "inputs": definition["inputs"],
        "order": definition["order"],
        "node_count": len(definition["nodes"]),
        "nodes": [
            {
                "id": node["id"],
                "type": node["type"],
                "title": node["title"],
                "description": node["description"],
                "depends_on": node["depends_on"],
                "has_guard": node["run_if"] is not None,
                "tolerate_skip": node["tolerate_skip"],
                "retries": node["retries"],
                "timeout_seconds": node.get("timeout_seconds", 0),
                "ttl_seconds": node.get("ttl_seconds", 0),
                "handler": node["handler"],
            }
            for node in definition["nodes"]
        ],
    }


def _shift_iso(started_at: str, seconds: float) -> str:
    try:
        base = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except ValueError:
        base = datetime.now(timezone.utc)
    return (base + timedelta(seconds=float(seconds))).isoformat(timespec="milliseconds")


def _call_with_timeout(handler: Callable[[Any], Any], context: Any, timeout_seconds: float) -> Any:
    """Run ``handler(context)`` and raise TimeoutError if it exceeds the budget.

    Python threads cannot be forcibly killed, so on timeout the calling attempt
    is failed (and may be retried) while the abandoned thread is left as a daemon;
    handlers with side effects should wrap them in ``ctx.run_effect`` so a late
    completion cannot duplicate work.
    """
    if not timeout_seconds or timeout_seconds <= 0:
        return handler(context)
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = handler(context)
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            box["error"] = exc

    worker = threading.Thread(target=_target, name=f"wf-node-{context.node.get('id')}", daemon=True)
    worker.start()
    worker.join(float(timeout_seconds))
    if worker.is_alive():
        raise TimeoutError(f"节点执行超时: 超过 {int(timeout_seconds)} 秒")
    if "error" in box:
        raise box["error"]
    return box.get("result")


@dataclass
class NodeContext:
    """Execution context handed to task handlers."""

    engine: "WorkflowEngine"
    settings: Settings
    run: dict
    node: dict
    inputs: dict
    outputs: dict
    idempotency_key: str
    actor: str = "system"
    attempt: int = 1
    extra: dict = field(default_factory=dict)

    def output_of(self, node_id: str) -> dict:
        value = self.outputs.get(node_id)
        return value if isinstance(value, dict) else {}

    def effect_key(self, kind: str) -> str:
        return f"{self.idempotency_key}:{kind}"

    def run_effect(self, kind: str, action: Callable[[], dict]) -> dict:
        """Run a side effect at most once per (run, node, upstream outputs, kind).

        The result is persisted in ``workflow_effects`` before returning. A retry
        (same attempt or after a crash/restart) reuses the recorded result instead
        of invoking ``action`` again, giving durable idempotency for side effects
        such as creating a ticket or posting an approval.
        """
        key = self.effect_key(kind)
        existing = store.get_workflow_effect(self.engine.db_path, key)
        if existing is not None:
            return existing.get("result") if isinstance(existing.get("result"), dict) else {}
        result = action()
        if result is None:
            result = {}
        if not isinstance(result, dict):
            result = {"value": result}
        stored = store.record_workflow_effect(
            self.engine.db_path, key, str(self.run.get("id") or ""), self.node["id"], kind, result
        )
        value = stored.get("result")
        return value if isinstance(value, dict) else result


class WorkflowEngine:
    """SQLite-backed DAG workflow engine with durable gates and retries."""

    def __init__(
        self,
        settings: Settings,
        *,
        definitions_dir: Path | str | None = None,
        definitions: dict[str, dict] | None = None,
        handlers: dict[str, Callable[[NodeContext], dict]] | None = None,
    ) -> None:
        self.settings = settings
        self.db_path = Path(settings.db_path)
        self.definitions_dir = Path(definitions_dir) if definitions_dir else None
        self._inline_definitions = {
            key: validate_definition(value, source="inline") for key, value in (definitions or {}).items()
        }
        self.handlers = dict(handlers or {})

    # ------------------------------------------------------------ definitions
    def definitions(self) -> dict[str, dict]:
        definitions = load_definitions(self.definitions_dir)
        definitions.update(self._inline_definitions)
        return definitions

    def get_definition(self, workflow_id: str) -> dict:
        definition = self.definitions().get(str(workflow_id or ""))
        if definition is None:
            raise WorkflowNotFound(f"工作流不存在: {workflow_id}")
        return definition

    def normalize_inputs(self, definition: dict, inputs: dict | None) -> dict:
        provided = dict(inputs or {})
        normalized: dict = {}
        for spec in definition.get("inputs") or []:
            name = spec["name"]
            if name in provided and provided[name] is not None:
                normalized[name] = provided[name]
            elif "default" in spec:
                normalized[name] = spec["default"]
            else:
                normalized[name] = None
            if spec.get("required") and normalized[name] in (None, ""):
                raise WorkflowError(f"缺少必填输入: {spec.get('label') or name}")
        for key, value in provided.items():
            normalized.setdefault(key, value)
        return normalized

    # ------------------------------------------------------------------ start
    def start(
        self,
        workflow_id: str,
        inputs: dict | None = None,
        *,
        actor: str = "system",
        title: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        definition = self.get_definition(workflow_id)
        normalized = self.normalize_inputs(definition, inputs)
        key = (idempotency_key or "").strip() or None
        if key:
            existing = store.get_workflow_run_by_idempotency(self.db_path, key)
            if existing:
                return existing
        run_id = "wf_" + uuid.uuid4().hex[:12]
        run = store.create_workflow_run(
            self.db_path,
            {
                "id": run_id,
                "workflow_id": definition["id"],
                "workflow_version": definition["version"],
                "definition_hash": definition["hash"],
                "title": (title or definition["name"])[:160],
                "inputs": normalized,
                "created_by": actor,
                "idempotency_key": key,
            },
        )
        for seq, node in enumerate(definition["nodes"]):
            store.create_workflow_step(
                self.db_path,
                run_id,
                node["id"],
                node["type"],
                node["title"],
                seq,
                {"depends_on": node["depends_on"], "run_if": node.get("run_if")},
            )
        store.add_workflow_event(
            self.db_path,
            run_id,
            "run_created",
            payload={"workflow_id": definition["id"], "version": definition["version"], "hash": definition["hash"]},
        )
        return run

    # ---------------------------------------------------------------- execute
    def execute(self, run_id: str) -> dict:
        """Advance a run until it completes, fails, is rejected or waits at a gate."""
        run = store.get_workflow_run(self.db_path, run_id)
        if run is None:
            raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
        if run["status"] in TERMINAL_RUN_STATUSES:
            return run
        definition = self.get_definition(run["workflow_id"])
        nodes = {node["id"]: node for node in definition["nodes"]}
        order = definition["order"]
        previous_status = run["status"]
        for seq, node_id in enumerate(order):
            if store.get_workflow_step(self.db_path, run_id, node_id) is None:
                node = nodes[node_id]
                store.create_workflow_step(
                    self.db_path, run_id, node_id, node["type"], node["title"], seq,
                    {"depends_on": node["depends_on"], "run_if": node.get("run_if")},
                )
        outputs: dict[str, dict] = {}
        for step in store.list_workflow_steps(self.db_path, run_id):
            if step["status"] == "succeeded" and isinstance(step.get("output"), dict):
                outputs[step["node_id"]] = step["output"]
        store.update_workflow_run(
            self.db_path, run_id, status="running", waiting_node=None, current_node=None, error=None
        )
        store.add_workflow_event(
            self.db_path,
            run_id,
            "run_resumed" if previous_status != "queued" else "run_started",
        )
        max_loops = len(order) * 4 + 16
        for _ in range(max_loops):
            progressed = False
            for node_id in order:
                node = nodes[node_id]
                step = store.get_workflow_step(self.db_path, run_id, node_id)
                if step is None or step["status"] != "pending":
                    continue
                dep_states = {
                    dep: (store.get_workflow_step(self.db_path, run_id, dep) or {}).get("status", "pending")
                    for dep in node["depends_on"]
                }
                if any(state in {"pending", "running"} for state in dep_states.values()):
                    continue
                if any(state == "waiting" for state in dep_states.values()):
                    return self._suspend(run_id, node_id)
                if any(state in {"failed", "rejected", "cancelled"} for state in dep_states.values()):
                    self._skip_step(run_id, node, "上游节点未成功")
                    progressed = True
                    break
                guard = node.get("run_if")
                if guard:
                    try:
                        allowed = evaluate_condition(guard, self._scope(run, outputs))["result"]
                    except (KeyError, WorkflowError):
                        allowed = False
                    if not allowed:
                        self._skip_step(run_id, node, "分支条件未选中")
                        progressed = True
                        break
                else:
                    skipped = [dep for dep, state in dep_states.items() if state == "skipped"]
                    if skipped and not node["tolerate_skip"]:
                        self._skip_step(run_id, node, "上游节点被跳过")
                        progressed = True
                        break
                    if dep_states and node["tolerate_skip"] and len(skipped) == len(dep_states):
                        self._skip_step(run_id, node, "所有上游节点均被跳过")
                        progressed = True
                        break
                outcome = self._execute_node(run_id, run, node, outputs)
                progressed = True
                if outcome == "waiting":
                    return self._suspend(run_id, node_id)
                if outcome == "failed":
                    return self._finalize_failed(run_id, node_id, order)
                break
            if not progressed:
                break
        return self._finalize_completed(run_id, order)

    # ------------------------------------------------------------------ gates
    def decide(
        self,
        run_id: str,
        *,
        approved: bool,
        actor: str,
        note: str | None = None,
        node_id: str | None = None,
        resume: bool = True,
    ) -> dict:
        """Approve or reject a suspended gate.

        With ``resume=True`` (default) an approval continues executing the DAG
        inline; with ``resume=False`` the caller is responsible for calling
        :meth:`execute` afterwards (used to resume on a background thread).
        """
        run = store.get_workflow_run(self.db_path, run_id)
        if run is None:
            raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
        if run["status"] != "waiting_approval":
            raise WorkflowStateError(f"当前运行状态为 {run['status']}，不在等待审批")
        waiting = [step for step in store.list_workflow_steps(self.db_path, run_id) if step["status"] == "waiting"]
        if node_id:
            waiting = [step for step in waiting if step["node_id"] == node_id]
        if not waiting:
            raise WorkflowStateError("没有待处理的审批节点")
        step = waiting[0]
        approval_meta = step.get("approval") or {}
        expires_at = approval_meta.get("expires_at")
        if expires_at:
            try:
                expired = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) <= datetime.now(timezone.utc)
            except ValueError:
                expired = False
            if expired:
                self._expire_gate(run_id, step, expires_at)
                raise WorkflowStateError(f"审批节点 {step['node_id']} 已超时过期（{expires_at}）")
        prompt = approval_meta.get("prompt") or ""
        now = _now_iso()
        decision = {
            "approved": bool(approved),
            "actor": actor,
            "note": (note or "")[:500],
            "decided_at": now,
            "prompt": prompt,
        }
        duration = 0.0
        if step.get("started_at"):
            try:
                started = datetime.fromisoformat(str(step["started_at"]))
                duration = max(0.0, round((datetime.now(timezone.utc) - started).total_seconds() * 1000, 1))
            except ValueError:
                duration = 0.0
        if approved:
            output = {"approved": True, "decided_by": actor, "note": decision["note"]}
            store.update_workflow_step(
                self.db_path, run_id, step["node_id"],
                status="succeeded", output_json=output, approval_json=decision,
                finished_at=now, duration_ms=duration,
            )
            context = dict(run.get("context") or {})
            context[step["node_id"]] = output
            # While resuming inline keep the status as waiting_approval so execute()
            # records the correct ``run_resumed`` event; otherwise mark it running.
            store.update_workflow_run(
                self.db_path, run_id,
                status="waiting_approval" if resume else "running",
                waiting_node=None, context_json=context,
            )
            store.add_workflow_event(
                self.db_path, run_id, "gate_approved", step["node_id"],
                {"actor": actor, "note": decision["note"]},
            )
            if not resume:
                return store.get_workflow_run(self.db_path, run_id) or run
            return self.execute(run_id)
        store.update_workflow_step(
            self.db_path, run_id, step["node_id"],
            status="rejected", output_json={"approved": False, "decided_by": actor, "note": decision["note"]},
            approval_json=decision, finished_at=now, duration_ms=duration,
        )
        store.add_workflow_event(
            self.db_path, run_id, "gate_rejected", step["node_id"],
            {"actor": actor, "note": decision["note"]},
        )
        for pending in store.list_workflow_steps(self.db_path, run_id):
            if pending["status"] == "pending":
                store.update_workflow_step(
                    self.db_path, run_id, pending["node_id"],
                    status="skipped", error="审批被驳回，流程终止", finished_at=now,
                )
                store.add_workflow_event(
                    self.db_path, run_id, "step_skipped", pending["node_id"],
                    {"reason": "审批被驳回，流程终止"},
                )
        store.update_workflow_run(
            self.db_path, run_id, status="rejected", waiting_node=None, current_node=None,
            error=f"审批节点 {step['node_id']} 被 {actor} 驳回", finished_at=now,
        )
        store.add_workflow_event(
            self.db_path, run_id, "run_rejected", step["node_id"],
            {"actor": actor, "note": decision["note"]},
        )
        return store.get_workflow_run(self.db_path, run_id) or run

    def expire_gates(self, *, now: datetime | None = None) -> list[str]:
        """Fail runs whose approval gate passed its TTL; returns expired run ids.

        Called by the worker sweep and by read paths (list/detail) so that a
        waiting run never lingers past its deadline even without background load.
        """
        current = now or datetime.now(timezone.utc)
        expired_runs: list[str] = []
        for run in store.list_workflow_runs(self.db_path, status="waiting_approval", limit=500):
            steps = store.list_workflow_steps(self.db_path, run["id"])
            for step in steps:
                if step["status"] != "waiting":
                    continue
                expires_at = (step.get("approval") or {}).get("expires_at")
                if not expires_at:
                    continue
                try:
                    deadline = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if deadline <= current:
                    self._expire_gate(run["id"], step, expires_at)
                    expired_runs.append(run["id"])
                    break
        return expired_runs

    def _expire_gate(self, run_id: str, step: dict, expires_at: str) -> None:
        """Terminal state for a gate whose TTL elapsed: step expired, run failed."""
        now = _now_iso()
        approval = dict(step.get("approval") or {})
        approval["expired_at"] = now
        store.update_workflow_step(
            self.db_path, run_id, step["node_id"],
            status="expired", error=f"审批超时未处理（截止 {expires_at}）",
            approval_json=approval, finished_at=now,
        )
        store.add_workflow_event(
            self.db_path, run_id, "gate_expired", step["node_id"], {"expires_at": expires_at}
        )
        definition = self.get_definition(
            (store.get_workflow_run(self.db_path, run_id) or {}).get("workflow_id") or ""
        )
        self._skip_pending(run_id, definition["order"], f"审批节点 {step['node_id']} 超时，流程终止")
        error = f"审批节点 {step['node_id']} 超时未处理（截止 {expires_at}）"
        store.update_workflow_run(
            self.db_path, run_id, status="failed", waiting_node=None, current_node=None,
            error=error[:500], finished_at=now,
        )
        store.add_workflow_event(self.db_path, run_id, "run_failed", step["node_id"], {"error": error[:400]})

    def reset_for_recovery(self, run_id: str) -> dict | None:
        """Put an interrupted run (status running/queued) back into a runnable state.

        Steps stuck in ``running`` are reset to ``pending`` (attempt counters are
        preserved; ``ctx.run_effect`` dedupes side effects). Returns the run or
        ``None`` when it is no longer active.
        """
        run = store.get_workflow_run(self.db_path, run_id)
        if run is None:
            return None
        if run["status"] not in {"queued", "running"}:
            return run
        now = _now_iso()
        for step in store.list_workflow_steps(self.db_path, run_id):
            if step["status"] == "running":
                # The interrupted attempt did not fail on its own, so refund it
                # rather than burning the retry budget (side effects are deduped
                # by ``ctx.run_effect``).
                store.update_workflow_step(
                    self.db_path, run_id, step["node_id"],
                    status="pending", attempts=max(0, int(step.get("attempts") or 0) - 1),
                    error=None, finished_at=None,
                )
        store.update_workflow_run(self.db_path, run_id, status="queued", current_node=None)
        store.add_workflow_event(self.db_path, run_id, "run_recovery_scheduled", payload={"at": now})
        return store.get_workflow_run(self.db_path, run_id)

    def cancel(self, run_id: str, *, actor: str = "system", reason: str = "已取消") -> dict:
        run = store.get_workflow_run(self.db_path, run_id)
        if run is None:
            raise WorkflowNotFound(f"工作流运行不存在: {run_id}")
        if run["status"] in TERMINAL_RUN_STATUSES:
            raise WorkflowStateError(f"运行已结束（{run['status']}），无法取消")
        now = _now_iso()
        for step in store.list_workflow_steps(self.db_path, run_id):
            if step["status"] in {"pending", "waiting", "running"}:
                store.update_workflow_step(
                    self.db_path, run_id, step["node_id"],
                    status="cancelled", error=reason, finished_at=now,
                )
        store.update_workflow_run(
            self.db_path, run_id, status="cancelled", waiting_node=None, current_node=None,
            error=reason, finished_at=now,
        )
        store.add_workflow_event(self.db_path, run_id, "run_cancelled", payload={"actor": actor, "reason": reason})
        return store.get_workflow_run(self.db_path, run_id) or run

    # -------------------------------------------------------------- internals
    @staticmethod
    def _scope(run: dict, outputs: dict) -> dict:
        return {"inputs": run.get("inputs") or {}, **outputs}

    @staticmethod
    def _idempotency_key(run_id: str, node: dict, outputs: dict) -> str:
        deps = {dep: outputs.get(dep) for dep in node.get("depends_on") or []}
        raw = json.dumps(
            {"run": run_id, "node": node["id"], "deps": deps},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def _execute_node(self, run_id: str, run: dict, node: dict, outputs: dict) -> str:
        node_type = node["type"]
        started = time.perf_counter()
        started_at = _now_iso()
        if node_type == "gate":
            config = node.get("config") or {}
            scope = self._scope(run, outputs)
            template = str(config.get("prompt") or f"请审批节点：{node['title']}")
            try:
                prompt = render_template(template, scope)
            except KeyError as exc:
                return self._fail_step(run_id, node, f"审批提示模板字段不存在: {exc}", started)
            roles = [str(role) for role in (config.get("roles") or DEFAULT_GATE_ROLES)]
            approval = {"prompt": prompt, "roles": roles, "opened_at": started_at}
            ttl = float(node.get("ttl_seconds") or 0)
            if ttl > 0:
                approval["ttl_seconds"] = ttl
                approval["expires_at"] = (
                    datetime.now(timezone.utc) + timedelta(seconds=ttl)
                ).isoformat(timespec="milliseconds")
            store.update_workflow_step(
                self.db_path, run_id, node["id"], status="waiting", approval_json=approval, started_at=started_at
            )
            store.add_workflow_event(
                self.db_path, run_id, "gate_opened", node["id"],
                {"prompt": prompt, "roles": roles, "expires_at": approval.get("expires_at")},
            )
            return "waiting"
        if node_type == "condition":
            try:
                output = evaluate_condition(node.get("config") or {}, self._scope(run, outputs))
            except (KeyError, WorkflowError) as exc:
                return self._fail_step(run_id, node, str(exc), started)
            self._succeed_step(run_id, node, output, outputs, started, started_at)
            return "succeeded"
        handler_name = node.get("handler") or ""
        handler = self.handlers.get(handler_name)
        max_attempts = 1 + max(0, int(node.get("retries") or 0))
        delay = max(0, int(node.get("retry_delay_ms") or 0)) / 1000.0
        step = store.get_workflow_step(self.db_path, run_id, node["id"]) or {}
        attempts = int(step.get("attempts") or 0)
        idempotency_key = self._idempotency_key(run_id, node, outputs)
        store.update_workflow_step(self.db_path, run_id, node["id"], idempotency_key=idempotency_key)
        context = NodeContext(
            engine=self,
            settings=self.settings,
            run=run,
            node=node,
            inputs=run.get("inputs") or {},
            outputs=outputs,
            idempotency_key=idempotency_key,
            actor=run.get("created_by") or "system",
        )
        last_error = "未知错误"
        while attempts < max_attempts:
            attempts += 1
            context.attempt = attempts
            store.update_workflow_step(
                self.db_path, run_id, node["id"], status="running", attempts=attempts, started_at=started_at, error=None
            )
            store.update_workflow_run(self.db_path, run_id, current_node=node["id"])
            store.add_workflow_event(
                self.db_path, run_id, "step_started", node["id"],
                {"attempt": attempts, "handler": handler_name, "idempotency_key": idempotency_key},
            )
            try:
                if handler is None:
                    raise WorkflowError(f"未注册的节点处理器: {handler_name or '(empty)'}")
                with tracing.span(
                    self.settings,
                    "workflow.node",
                    {
                        "wf.run_id": run_id,
                        "wf.node": node["id"],
                        "wf.node_type": node_type,
                        "wf.attempt": attempts,
                        "wf.idempotency_key": idempotency_key,
                    },
                ):
                    output = _call_with_timeout(handler, context, node.get("timeout_seconds") or 0)
                if output is None:
                    output = {}
                if not isinstance(output, dict):
                    output = {"value": output}
                self._succeed_step(run_id, node, output, outputs, started, started_at)
                return "succeeded"
            except Exception as exc:  # noqa: BLE001 - recorded on the step, never crashes the run
                last_error = f"{type(exc).__name__}: {str(exc)[:400]}"
                store.add_workflow_event(
                    self.db_path, run_id, "step_retry" if attempts < max_attempts else "step_failed",
                    node["id"], {"attempt": attempts, "error": last_error},
                )
                if attempts < max_attempts:
                    store.update_workflow_step(self.db_path, run_id, node["id"], error=last_error)
                    if delay:
                        time.sleep(delay)
                    continue
        return self._fail_step(run_id, node, last_error, started)

    def _succeed_step(self, run_id: str, node: dict, output: dict, outputs: dict, started: float, started_at: str) -> None:
        duration = round((time.perf_counter() - started) * 1000, 1)
        store.update_workflow_step(
            self.db_path, run_id, node["id"],
            status="succeeded", output_json=output, error=None,
            started_at=started_at, finished_at=_now_iso(), duration_ms=duration,
        )
        outputs[node["id"]] = output
        store.update_workflow_run(self.db_path, run_id, context_json=outputs, current_node=None)
        store.add_workflow_event(
            self.db_path, run_id, "step_succeeded", node["id"], {"duration_ms": duration}
        )

    def _fail_step(self, run_id: str, node: dict, error: str, started: float) -> str:
        duration = round((time.perf_counter() - started) * 1000, 1)
        store.update_workflow_step(
            self.db_path, run_id, node["id"],
            status="failed", error=error[:500], finished_at=_now_iso(), duration_ms=duration,
        )
        store.add_workflow_event(self.db_path, run_id, "step_failed", node["id"], {"error": error[:400]})
        return "failed"

    def _skip_step(self, run_id: str, node: dict, reason: str) -> None:
        store.update_workflow_step(
            self.db_path, run_id, node["id"], status="skipped", error=reason, finished_at=_now_iso()
        )
        store.add_workflow_event(self.db_path, run_id, "step_skipped", node["id"], {"reason": reason})

    def _suspend(self, run_id: str, waiting_node: str) -> dict:
        store.update_workflow_run(
            self.db_path, run_id, status="waiting_approval", waiting_node=waiting_node, current_node=None
        )
        store.add_workflow_event(self.db_path, run_id, "run_waiting_approval", waiting_node)
        return store.get_workflow_run(self.db_path, run_id) or {}

    def _skip_pending(self, run_id: str, order: list[str], reason: str) -> None:
        for node_id in order:
            step = store.get_workflow_step(self.db_path, run_id, node_id)
            if step and step["status"] == "pending":
                store.update_workflow_step(
                    self.db_path, run_id, node_id, status="skipped", error=reason, finished_at=_now_iso()
                )
                store.add_workflow_event(self.db_path, run_id, "step_skipped", node_id, {"reason": reason})

    def _finalize_failed(self, run_id: str, node_id: str, order: list[str]) -> dict:
        reason = f"上游节点 {node_id} 执行失败"
        self._skip_pending(run_id, order, reason)
        step = store.get_workflow_step(self.db_path, run_id, node_id) or {}
        error = f"节点 {node_id} 失败: {step.get('error') or '未知错误'}"
        now = _now_iso()
        store.update_workflow_run(
            self.db_path, run_id, status="failed", current_node=node_id, error=error[:500], finished_at=now
        )
        store.add_workflow_event(self.db_path, run_id, "run_failed", node_id, {"error": error[:400]})
        return store.get_workflow_run(self.db_path, run_id) or {}

    def _finalize_completed(self, run_id: str, order: list[str]) -> dict:
        self._skip_pending(run_id, order, "没有满足执行条件的上游节点")
        now = _now_iso()
        store.update_workflow_run(
            self.db_path, run_id, status="completed", current_node=None, waiting_node=None, finished_at=now
        )
        store.add_workflow_event(self.db_path, run_id, "run_completed")
        return store.get_workflow_run(self.db_path, run_id) or {}
