"""v1.6: deploy-event data source — closes the "recent changes" gap in
Prometheus telemetry mode.

Coverage: payload normalisation (generic CI + GitLab deployment webhook),
idempotent storage, window/service filtering, the telemetry facade mapping to
the fixture-compatible ``changes`` shape, the authenticated webhook endpoint,
and the end-to-end path where a recorded deploy shows up as incident evidence.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import deploy_events, incident_data, store, telemetry
from app.config import Settings
from app.main import create_app

RUNBOOK = Path(__file__).resolve().parent.parent / "sample_docs" / "故障排查Runbook-订单支付与基础设施.md"


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "telemetry_provider": "fixture",
        "alert_webhook_secret": "",
        "deploy_webhook_secret": "",
    }
    values.update(overrides)
    return Settings(**values)


def _iso(minutes_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


# ------------------------------------------------------------ normalisation
def test_normalize_generic_payload_builds_deterministic_event():
    first = deploy_events.normalize_deploy_payload({
        "service": "Order-Service ",
        "version": "v1.2.3",
        "commit": "abc1234",
        "actor": "ci-bot",
        "status": "success",
        "environment": "production",
        "occurred_at": "2027-01-02T10:00:00Z",
    })
    assert first["service"] == "order-service"
    assert first["version"] == "v1.2.3" and first["actor"] == "ci-bot"
    assert first["title"] == "部署 v1.2.3 到 production"
    assert first["occurred_at"] == "2027-01-02T10:00:00+00:00"
    assert first["event_id"].startswith("dep_")

    again = deploy_events.normalize_deploy_payload({
        "service": "order-service", "version": "v1.2.3", "commit": "abc1234",
        "status": "success", "occurred_at": "2027-01-02T10:00:00Z",
    })
    assert again["event_id"] == first["event_id"], "same deploy must dedupe"


def test_normalize_gitlab_deployment_webhook():
    payload = {
        "object_kind": "deployment",
        "status": "success",
        "status_changed_at": "2027-01-02 10:30:00 +0000",
        "deployment_id": 42,
        "project": {"name": "order-service", "path_with_namespace": "platform/order-service"},
        "deployable": {
            "ref": "v2.0.0",
            "sha": "deadbeef",
            "commit": {"title": "fix: retry charge"},
        },
        "environment": "production",
        "user": {"username": "alice"},
    }
    event = deploy_events.normalize_deploy_payload(payload)
    assert event["event_id"] == "gitlab:42"
    assert event["service"] == "order-service"
    assert event["version"] == "v2.0.0" and event["commit_sha"] == "deadbeef"
    assert event["actor"] == "alice" and event["status"] == "success"
    assert event["environment"] == "production"
    assert event["detail"] == "fix: retry charge"
    assert event["source"] == "gitlab"
    assert event["occurred_at"] == "2027-01-02T10:30:00+00:00"


def test_normalize_timestamps_and_validation():
    assert deploy_events.parse_timestamp("2027-01-02T10:00:00+08:00") == "2027-01-02T02:00:00+00:00"
    assert deploy_events.parse_timestamp(1800000000) == "2027-01-15T08:00:00+00:00"
    assert deploy_events.parse_timestamp("not-a-date").endswith("+00:00")
    try:
        deploy_events.normalize_deploy_payload({"version": "v1"})
    except ValueError as exc:
        assert "service" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("missing service must raise")


# ------------------------------------------------------------------ storage
def test_store_dedupes_and_filters_events(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    row, created = store.record_deploy_event(settings.db_path, {
        "event_id": "dep_a", "service": "order-service", "version": "v1",
        "title": "部署 v1", "occurred_at": _iso(30),
    })
    assert created and row["event_id"] == "dep_a"
    _, created_again = store.record_deploy_event(settings.db_path, {
        "event_id": "dep_a", "service": "order-service", "version": "v1",
    })
    assert created_again is False
    store.record_deploy_event(settings.db_path, {
        "event_id": "dep_b", "service": "order-service", "version": "v2", "occurred_at": _iso(600),
    })
    store.record_deploy_event(settings.db_path, {
        "event_id": "dep_c", "service": "payment-service", "version": "v9", "occurred_at": _iso(5),
    })

    recent = store.list_deploy_events(settings.db_path, "order-service", since_iso=_iso(120))
    assert [item["event_id"] for item in recent] == ["dep_a"]
    assert len(store.list_deploy_events(settings.db_path, "order-service")) == 2
    assert len(store.list_deploy_events(settings.db_path)) == 3


# ----------------------------------------------------------------- telemetry
def test_prometheus_changes_read_deploy_events_with_fixture_shape(tmp_path):
    settings = make_settings(
        tmp_path, telemetry_provider="prometheus", prometheus_url="http://prom:9090",
    )
    store.init_db(settings.db_path)
    store.record_deploy_event(settings.db_path, {
        "event_id": "dep_1", "service": "order-service", "version": "v1.2.3",
        "actor": "ci-bot", "status": "success", "environment": "production",
        "rollback_plan": "回滚到 v1.2.2", "occurred_at": _iso(25),
    })
    result = telemetry.get_recent_changes(settings, "order-service", 120)
    assert result["data_source"] == "deploy_events"
    assert result["count"] == 1
    entry = result["changes"][0]
    assert entry["change_id"] == "dep_1"
    assert entry["type"] == "deploy"
    assert entry["title"] == "部署 v1.2.3 到 production"
    assert entry["operator"] == "ci-bot"
    assert entry["rollback_plan"] == "回滚到 v1.2.2"
    assert 24 <= entry["minutes_ago"] <= 26
    # fixture-compatible keys: the rest of the pipeline only reads these
    assert set(entry) >= {"change_id", "minutes_ago", "at", "type", "title", "detail",
                          "operator", "status", "rollback_plan"}
    # window filters out old events, unknown service is honestly empty
    assert telemetry.get_recent_changes(settings, "order-service", 10)["count"] == 0
    empty = telemetry.get_recent_changes(settings, "ghost-service", 120)
    assert empty["count"] == 0 and empty["data_source"] == "deploy_events"
    assert "POST /api/incident/deployments" in empty["note"]


# ------------------------------------------------------------------- webhook
def test_deploy_webhook_disabled_and_unauthorized(tmp_path):
    client = TestClient(create_app(make_settings(tmp_path)))
    assert client.post("/api/incident/deployments", json={"service": "order-service"}).status_code == 503

    settings = make_settings(tmp_path, deploy_webhook_secret="d3ploy")
    client = TestClient(create_app(settings))
    assert client.post("/api/incident/deployments", json={"service": "order-service"}).status_code == 401
    bad = client.post("/api/incident/deployments", json={"service": "order-service"},
                      headers={"X-Deploy-Token": "wrong"})
    assert bad.status_code == 401


def test_deploy_webhook_records_idempotently(tmp_path):
    settings = make_settings(tmp_path, deploy_webhook_secret="d3ploy",
                             telemetry_provider="prometheus", prometheus_url="http://prom:9090")
    client = TestClient(create_app(settings))
    headers = {"X-Deploy-Token": "d3ploy"}

    first = client.post("/api/incident/deployments", headers=headers, json={
        "service": "order-service", "version": "v1.2.3", "actor": "ci-bot",
        "commit": "abc1234", "environment": "production", "occurred_at": _iso(10),
        "rollback_plan": "回滚到 v1.2.2",
    })
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["recorded"] == 1 and body["duplicates"] == 0
    event_id = body["events"][0]["event_id"]

    retry = client.post("/api/incident/deployments", headers=headers, json={
        "event_id": event_id, "service": "order-service", "version": "v1.2.3",
    })
    assert retry.json()["recorded"] == 0 and retry.json()["duplicates"] == 1

    batch = client.post("/api/incident/deployments", headers=headers, json={"events": [
        {"event_id": "gitlab:7", "object_kind": "deployment", "project": {"name": "order-service"},
         "deployable": {"ref": "main", "sha": "deadbeef"}, "user": {"username": "alice"},
         "status": "success", "environment": "production",
         "status_changed_at": _iso(5)},
        {"version": "no-service"},
    ]})
    assert batch.status_code == 200
    batch_body = batch.json()
    assert batch_body["recorded"] == 1 and batch_body["skipped"]
    assert "service" in batch_body["skipped"][0]["reason"]

    events = store.list_deploy_events(settings.db_path, "order-service")
    assert {item["event_id"] for item in events} == {event_id, "gitlab:7"}
    audit = store.list_audit(settings.db_path, 20)
    assert any(item["action"] == "incident_deploy_events" and item["outcome"] == "accepted" for item in audit)

    health = client.get("/api/health").json()
    assert health["telemetry"]["deploy_webhook_enabled"] is True
    assert health["telemetry"]["changes_source"] == "deploy_events table (CI webhook)"


def test_recorded_deploy_becomes_incident_evidence(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, telemetry_provider="prometheus",
                             prometheus_url="http://prom:9090", loki_url="http://loki:3100")
    store.init_db(settings.db_path)
    from app.embeddings import build_embedding_provider
    from app.index import make_vector_store
    from app.ingest import ingest_bytes
    import app.incident_service as incident_service

    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ingest_bytes(settings, "故障排查Runbook-订单支付与基础设施.md", RUNBOOK.read_bytes(),
                 provider=provider, vector_store=vector_store)

    store.record_deploy_event(settings.db_path, {
        "event_id": "dep_42", "service": "order-service", "version": "v1.2.3",
        "actor": "ci-bot", "environment": "production", "status": "success",
        "rollback_plan": "回滚到 v1.2.2", "occurred_at": _iso(15),
    })
    monkeypatch.setattr(
        telemetry, "get_service_health",
        lambda s, service, *args, **kw: {
            "service": service, "status": "anomaly", "anomalies": ["错误率 8% 高于基线 1%"],
            "current": {"error_rate": 0.08}, "baseline": {"error_rate": 0.01},
            "peak": {}, "series_tail": [], "window_minutes": (args[0] if args else 15),
            "data_source": "prometheus", "title": service, "scenario": "none",
            "owner_department": None, "tier": None, "dependencies": [],
            "generated_at": "2027-01-02T00:00:00+00:00",
        },
    )
    monkeypatch.setattr(
        telemetry, "get_logs",
        lambda s, service, *args, **kw: {
            "service": service, "window_minutes": (args[0] if args else 15), "count": 1, "matched": 1,
            "filters": {"keyword": "", "level": "ERROR", "limit": 8},
            "logs": [{"log_id": "log_x", "ts": "2027-01-02T00:00:00+00:00",
                      "level": "ERROR", "message": "charge failed", "source": "loki"}],
            "data_source": "loki",
        },
    )

    result = incident_service.run_incident(
        settings, provider, vector_store, "order-service 5xx 飙升，帮我排查",
        actor="alice", user=None, thread_id="deploy_ev_1", force_offline=True,
    )
    changes_evidence = [item for item in result["evidence"] if item.get("type") == "changes"]
    assert changes_evidence, "deploy event should be surfaced as changes evidence"
    data = changes_evidence[0]["data"]
    assert data.get("data_source") == "deploy_events"
    assert data["changes"][0]["change_id"] == "dep_42"
    assert "回滚到 v1.2.2" in json.dumps(changes_evidence[0], ensure_ascii=False)
