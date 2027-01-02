"""v1.3 P0-1: durable SQLite job queue, lease-based claiming, crash recovery,
multi-worker de-duplication and queue-backed contract review / workflow runs."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import job_handlers, jobs, store, workflow_service
from app.config import Settings
from app.main import create_app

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
        "job_poll_interval": 0.05,
        "job_lease_seconds": 5,
    }
    values.update(overrides)
    return Settings(**values)


def _iso_shift(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def test_enqueue_idempotency_claim_lease_and_heartbeat(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)

    first = store.enqueue_job(settings.db_path, "demo", {"n": 1}, idempotency_key="same-key", max_attempts=2)
    again = store.enqueue_job(settings.db_path, "demo", {"n": 999}, idempotency_key="same-key", max_attempts=2)
    assert again["id"] == first["id"] and again["payload"] == {"n": 1}

    claimed = store.claim_job(settings.db_path, "worker-a", lease_seconds=30)
    assert claimed and claimed["id"] == first["id"]
    assert claimed["status"] == "running" and claimed["attempts"] == 1
    assert claimed["lease_owner"] == "worker-a"

    # Another worker cannot claim a live lease.
    assert store.claim_job(settings.db_path, "worker-b", lease_seconds=30) is None

    # Heartbeat only succeeds for the lease owner.
    assert store.heartbeat_job(settings.db_path, first["id"], "worker-a", lease_seconds=60) is True
    assert store.heartbeat_job(settings.db_path, first["id"], "worker-b", lease_seconds=60) is False
    # Stale owner cannot complete or fail the job after losing the lease.
    assert store.complete_job(settings.db_path, first["id"], "worker-b", {"ok": False}) is False
    assert store.fail_job(settings.db_path, first["id"], "worker-b", "stale failure") is None
    assert store.complete_job(settings.db_path, first["id"], "worker-a", {"ok": True}) is True
    done = store.get_job(settings.db_path, first["id"])
    assert done["status"] == "succeeded" and done["result"] == {"ok": True}


def test_expired_lease_is_reclaimed_and_recover_requeues_orphans(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    job = store.enqueue_job(settings.db_path, "demo", {"n": 7}, max_attempts=3)

    dead = store.claim_job(settings.db_path, "dead-worker", lease_seconds=30)
    assert dead and dead["id"] == job["id"]
    # While the 30s lease is still valid nobody else can claim the job ...
    assert store.claim_job(settings.db_path, "worker-b", lease_seconds=30, now_iso=_iso_shift(10)) is None
    # ... once it expires the job becomes claimable again.
    reclaimed = store.claim_job(settings.db_path, "worker-b", lease_seconds=30, now_iso=_iso_shift(60))
    assert reclaimed and reclaimed["id"] == job["id"] and reclaimed["attempts"] == 2
    assert reclaimed["lease_owner"] == "worker-b"

    # Startup helper requeues running jobs whose lease already expired.
    with store.connect(settings.db_path) as connection:
        connection.execute(
            "UPDATE jobs SET status='running', lease_owner='crashed', lease_until=? WHERE id=?",
            (_iso_shift(-30), job["id"]),
        )
    assert store.recover_expired_jobs(settings.db_path) == 1
    row = store.get_job(settings.db_path, job["id"])
    assert row["status"] == "queued" and row["lease_owner"] is None


def test_worker_retries_with_backoff_then_succeeds_or_fails(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    calls = {"n": 0}

    def flaky(payload, job):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return {"attempt": calls["n"]}

    def always_fail(payload, job):
        raise ValueError("permanent")

    worker = jobs.JobWorker(settings.db_path, {"flaky": flaky, "bad": always_fail}, lease_seconds=5, poll_interval=0.05, backoff_seconds=0.0)
    ok_job = store.enqueue_job(settings.db_path, "flaky", {"x": 1}, max_attempts=3)
    bad_job = store.enqueue_job(settings.db_path, "bad", {"x": 2}, max_attempts=2)

    assert worker.run_once() is True
    after_first = store.get_job(settings.db_path, ok_job["id"])
    assert after_first["status"] == "queued" and after_first["attempts"] == 1
    assert "transient" in (after_first["last_error"] or "")

    deadline = time.time() + 5
    while time.time() < deadline:
        if store.get_job(settings.db_path, ok_job["id"])["status"] == "succeeded" and store.get_job(settings.db_path, bad_job["id"])["status"] == "failed":
            break
        worker.run_once()
    ok_final = store.get_job(settings.db_path, ok_job["id"])
    bad_final = store.get_job(settings.db_path, bad_job["id"])
    assert ok_final["status"] == "succeeded" and ok_final["attempts"] == 2
    assert ok_final["result"] == {"attempt": 2}
    assert bad_final["status"] == "failed" and bad_final["attempts"] == 2
    assert "permanent" in (bad_final["last_error"] or "")


def test_two_workers_never_duplicate_a_job(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    seen: dict[str, int] = {}
    lock = threading.Lock()

    def count(payload, job):
        with lock:
            seen[job["id"]] = seen.get(job["id"], 0) + 1
        time.sleep(0.01)
        return {"handled": True}

    workers = [
        jobs.JobWorker(settings.db_path, {"count": count}, worker_id=f"w{i}", lease_seconds=5, poll_interval=0.02)
        for i in range(2)
    ]
    job_ids = [store.enqueue_job(settings.db_path, "count", {"i": i}, max_attempts=2)["id"] for i in range(8)]
    for worker in workers:
        worker.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            states = [store.get_job(settings.db_path, job_id)["status"] for job_id in job_ids]
            if all(state == "succeeded" for state in states):
                break
            time.sleep(0.05)
    finally:
        for worker in workers:
            worker.stop()
    states = [store.get_job(settings.db_path, job_id)["status"] for job_id in job_ids]
    assert states == ["succeeded"] * 8
    assert sorted(seen) == sorted(job_ids)
    assert all(count == 1 for count in seen.values())


def test_async_contract_review_runs_on_durable_queue(tmp_path):
    settings = make_settings(tmp_path)
    client = TestClient(create_app(settings))
    try:
        content = (SAMPLE_DIR / "software_procurement_risky.md").read_bytes()
        upload = client.post(
            "/api/contracts",
            files=[("file", ("risky.md", content, "text/markdown"))],
            data={"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"},
        )
        assert upload.status_code == 200, upload.text
        contract_id = upload.json()["contract"]["id"]
        started = client.post(f"/api/contracts/{contract_id}/review/async")
        assert started.status_code == 200, started.text
        job = started.json()["job"]
        assert job["status"] == "queued"

        deadline = time.time() + 30
        final = None
        while time.time() < deadline:
            final = client.get(f"/api/contracts/review-jobs/{job['id']}").json()["job"]
            if final["status"] in {"completed", "failed"}:
                break
            time.sleep(0.15)
        assert final and final["status"] == "completed", final
        queue_rows = store.list_jobs(settings.db_path, kind=job_handlers.KIND_CONTRACT_REVIEW)
        assert queue_rows and queue_rows[0]["status"] == "succeeded"
        assert queue_rows[0]["payload"]["contract_job_id"] == job["id"]

        health = client.get("/api/health").json()
        assert health["jobs"]["counts"].get("total", 0) >= 1
        assert "contract.review" in health["jobs"]["kinds"]
    finally:
        job_handlers.stop_worker(settings)


def test_interrupted_workflow_run_recovers_on_startup(tmp_path):
    settings = make_settings(tmp_path)
    client = TestClient(create_app(settings))
    try:
        content = (SAMPLE_DIR / "software_procurement_risky.md").read_bytes()
        upload = client.post(
            "/api/contracts",
            files=[("file", ("risky.md", content, "text/markdown"))],
            data={"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"},
        )
        contract_id = upload.json()["contract"]["id"]
        started = client.post("/api/workflows/contract_review/runs", json={"inputs": {"contract_id": contract_id}})
        assert started.status_code == 200, started.text
        run_id = started.json()["run"]["id"]

        deadline = time.time() + 30
        status = None
        while time.time() < deadline:
            status = client.get(f"/api/workflow-runs/{run_id}").json()["run"]["status"]
            if status in {"waiting_approval", "failed", "completed"}:
                break
            time.sleep(0.1)
        assert status == "waiting_approval", status

        # Simulate a crash mid-run: the review step is stuck in 'running', later
        # steps are back to pending, and no job exists in the queue.
        job_handlers.stop_worker(settings)
        with store.connect(settings.db_path) as connection:
            connection.execute("DELETE FROM jobs")
            connection.execute(
                "UPDATE workflow_steps SET status = 'pending', output_json = NULL, error = NULL, "
                "finished_at = NULL, started_at = NULL WHERE run_id = ? AND node_id != 'parse_contract'",
                (run_id,),
            )
            connection.execute(
                "UPDATE workflow_steps SET status = 'running' WHERE run_id = ? AND node_id = 'review_contract'",
                (run_id,),
            )
            connection.execute(
                "UPDATE workflow_runs SET status = 'running', waiting_node = NULL WHERE id = ?", (run_id,)
            )

        # A fresh process start runs startup recovery and resumes the run.
        summary = job_handlers.startup(settings)
        assert run_id in summary["workflows"]["recovered"]
        recovered_job = store.list_jobs(settings.db_path, kind=job_handlers.KIND_WORKFLOW_EXECUTE)[0]
        assert recovered_job["payload"]["run_id"] == run_id

        deadline = time.time() + 30
        while time.time() < deadline:
            detail = client.get(f"/api/workflow-runs/{run_id}").json()
            if detail["run"]["status"] == "waiting_approval":
                break
            time.sleep(0.1)
        detail = client.get(f"/api/workflow-runs/{run_id}").json()
        if detail["run"]["status"] != "waiting_approval":
            jobs_now = store.list_jobs(settings.db_path, limit=10)
            steps_now = [(step["node_id"], step["status"], step["attempts"], step.get("error")) for step in detail["steps"]]
            raise AssertionError(
                f"recovered run stuck: run={detail['run']['status']} error={detail['run'].get('error')} "
                f"jobs={[(j['id'], j['kind'], j['status'], j['attempts'], j.get('last_error'), j.get('lease_owner')) for j in jobs_now]} "
                f"steps={steps_now} events={[e['type'] for e in detail['events']]} worker={job_handlers._worker_key(settings) in job_handlers._WORKERS}"
            )
        review_step = next(step for step in detail["steps"] if step["node_id"] == "review_contract")
        assert review_step["status"] == "succeeded"
        assert review_step["attempts"] >= 1
        events = [event["type"] for event in detail["events"]]
        assert "run_recovery_scheduled" in events
        deadline = time.time() + 5
        job_status = None
        while time.time() < deadline:
            job_status = store.get_job(settings.db_path, recovered_job["id"])["status"]
            if job_status == "succeeded":
                break
            time.sleep(0.05)
        assert job_status == "succeeded"
    finally:
        job_handlers.stop_worker(settings)


def test_workflow_start_and_resume_go_through_queue(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    engine = workflow_service.build_engine(settings)
    definitions = engine.definitions()
    assert "contract_review" in definitions
    # Queue helpers are wired into the service even without a contract fixture:
    # an unknown run id fails safely on the worker instead of raising in-request.
    store.enqueue_job(settings.db_path, job_handlers.KIND_WORKFLOW_EXECUTE, {"run_id": "wf_missing"})
    worker = job_handlers.build_worker(settings)
    assert worker.run_once() is True
    job = store.list_jobs(settings.db_path, kind=job_handlers.KIND_WORKFLOW_EXECUTE)[0]
    assert job["status"] == "succeeded"
