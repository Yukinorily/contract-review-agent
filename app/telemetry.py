"""Telemetry data-source adapters (v1.5, P1-4 / P2-3).

Pattern borrowed from HolmesGPT / Keep (the "data-source adapter" layer):
incident tools talk to ONE telemetry facade; the facade dispatches to

- ``fixture``    – the simulated scenarios in ``app/incident_data.py``
                   (default; offline demos, tests and CI).
- ``prometheus`` – read-only Prometheus HTTP API for service health
                   (QPS / error rate / p95 latency / CPU) with the same JSON
                   shape as the fixture, so the evidence pipeline is unchanged.
                   Logs come from Loki (``/loki/api/v1/query_range``).
                   Recent changes come from the deploy-events table fed by
                   CI/CD via ``POST /api/incident/deployments`` (v1.6); an empty
                   window returns an honest empty list, never fake data.

The adapter layer is strictly READ-ONLY: remediation still goes through the
human-confirmation pipeline. Contract tests (tests/test_v15_telemetry.py) pin
the query shapes and the fixture-compatible mapping.
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from . import incident_data, store
from .config import Settings


class TelemetryError(RuntimeError):
    """Telemetry backend failure; tools degrade to an explicit error message."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ dispatch
def get_service_health(settings: Settings, service: str, window_minutes: int = 15, *, scenario: str | None = None) -> dict:
    provider = (settings.telemetry_provider or "fixture").strip().lower()
    if provider == "prometheus":
        return _prometheus_health(settings, service, window_minutes)
    return incident_data.service_health(service, window_minutes, scenario=scenario)


def get_logs(
    settings: Settings,
    service: str,
    *,
    keyword: str = "",
    level: str = "",
    window_minutes: int = 15,
    limit: int = 8,
    scenario: str | None = None,
) -> dict:
    provider = (settings.telemetry_provider or "fixture").strip().lower()
    if provider == "prometheus":
        return _loki_logs(settings, service, keyword=keyword, level=level,
                          window_minutes=window_minutes, limit=limit)
    return incident_data.query_logs(
        service, keyword=keyword, level=level, window_minutes=window_minutes,
        limit=limit, scenario=scenario,
    )


def get_recent_changes(settings: Settings, service: str, window_minutes: int = 120, *, scenario: str | None = None) -> dict:
    provider = (settings.telemetry_provider or "fixture").strip().lower()
    if provider == "prometheus":
        return _deploy_event_changes(settings, service, window_minutes)
    return incident_data.recent_changes(service, window_minutes=window_minutes, scenario=scenario)


def _deploy_event_changes(settings: Settings, service: str, window_minutes: int) -> dict:
    """Recent changes backed by the ``deploy_events`` table (v1.6).

    CI/CD pushes deployment records to ``POST /api/incident/deployments``;
    this adapter turns rows inside the window into the fixture-compatible
    ``changes`` shape so incident tools/evidence do not care about the source.
    """
    key = str(service or "").strip().lower()
    window = max(1, min(int(window_minutes or 120), 1440))
    now = datetime.now(timezone.utc)
    since_iso = datetime.fromtimestamp(now.timestamp() - window * 60, tz=timezone.utc).isoformat(timespec="seconds")
    rows = store.list_deploy_events(settings.db_path, key or None, since_iso=since_iso, limit=20)
    entries: list[dict[str, Any]] = []
    for row in rows:
        occurred = _parse_iso(row.get("occurred_at"))
        if occurred is None:
            continue
        minutes_ago = max(0, int((now - occurred).total_seconds() // 60))
        if minutes_ago > window:
            continue
        entries.append({
            "change_id": row["event_id"],
            "minutes_ago": minutes_ago,
            "at": row["occurred_at"],
            "type": "deploy",
            "title": row.get("title") or " ".join(
                part for part in (
                    "部署", row.get("version") or "",
                    f"到 {row.get('environment')}" if row.get("environment") else "",
                ) if part
            ),
            "detail": row.get("detail") or "",
            "operator": row.get("actor") or "",
            "status": row.get("status") or "",
            "rollback_plan": row.get("rollback_plan") or "",
        })
    entries.sort(key=lambda item: item["minutes_ago"])
    result: dict[str, Any] = {
        "service": key,
        "window_minutes": window,
        "count": len(entries),
        "changes": entries,
        "data_source": "deploy_events",
    }
    if not entries:
        result["note"] = (
            "时间窗内无部署事件；如尚未接入，请由 CI/CD 调用 POST /api/incident/deployments 写入"
            "（需设置 APP_DEPLOY_WEBHOOK_SECRET）。"
        )
    return result


def _parse_iso(value: Any) -> datetime | None:
    try:
        text = str(value or "").strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# --------------------------------------------------------------- prometheus
_PROM_QUERIES = {
    # tokens: {LABEL} / {SERVICE} / {WINDOW} (rendered via str.replace, so
    # PromQL braces stay untouched)
    "qps": 'sum(rate(http_requests_total{{LABEL}="{SERVICE}"}}[{WINDOW}m]))',
    "error_rate": (
        'sum(rate(http_requests_total{{LABEL}="{SERVICE}",code=~"5.."}}[{WINDOW}m])) / '
        'clamp_min(sum(rate(http_requests_total{{LABEL}="{SERVICE}"}}[{WINDOW}m])), 1e-9)'
    ),
    "p95_latency_ms": (
        'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket'
        '{{LABEL}="{SERVICE}"}}[{WINDOW}m]))) * 1000'
    ),
    "cpu_usage": 'max(rate(process_cpu_seconds_total{{LABEL}="{SERVICE}"}}[{WINDOW}m]))',
}


def _render(template: str, *, label: str, service: str, window: int) -> str:
    return (template
            .replace("{LABEL}", label)
            .replace("{SERVICE}", service)
            .replace("{WINDOW}", str(window)))


def _prom_query(settings: Settings, query: str, *, offset_minutes: int = 0) -> float | None:
    """Instant query; returns the first sample value or None."""
    if offset_minutes:
        query = f"{query} offset {int(offset_minutes)}m"
    response = httpx.get(
        f"{settings.prometheus_url.rstrip('/')}/api/v1/query",
        params={"query": query},
        headers=_auth_headers(settings),
        timeout=settings.telemetry_timeout,
    )
    if response.status_code >= 400:
        raise TelemetryError(f"Prometheus 返回 {response.status_code}：{response.text[:160]}")
    body = response.json()
    if body.get("status") != "success":
        raise TelemetryError(f"Prometheus 查询失败：{str(body)[:160]}")
    result = body.get("data", {}).get("result") or []
    if not result:
        return None
    try:
        return float(result[0]["value"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _auth_headers(settings: Settings) -> dict:
    headers: dict[str, str] = {}
    if settings.telemetry_token:
        headers["Authorization"] = f"Bearer {settings.telemetry_token}"
    return headers


def _prometheus_health(settings: Settings, service: str, window_minutes: int) -> dict:
    service = str(service or "").strip()
    if not service:
        raise ValueError("未知服务：空服务名")
    window = max(1, min(int(window_minutes or 15), 1440))
    label = settings.prometheus_service_label
    current: dict[str, Any] = {}
    baseline: dict[str, Any] = {}
    for key, template in _PROM_QUERIES.items():
        current_value = _prom_query(
            settings, _render(template, label=label, service=service, window=window)
        )
        baseline_value = _prom_query(
            settings,
            _render(template, label=label, service=service, window=window),
            offset_minutes=window,
        )
        current[key] = round(current_value, 6) if current_value is not None else 0.0
        baseline[key] = round(baseline_value, 6) if baseline_value is not None else current[key]

    anomalies: list[str] = []
    if baseline.get("error_rate", 0) >= 0 and current.get("error_rate", 0) > max(baseline["error_rate"] * 2, 0.02):
        anomalies.append(
            f"错误率 {current['error_rate']:.2%} 显著高于基线 {baseline['error_rate']:.2%}"
        )
    if baseline.get("p95_latency_ms", 0) and current.get("p95_latency_ms", 0) > baseline["p95_latency_ms"] * 2:
        anomalies.append(
            f"P95 延迟 {current['p95_latency_ms']:.0f}ms 超过基线 {baseline['p95_latency_ms']:.0f}ms 的 2 倍"
        )
    if current.get("cpu_usage", 0) and current["cpu_usage"] > 0.9:
        anomalies.append(f"CPU 使用率 {current['cpu_usage']:.0%} 接近饱和")

    return {
        "service": service,
        "scenario": "none",
        "title": f"{service}（Prometheus）",
        "window_minutes": window,
        "owner_department": None,
        "tier": None,
        "dependencies": [],
        "baseline": baseline,
        "current": current,
        "peak": dict(current),
        "anomalies": anomalies,
        "series_tail": [],
        "status": "anomaly" if anomalies else "normal",
        "data_source": "prometheus",
        "generated_at": _now_iso(),
    }


# ---------------------------------------------------------------------- loki
def _loki_logs(
    settings: Settings,
    service: str,
    *,
    keyword: str = "",
    level: str = "",
    window_minutes: int = 15,
    limit: int = 8,
) -> dict:
    service = str(service or "").strip()
    window = max(1, min(int(window_minutes or 15), 1440))
    label = settings.loki_service_label
    selector = f'{{{label}="{service}"}}'
    parts = [selector]
    keyword = str(keyword or "").strip()
    if keyword:
        parts.append(f'|~ "(?i){keyword}"')
    level_value = str(level or "").strip().upper()
    if level_value:
        parts.append(f'|~ "\\b{level_value}\\b"')
    query = " ".join(parts)
    now_ns = int(time.time() * 1e9)
    start_ns = now_ns - window * 60 * 1_000_000_000
    response = httpx.get(
        f"{settings.loki_url.rstrip('/')}/loki/api/v1/query_range",
        params={"query": query, "limit": max(1, min(int(limit), 100)),
                "start": start_ns, "end": now_ns, "direction": "backward"},
        headers=_auth_headers(settings),
        timeout=settings.telemetry_timeout,
    )
    if response.status_code >= 400:
        raise TelemetryError(f"Loki 返回 {response.status_code}：{response.text[:160]}")
    body = response.json()
    if body.get("status") != "success":
        raise TelemetryError(f"Loki 查询失败：{str(body)[:160]}")
    logs: list[dict[str, Any]] = []
    for stream in body.get("data", {}).get("result") or []:
        for ts_ns, line in reversed(stream.get("values") or []):
            if len(logs) >= max(1, min(int(limit), 100)):
                break
            digest = hashlib.sha1(f"{ts_ns}|{line}".encode("utf-8")).hexdigest()[:12]
            detected = "INFO"
            upper = line.upper()
            for candidate in ("ERROR", "WARN", "INFO", "DEBUG", "FATAL"):
                if candidate in upper:
                    detected = "ERROR" if candidate == "FATAL" else candidate
                    break
            logs.append({
                "log_id": f"log_{digest}",
                "ts": datetime.fromtimestamp(int(ts_ns) / 1e9, tz=timezone.utc).isoformat(timespec="seconds"),
                "level": detected,
                "message": line[:400],
                "source": "loki",
            })
    return {
        "service": service,
        "window_minutes": window,
        "filters": {"keyword": keyword, "level": level_value or None, "limit": limit},
        "count": len(logs),
        "matched": len(logs),
        "logs": logs,
        "data_source": "loki",
    }
