"""Durable SQLite-backed background job queue and worker (v1.3, P0-1).

Why: until v1.2 background work (contract review jobs, workflow resumption)
ran in process-local ``threading.Thread`` daemon threads. A restart or crash
silently lost those jobs and left rows stuck in ``running`` forever.

Contract of this module:

- Jobs live in the ``jobs`` table; claiming uses ``BEGIN IMMEDIATE`` so two
  workers (threads or separate processes) can never run the same job at once.
- A worker holds a *lease* on a running job and renews it with heartbeats while
  the handler runs. If the worker dies, the lease expires and another worker
  (or the same one after restart) re-claims the job automatically.
- Failed handlers are retried with linear backoff until ``max_attempts`` and
  then marked ``failed`` with the last error. Successful results are stored on
  the row.
- ``enqueue_job`` accepts an idempotency key so re-submitting the same logical
  task returns the existing row instead of creating a duplicate.
"""
from __future__ import annotations

import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from . import store
from .config import Settings

JobHandler = Callable[[dict, dict], dict | None]


class JobWorker:
    """Polls the job table and executes registered handlers by ``kind``."""

    def __init__(
        self,
        db_path: Path | str,
        handlers: dict[str, JobHandler] | None = None,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 60,
        poll_interval: float = 0.25,
        backoff_seconds: float = 5.0,
        sweep: Callable[[], None] | None = None,
        sweep_interval: float = 5.0,
    ) -> None:
        self.db_path = Path(db_path)
        self.handlers: dict[str, JobHandler] = dict(handlers or {})
        self.worker_id = worker_id or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        )
        self.lease_seconds = max(2, int(lease_seconds))
        self.poll_interval = max(0.02, float(poll_interval))
        self.backoff_seconds = max(0.0, float(backoff_seconds))
        self.sweep = sweep
        self.sweep_interval = max(0.5, float(sweep_interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sweep = 0.0
        self.processed = 0
        self.errors = 0

    # ------------------------------------------------------------- lifecycle
    def start(self) -> "JobWorker":
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=f"job-worker-{self.worker_id[-6:]}", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def run_forever(self) -> None:
        """Blocking loop for a standalone worker process."""
        try:
            self._loop()
        except KeyboardInterrupt:  # pragma: no cover - interactive use
            self._stop.set()

    # ------------------------------------------------------------- execution
    def register(self, kind: str, handler: JobHandler) -> None:
        self.handlers[kind] = handler

    def run_once(self) -> bool:
        """Claim and execute at most one job; returns True when work was done."""
        job = store.claim_job(
            self.db_path,
            self.worker_id,
            lease_seconds=self.lease_seconds,
            kinds=list(self.handlers) or None,
        )
        if job is None:
            return False
        self._execute(job)
        return True

    def drain(self, *, max_jobs: int = 100, timeout: float | None = None) -> int:
        """Process due jobs synchronously until the queue is empty (tests / CLI)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        processed = 0
        while processed < max_jobs:
            if deadline is not None and time.monotonic() > deadline:
                break
            if not self.run_once():
                # jobs scheduled in the future are not "due"; stop draining
                break
            processed += 1
        return processed

    def _execute(self, job: dict) -> None:
        stop_renew = threading.Event()

        def _renew() -> None:
            interval = max(1.0, self.lease_seconds / 3.0)
            while not stop_renew.wait(interval):
                try:
                    store.heartbeat_job(
                        self.db_path, job["id"], self.worker_id, lease_seconds=self.lease_seconds
                    )
                except Exception:  # noqa: BLE001 - heartbeat is best effort
                    pass

        renew_thread = threading.Thread(
            target=_renew, name=f"job-lease-{job['id']}", daemon=True
        )
        renew_thread.start()
        try:
            handler = self.handlers.get(job["kind"])
            if handler is None:
                raise RuntimeError(f"未注册的任务类型: {job['kind']}")
            result = handler(job.get("payload") or {}, job)
            store.complete_job(
                self.db_path,
                job["id"],
                self.worker_id,
                result if isinstance(result, dict) else {"result": result},
            )
            self.processed += 1
        except Exception as exc:  # noqa: BLE001 - recorded on the job row
            self.errors += 1
            error = f"{type(exc).__name__}: {str(exc)[:400]}"
            try:
                store.fail_job(
                    self.db_path,
                    job["id"],
                    self.worker_id,
                    error,
                    backoff_seconds=self.backoff_seconds,
                )
            except Exception:  # noqa: BLE001 - nothing else we can do here
                pass
        finally:
            stop_renew.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            worked = False
            try:
                worked = self.run_once()
            except Exception:  # noqa: BLE001 - keep the worker alive
                worked = False
            if not worked:
                if self.sweep is not None:
                    now = time.monotonic()
                    if now - self._last_sweep >= self.sweep_interval:
                        self._last_sweep = now
                        try:
                            self.sweep()
                        except Exception:  # noqa: BLE001 - sweep must never kill the worker
                            pass
                self._stop.wait(self.poll_interval)


def worker_from_settings(
    settings: Settings,
    handlers: dict[str, JobHandler],
    *,
    sweep: Callable[[], None] | None = None,
    worker_id: str | None = None,
) -> JobWorker:
    """Build a worker with lease/poll/backoff values taken from Settings."""
    return JobWorker(
        settings.db_path,
        handlers,
        worker_id=worker_id,
        lease_seconds=settings.job_lease_seconds,
        poll_interval=settings.job_poll_interval,
        backoff_seconds=min(5.0, max(0.05, float(settings.job_lease_seconds) / 12.0)),
        sweep=sweep,
    )


def main() -> None:  # pragma: no cover - standalone process entry point
    """Run a standalone worker process: ``python -m app.jobs``."""
    from . import job_handlers
    from .config import Settings as _Settings

    settings = _Settings.from_env()
    store.init_db(settings.db_path)
    print(
        f"[job-worker] db={settings.db_path} lease={settings.job_lease_seconds}s "
        f"poll={settings.job_poll_interval}s"
    )
    job_handlers.startup(settings, log=print, start_worker=False)
    worker = job_handlers.build_worker(settings)
    worker.run_forever()


if __name__ == "__main__":  # pragma: no cover
    main()
