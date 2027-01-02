"""Background job handlers, worker registry and startup recovery (v1.3, P0-1).

Wires the durable queue in :mod:`app.jobs` to concrete work:

- ``contract.review``  -> runs ``contracts.run_contract_review`` for an async job
- ``workflow.execute`` -> advances a persisted workflow run (``WorkflowEngine.execute``)

A lightweight in-process worker thread is started lazily (on first submit or
at startup when recoverable work exists). For separate worker processes run
``python -m app.jobs``; both paths share the same SQLite queue with lease-based
claims, so multiple workers can safely poll the same database.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import checkpointing, store, workflow_service
from .config import Settings
from .jobs import JobWorker, worker_from_settings

_WORKERS: dict[str, JobWorker] = {}
_LOCK = threading.Lock()
_AUTO_START = True  # False while a standalone worker process bootstraps itself

KIND_CONTRACT_REVIEW = "contract.review"
KIND_WORKFLOW_EXECUTE = "workflow.execute"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ handlers
def handle_contract_review_job(settings: Settings, payload: dict, job: dict) -> dict:
    """Execute one async contract review job and mirror progress to its row."""
    from . import contracts as contract_service

    contract_job_id = str(payload.get("contract_job_id") or "")
    contract_id = str(payload.get("contract_id") or "")
    row = store.get_contract_job(settings.db_path, contract_job_id)
    if row is None:
        raise RuntimeError(f"合同审查任务不存在: {contract_job_id}")
    contract = store.get_contract(settings.db_path, contract_id)
    if contract is None:
        store.update_contract_job(
            settings.db_path,
            contract_job_id,
            status="failed",
            stage="failed",
            message="合同不存在",
            error="合同不存在",
        )
        return {"skipped": True, "reason": "contract_not_found"}

    store.update_contract_job(
        settings.db_path,
        contract_job_id,
        status="running",
        stage="starting",
        progress=2,
        message="开始审查",
    )

    def progress(stage: str, percent: int, message: str) -> None:
        store.update_contract_job(
            settings.db_path,
            contract_job_id,
            status="running",
            stage=stage,
            progress=percent,
            message=message,
        )

    try:
        result = contract_service.run_contract_review(
            settings,
            contract,
            actor=payload.get("actor") or "system",
            force=bool(payload.get("force")),
            progress=progress,
        )
    except Exception as exc:
        store.update_contract_job(
            settings.db_path,
            contract_job_id,
            status="failed",
            stage="failed",
            message="审查失败",
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
        )
        raise
    store.update_contract_job(
        settings.db_path,
        contract_job_id,
        status="completed",
        stage="completed",
        progress=100,
        message="审查完成",
        review_id=result["review"]["id"],
    )
    return {"contract_job_id": contract_job_id, "review_id": result["review"]["id"]}


def handle_workflow_execute_job(settings: Settings, payload: dict, job: dict) -> dict:
    """Advance a workflow run on a worker thread; errors are persisted on the run."""
    run_id = str(payload.get("run_id") or "")
    engine = workflow_service.build_engine(settings)
    workflow_service.execute_run_safely(engine, run_id)
    run = store.get_workflow_run(engine.db_path, run_id) or {}
    return {"run_id": run_id, "status": run.get("status")}


def default_handlers(settings: Settings) -> dict[str, Callable[[dict, dict], dict]]:
    return {
        KIND_CONTRACT_REVIEW: lambda payload, job: handle_contract_review_job(settings, payload, job),
        KIND_WORKFLOW_EXECUTE: lambda payload, job: handle_workflow_execute_job(settings, payload, job),
    }


# --------------------------------------------------------------- maintenance
def run_maintenance(settings: Settings, *, force: bool = False, log: Callable[[str], None] | None = None) -> dict:
    """Prune audit/query logs and old graph checkpoints at most once a day."""
    last = store.get_meta(settings.db_path, "last_maintenance_at") or ""
    now = datetime.now(timezone.utc)
    if not force and last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(hours=24):
                return {"skipped": True}
        except ValueError:
            pass
    result = store.prune_old_records(
        settings.db_path,
        audit_retention_days=settings.audit_retention_days,
        query_log_retention_days=settings.query_log_retention_days,
        now=now,
    )
    try:
        result["checkpoints"] = checkpointing.prune_checkpoints(
            settings,
            retention_days=settings.checkpoint_retention_days,
            keep_latest=settings.checkpoint_keep_latest,
        )
    except Exception as exc:  # noqa: BLE001 - checkpoints may not exist yet
        result["checkpoints"] = {"error": f"{type(exc).__name__}: {exc}"}
    store.set_meta(settings.db_path, "last_maintenance_at", now.isoformat(timespec="seconds"))
    if log:
        log(f"[maintenance] {result}")
    return result


def _sweep(settings: Settings) -> None:
    """Periodic housekeeping executed by the worker when idle."""
    try:
        workflow_service.expire_stale_gates(settings)
    except Exception:  # noqa: BLE001 - housekeeping must not crash the worker
        pass
    try:
        run_maintenance(settings)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ registry
def build_worker(settings: Settings) -> JobWorker:
    return worker_from_settings(
        settings,
        default_handlers(settings),
        sweep=lambda: _sweep(settings),
    )


def _worker_key(settings: Settings) -> str:
    return str(Path(settings.db_path).resolve())



def ensure_worker(settings: Settings) -> JobWorker | None:
    """Return the running in-process worker for this DB, starting one if needed."""
    key = _worker_key(settings)
    with _LOCK:
        worker = _WORKERS.get(key)
        if worker and worker.is_alive():
            return worker
        worker = build_worker(settings)
        worker.start()
        _WORKERS[key] = worker
        return worker


def stop_worker(settings_or_db) -> None:
    """Stop the in-process worker for a DB path (tests / shutdown)."""
    db_path = getattr(settings_or_db, "db_path", settings_or_db)
    key = str(Path(db_path).resolve())
    with _LOCK:
        worker = _WORKERS.pop(key, None)
    if worker:
        worker.stop()


def stop_all_workers() -> None:
    with _LOCK:
        workers = list(_WORKERS.values())
        _WORKERS.clear()
    for worker in workers:
        worker.stop()


def submit(
    settings: Settings,
    kind: str,
    payload: dict,
    *,
    idempotency_key: str | None = None,
    max_attempts: int | None = None,
) -> dict:
    """Enqueue a job and make sure an in-process worker is consuming the queue."""
    job = store.enqueue_job(
        settings.db_path,
        kind,
        payload,
        max_attempts=max_attempts or settings.job_max_attempts,
        idempotency_key=idempotency_key,
    )
    if _AUTO_START:
        ensure_worker(settings)
    return job


def startup(
    settings: Settings,
    *,
    log: Callable[[str], None] | None = None,
    start_worker: bool = True,
) -> dict:
    """Recover interrupted work at process start and start a worker if needed.

    ``start_worker=False`` is used by the standalone worker process: it still
    recovers orphaned jobs/runs and performs maintenance, but does not spawn a
    second in-process worker thread (the caller runs its own loop).
    """
    global _AUTO_START
    previous_autostart = _AUTO_START
    if not start_worker:
        _AUTO_START = False
    try:
        summary: dict = {}
        summary["jobs_requeued"] = store.recover_expired_jobs(settings.db_path)
        try:
            summary["workflows"] = workflow_service.recover_interrupted(settings)
        except Exception as exc:  # noqa: BLE001 - startup must stay resilient
            summary["workflows"] = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            summary["expired_gates"] = workflow_service.expire_stale_gates(settings)
        except Exception:  # noqa: BLE001
            summary["expired_gates"] = []
        try:
            summary["maintenance"] = run_maintenance(settings, log=log)
        except Exception as exc:  # noqa: BLE001
            summary["maintenance"] = {"error": f"{type(exc).__name__}: {exc}"}
        if start_worker and store.has_pending_jobs(settings.db_path):
            ensure_worker(settings)
        summary["worker_started"] = start_worker and _worker_key(settings) in _WORKERS
        return summary
    finally:
        _AUTO_START = previous_autostart
