"""v1.5 P1-4: telemetry adapters (Prometheus/Loki) with fixture-compatible
mapping, incident tools routed through the facade, and the Alertmanager-style
webhook (secret-auth, offline triage runs)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import incident_data, store, telemetry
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
    }
    values.update(overrides)
    return Settings(**values)


# ------------------------------------------------------------- fixture path
def test_fixture_provider_passthrough(tmp_path):
    settings = make_settings(tmp_path)
    health = telemetry.get_service_health(settings, "order-service", 15, scenario="order-service")
    reference = incident_data.service_health("order-service", 15, scenario="order-service")
    assert health["status"] == reference["status"] == "anomaly"
    assert health["data_source"] == "simulated_telemetry_fixture"
    logs = telemetry.get_logs(settings, "order-service", keyword="", level="ERROR", window_minutes=15, limit=5)
    assert logs["logs"] and "matched" in logs


# --------------------------------------------------------- prometheus adapter
PROM_RESPONSES = {
    "current": [12.0, 0.08, 950.0, 0.92],
    "baseline": [12.0, 0.01, 210.0, 0.45],
}


def test_prometheus_health_maps_queries_and_flags_anomaly(tmp_path, monkeypatch):
    settings = make_settings(
        tmp_path, telemetry_provider="prometheus",
        prometheus_url="http://prom:9090", telemetry_token="tok123",
    )
    seen_queries: list[str] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        query = params["query"]
        seen_queries.append(query)
        is_offset = "offset" in query
        values = PROM_RESPONSES["baseline" if is_offset else "current"]
        if "code=~" in query:
            name = "error_rate"
        elif "histogram_quantile" in query:
            name = "p95_latency_ms"
        elif "process_cpu" in query:
            name = "cpu_usage"
        else:
            name = "qps"
        value = values[["qps", "error_rate", "p95_latency_ms", "cpu_usage"].index(name)]

        class Response:
            status_code = 200

            def json(self):
                return {"status": "success",
                        "data": {"result": [{"value": [0, str(value)]}]}}

        return Response()

    monkeypatch.setattr(telemetry.httpx, "get", fake_get)
    health = telemetry.get_service_health(settings, "order-service", 15)
    assert health["data_source"] == "prometheus"
    assert health["current"]["error_rate"] == 0.08
    assert health["baseline"]["error_rate"] == 0.01
    assert health["status"] == "anomaly"
    assert any("错误率" in item for item in health["anomalies"])
    assert any("P95" in item for item in health["anomalies"])
    assert any("CPU" in item for item in health["anomalies"])
    assert sum("offset" in q for q in seen_queries) == 4
    assert seen_queries[0].startswith("sum(rate(http_requests_total{service=\"order-service\"}")


def test_loki_logs_map_streams_to_evidence_entries(tmp_path, monkeypatch):
    settings = make_settings(
        tmp_path, telemetry_provider="prometheus",
        prometheus_url="http://prom:9090", loki_url="http://loki:3100",
    )

    def fake_get(url, params=None, headers=None, timeout=None):
        assert url == "http://loki:3100/loki/api/v1/query_range"
        assert 'service="order-service"' in params["query"]

        class Response:
            status_code = 200

            def json(self):
                return {"status": "success", "data": {"result": [
                    {"values": [
                        [str(int(1730000000_000000000) + i), f"ERROR payment charge failed {i}"]
                        for i in (2, 1, 0)
                    ]}
                ]}}

        return Response()

    monkeypatch.setattr(telemetry.httpx, "get", fake_get)
    logs = telemetry.get_logs(settings, "order-service", keyword="charge", level="ERROR", limit=3)
    assert logs["data_source"] == "loki"
    assert logs["count"] == 3 and logs["matched"] == 3
    assert all(entry["level"] == "ERROR" for entry in logs["logs"])
    assert all(entry["log_id"].startswith("log_") for entry in logs["logs"])
    assert all("charge failed" in entry["message"] for entry in logs["logs"])


def test_recent_changes_honest_gap_in_prometheus_mode(tmp_path):
    # v1.6: the gap is closed by the deploy-events table; with no deployments
    # recorded the window is honestly empty and points at the webhook.
    settings = make_settings(tmp_path, telemetry_provider="prometheus",
                             prometheus_url="http://prom:9090")
    result = telemetry.get_recent_changes(settings, "order-service", window_minutes=120)
    assert result["data_source"] == "deploy_events" and result["changes"] == []
    assert "POST /api/incident/deployments" in result["note"]


# ------------------------------------------------- incident uses the facade
def test_incident_offline_triage_uses_prometheus_evidence(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, telemetry_provider="prometheus",
                             prometheus_url="http://prom:9090", loki_url="http://loki:3100")
    store.init_db(settings.db_path)
    from app.embeddings import build_embedding_provider
    from app.index import make_vector_store
    from app.ingest import ingest_bytes

    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ingest_bytes(settings, "故障排查Runbook-订单支付与基础设施.md", RUNBOOK.read_bytes(),
                 provider=provider, vector_store=vector_store)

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
    monkeypatch.setattr(
        telemetry, "get_recent_changes",
        lambda s, service, *args, **kw: {"service": service, "window_minutes": (args[0] if args else 240), "count": 0,
                                  "changes": [], "note": "未接入", "data_source": "not_configured"},
    )

    result = __import__("app.incident_service", fromlist=["run_incident"]).run_incident(
        settings, provider, vector_store, "order-service 5xx 飙升，帮我排查",
        actor="alice", user=None, thread_id="tele_1", force_offline=True,
    )
    assert result["run_id"]
    sources = [(item.get("data") or {}).get("data_source") for item in result["evidence"]]
    assert "prometheus" in sources and "loki" in sources
    assert result["status"] in {"offline_triage", "needs_service", "diagnosed"}


# ------------------------------------------------------------------ webhook
def _alert_payload(service="order-service", summary="订单服务 5xx 飙升"):
    return {
        "alerts": [{
            "status": "firing",
            "labels": {"alertname": "High5xx", "service": service},
            "annotations": {"summary": summary},
        }]
    }


def test_webhook_disabled_without_secret(tmp_path):
    settings = make_settings(tmp_path)
    client = TestClient(create_app(settings))
    assert client.post("/api/incident/alerts/webhook", json=_alert_payload()).status_code == 503


def test_webhook_rejects_wrong_token(tmp_path):
    settings = make_settings(tmp_path, alert_webhook_secret="s3cret")
    client = TestClient(create_app(settings))
    no_token = client.post("/api/incident/alerts/webhook", json=_alert_payload())
    assert no_token.status_code == 401
    bad = client.post("/api/incident/alerts/webhook", json=_alert_payload(),
                      headers={"X-Alertmanager-Token": "wrong"})
    assert bad.status_code == 401


def test_webhook_creates_offline_triage_run(tmp_path):
    settings = make_settings(tmp_path, alert_webhook_secret="s3cret")
    client = TestClient(create_app(settings))
    response = client.post("/api/incident/alerts/webhook", json=_alert_payload(),
                           headers={"X-Alertmanager-Token": "s3cret"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] == 1 and body["runs"][0]["service"] == "order-service"
    run_id = body["runs"][0]["run_id"]
    assert run_id
    audit = store.list_audit(settings.db_path, 20)
    assert any(item["action"] == "incident_alert_webhook" and item["outcome"] == "accepted" for item in audit)


def test_webhook_skips_unknown_service_under_fixture(tmp_path):
    settings = make_settings(tmp_path, alert_webhook_secret="s3cret")
    client = TestClient(create_app(settings))
    response = client.post(
        "/api/incident/alerts/webhook",
        json=_alert_payload(service="not-a-service", summary="未知服务告警"),
        headers={"X-Alertmanager-Token": "s3cret"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == 0 and body["skipped"] and "未知服务" in body["skipped"][0]["reason"]
