"""Simulated internal telemetry for the Incident Copilot (v1.1).

The data mirrors what a real internal API (metrics / logs / change records)
would return so the Agent tools can be exercised offline and in tests. Swap this
module for HTTP clients (Prometheus / Loki / Grafana / GitLab / CMDB) when
connecting a real environment; the tool layer in ``incident_service`` only
depends on these functions.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

SERVICES: dict[str, dict[str, Any]] = {
    "gateway-api": {
        "title": "接入网关 API Gateway",
        "description": "对外统一入口，负责鉴权转发、限流与路由",
        "owner_department": "platform",
        "tier": "P1",
        "dependencies": ["order-service", "payment-service", "auth-service"],
    },
    "order-service": {
        "title": "订单服务",
        "description": "订单创建、库存预占与状态流转",
        "owner_department": "engineering",
        "tier": "P1",
        "dependencies": ["mysql-primary", "cache-redis", "payment-service"],
    },
    "payment-service": {
        "title": "支付服务",
        "description": "支付下单、回调与对账",
        "owner_department": "engineering",
        "tier": "P1",
        "dependencies": ["mysql-primary", "bank-gateway"],
    },
    "mysql-primary": {
        "title": "MySQL 主库",
        "description": "核心交易关系型数据库",
        "owner_department": "platform",
        "tier": "P0",
        "dependencies": [],
    },
    "cache-redis": {
        "title": "Redis 缓存集群",
        "description": "会话、热点数据与分布式锁缓存",
        "owner_department": "platform",
        "tier": "P1",
        "dependencies": [],
    },
    "notification-service": {
        "title": "通知服务",
        "description": "短信 / 邮件 / 站内信发送",
        "owner_department": "engineering",
        "tier": "P2",
        "dependencies": ["sms-gateway", "email-gateway"],
    },
    "report-service": {
        "title": "报表服务",
        "description": "经营报表与定时统计任务",
        "owner_department": "engineering",
        "tier": "P2",
        "dependencies": ["mysql-primary"],
    },
}

_BASELINE: dict[str, dict[str, float]] = {
    "gateway-api": {"qps": 1480, "error_rate_pct": 0.25, "p95_latency_ms": 95, "cpu_pct": 42, "memory_pct": 58},
    "order-service": {"qps": 420, "error_rate_pct": 0.30, "p95_latency_ms": 180, "cpu_pct": 45, "memory_pct": 55},
    "payment-service": {"qps": 260, "error_rate_pct": 0.40, "p95_latency_ms": 210, "cpu_pct": 40, "memory_pct": 52},
    "mysql-primary": {
        "qps": 3200, "error_rate_pct": 0.10, "p95_latency_ms": 12, "cpu_pct": 55, "memory_pct": 68, "disk_usage_pct": 61,
    },
    "cache-redis": {"qps": 5200, "error_rate_pct": 0.05, "p95_latency_ms": 4, "cpu_pct": 35, "memory_pct": 64},
    "notification-service": {"qps": 120, "error_rate_pct": 0.20, "p95_latency_ms": 140, "cpu_pct": 28, "memory_pct": 40},
    "report-service": {"qps": 80, "error_rate_pct": 0.20, "p95_latency_ms": 280, "cpu_pct": 35, "memory_pct": 48},
}

# current values for the simulated incident window; report-service has a mild
# traffic ramp (scheduled batch) but normal error rate / latency / resources.
_ANOMALY: dict[str, dict[str, Any]] = {
    "gateway-api": {
        "since_minutes_ago": 16,
        "values": {"qps": 1120, "error_rate_pct": 21.6, "p95_latency_ms": 1850, "cpu_pct": 74, "memory_pct": 60},
    },
    "order-service": {
        "since_minutes_ago": 12,
        "values": {"qps": 390, "error_rate_pct": 18.4, "p95_latency_ms": 870, "cpu_pct": 82, "memory_pct": 57},
    },
    "payment-service": {
        "since_minutes_ago": 25,
        "values": {"qps": 96, "error_rate_pct": 9.8, "p95_latency_ms": 2420, "cpu_pct": 78, "memory_pct": 61},
    },
    "mysql-primary": {
        "since_minutes_ago": 35,
        "values": {
            "qps": 1800, "error_rate_pct": 6.4, "p95_latency_ms": 460, "cpu_pct": 71,
            "memory_pct": 73, "disk_usage_pct": 96.4,
        },
    },
    "cache-redis": {
        "since_minutes_ago": 20,
        "values": {"qps": 4100, "error_rate_pct": 0.8, "p95_latency_ms": 110, "cpu_pct": 58, "memory_pct": 94.2},
    },
    "notification-service": {
        "since_minutes_ago": 10,
        "values": {"qps": 0, "error_rate_pct": 96.0, "p95_latency_ms": 3000, "cpu_pct": 2, "memory_pct": 12},
    },
}

# report-service has a mild traffic ramp (scheduled reports) but normal health.
_RAMP: dict[str, dict[str, Any]] = {
    "report-service": {
        "since_minutes_ago": 25,
        "values": {"qps": 240, "error_rate_pct": 0.22, "p95_latency_ms": 318, "cpu_pct": 56, "memory_pct": 50},
    },
}

# Only one simulated scenario is active at a time so dependencies stay normal
# unless the scenario itself targets them (mirrors a real point-in-time cluster).
SCENARIOS: dict[str, dict[str, list[str]]] = {
    "gateway-api": {"anomaly": ["gateway-api"], "ramp": []},
    "order-service": {"anomaly": ["order-service"], "ramp": []},
    "payment-service": {"anomaly": ["payment-service"], "ramp": []},
    "mysql-primary": {"anomaly": ["mysql-primary"], "ramp": []},
    "cache-redis": {"anomaly": ["cache-redis"], "ramp": []},
    "notification-service": {"anomaly": ["notification-service"], "ramp": []},
    "report-service": {"anomaly": [], "ramp": ["report-service"]},
    "none": {"anomaly": [], "ramp": []},
}


def normalize_scenario(value: str | None, *, default_service: str | None = None) -> str:
    text = str(value or "").strip().lower()
    if not text and default_service:
        return default_service if default_service in SCENARIOS else "none"
    if text in SCENARIOS:
        return text
    mapped = normalize_service(text)
    if mapped and mapped in SCENARIOS:
        return mapped
    return "none"


_LOGS: dict[str, list[dict[str, Any]]] = {
    "gateway-api": [
        {"id": "LOG-GW-001", "minutes_ago": 2, "level": "ERROR", "message": "upstream resolve failed: auth-service.prod.svc.cluster.local: no such host"},
        {"id": "LOG-GW-002", "minutes_ago": 5, "level": "ERROR", "message": "dial tcp: lookup auth-service.prod.svc.cluster.local on 10.96.0.10:53: server misbehaving"},
        {"id": "LOG-GW-003", "minutes_ago": 8, "level": "ERROR", "message": "proxy error: upstream auth-service unavailable, returning 502"},
        {"id": "LOG-GW-004", "minutes_ago": 12, "level": "WARN", "message": "circuit breaker OPEN for upstream auth-service (failure rate 64%)"},
        {"id": "LOG-GW-022", "minutes_ago": 22, "level": "INFO", "message": "config reload completed: upstream.auth_service.host=auth-service.prod.svc.cluster.local"},
        {"id": "LOG-GW-040", "minutes_ago": 40, "level": "INFO", "message": "health check ok upstream order-service"},
    ],
    "order-service": [
        {"id": "LOG-ORD-001", "minutes_ago": 1, "level": "ERROR", "message": "inventory lock acquire timeout: lockKey=order:create:8842, waitMs=500"},
        {"id": "LOG-ORD-003", "minutes_ago": 3, "level": "ERROR", "message": "create order failed: InventoryLockException: inventory lock timeout"},
        {"id": "LOG-ORD-004", "minutes_ago": 7, "level": "ERROR", "message": "POST /api/orders returned 500 (inventory.lock.v2 enabled)"},
        {"id": "LOG-ORD-005", "minutes_ago": 9, "level": "WARN", "message": "inventory lock contention high: retry queue depth=120"},
        {"id": "LOG-ORD-024", "minutes_ago": 24, "level": "INFO", "message": "feature flag inventory.lock.v2 rollout changed to 100%"},
        {"id": "LOG-ORD-045", "minutes_ago": 45, "level": "INFO", "message": "order export scheduled job completed"},
    ],
    "payment-service": [
        {"id": "LOG-PAY-001", "minutes_ago": 2, "level": "ERROR", "message": "connection pool exhausted: active=100 idle=0 max=100 waitTimeout=3000ms"},
        {"id": "LOG-PAY-002", "minutes_ago": 4, "level": "ERROR", "message": "Failed to obtain JDBC connection: HikariPool-1 - Connection is not available, request timed out after 3000ms"},
        {"id": "LOG-PAY-003", "minutes_ago": 7, "level": "WARN", "message": "slow query detected: SELECT ... FROM payment_order WHERE merchant_id = ? AND created_at > ? ORDER BY created_at DESC took 3240ms"},
        {"id": "LOG-PAY-004", "minutes_ago": 10, "level": "ERROR", "message": "reconcile job failed: timeout waiting for DB connection"},
        {"id": "LOG-PAY-035", "minutes_ago": 35, "level": "INFO", "message": "feature flag payment.reconcile.v2 enabled for all merchants"},
        {"id": "LOG-PAY-060", "minutes_ago": 60, "level": "INFO", "message": "payment callback success rate 99.98% in previous hour"},
    ],
    "mysql-primary": [
        {"id": "LOG-DBM-001", "minutes_ago": 2, "level": "ERROR", "message": "Disk space critically low: /var/lib/mysql 96% used, writes suspended"},
        {"id": "LOG-DBM-002", "minutes_ago": 5, "level": "ERROR", "message": "binlog write failed: No space left on device (errno 28)"},
        {"id": "LOG-DBM-003", "minutes_ago": 9, "level": "WARN", "message": "general_log enabled and growing: general_log_file=/var/lib/mysql/general.log size=48GB"},
        {"id": "LOG-DBM-004", "minutes_ago": 15, "level": "ERROR", "message": "Aborted connection: mysqld cannot allocate disk space"},
        {"id": "LOG-DBM-038", "minutes_ago": 38, "level": "INFO", "message": "slow query log rotated"},
        {"id": "LOG-DBM-055", "minutes_ago": 55, "level": "INFO", "message": "innodb buffer pool hit ratio 99.7%"},
    ],
    "cache-redis": [
        {"id": "LOG-RDS-001", "minutes_ago": 2, "level": "WARN", "message": "maxmemory reached (2.00gb), evicting keys with policy allkeys-lru"},
        {"id": "LOG-RDS-006", "minutes_ago": 6, "level": "WARN", "message": "evicted_keys rate 3200/s, cache hit rate dropped to 61%"},
        {"id": "LOG-RDS-011", "minutes_ago": 11, "level": "ERROR", "message": "command get latency > 100ms due to eviction pressure"},
        {"id": "LOG-RDS-030", "minutes_ago": 30, "level": "INFO", "message": "CONFIG SET maxmemory 2147483648; CONFIG SET maxmemory-policy allkeys-lru"},
        {"id": "LOG-RDS-050", "minutes_ago": 50, "level": "INFO", "message": "redis persistence snapshot completed"},
    ],
    "notification-service": [
        {"id": "LOG-NTF-001", "minutes_ago": 1, "level": "ERROR", "message": "CrashLoopBackOff: container app exited with code 1 (restart count 14)"},
        {"id": "LOG-NTF-003", "minutes_ago": 3, "level": "ERROR", "message": "FATAL: missing required environment variable SMS_GATEWAY_URL"},
        {"id": "LOG-NTF-005", "minutes_ago": 5, "level": "ERROR", "message": "Readiness probe failed: connection refused (port 8080)"},
        {"id": "LOG-NTF-012", "minutes_ago": 12, "level": "INFO", "message": "rolling update started: image notification-service:2.14.0"},
        {"id": "LOG-NTF-025", "minutes_ago": 25, "level": "INFO", "message": "previous version notification-service:2.13.2 running (2 replicas)"},
    ],
    "report-service": [
        {"id": "LOG-RPT-003", "minutes_ago": 3, "level": "INFO", "message": "scheduled batch report job started: daily_settlement (hourly schedule)"},
        {"id": "LOG-RPT-006", "minutes_ago": 6, "level": "INFO", "message": "generated 128 report files in 82s, error_count=0"},
        {"id": "LOG-RPT-025", "minutes_ago": 25, "level": "INFO", "message": "user report download burst: 180 requests/min from finance team"},
    ],
}

_CHANGES: dict[str, list[dict[str, Any]]] = {
    "gateway-api": [
        {
            "change_id": "CHG-2039", "minutes_ago": 18, "type": "config",
            "title": "更新网关上游地址配置",
            "detail": "将 auth-service 上游域名从 auth-service.svc.cluster.local 改为 auth-service.prod.svc.cluster.local（ConfigMap gateway-upstreams）",
            "operator": "陈晨", "status": "已完成",
            "rollback_plan": "回滚 ConfigMap gateway-upstreams 到上一版本并热加载",
        }
    ],
    "order-service": [
        {
            "change_id": "CHG-2041", "minutes_ago": 22, "type": "feature_flag",
            "title": "放量库存预占新开关 inventory.lock.v2",
            "detail": "将 inventory.lock.v2 放量从 10% 提升到 100%，涉及 order-service 全部实例",
            "operator": "张伟", "status": "已完成",
            "rollback_plan": "将 inventory.lock.v2 放量回退到 10%",
        }
    ],
    "payment-service": [
        {
            "change_id": "CHG-2036", "minutes_ago": 35, "type": "deploy",
            "title": "上线支付对账新查询逻辑",
            "detail": "开启 payment.reconcile.v2：对账查询按 merchant_id + created_at 排序，payment_order 表约 3800 万行且缺少联合索引",
            "operator": "李娜", "status": "已完成",
            "rollback_plan": "关闭 payment.reconcile.v2 开关",
        }
    ],
    "mysql-primary": [
        {
            "change_id": "CHG-2028", "minutes_ago": 85, "type": "config",
            "title": "排查慢查询时临时开启 general_log",
            "detail": "开启 general_log 并保留 binlog 7 天，未设置 general_log 文件大小上限",
            "operator": "王强(DBA)", "status": "已完成",
            "rollback_plan": "执行 SET GLOBAL general_log=OFF 并清理/轮转日志",
        }
    ],
    "cache-redis": [
        {
            "change_id": "CHG-2044", "minutes_ago": 40, "type": "config",
            "title": "调整 Redis maxmemory 与淘汰策略",
            "detail": "将 maxmemory 从 8gb 下调为 2gb，淘汰策略由 volatile-lru 改为 allkeys-lru",
            "operator": "赵敏", "status": "已完成",
            "rollback_plan": "恢复 maxmemory 为 8gb 并改回 volatile-lru",
        }
    ],
    "notification-service": [
        {
            "change_id": "CHG-2047", "minutes_ago": 12, "type": "deploy",
            "title": "通知服务 v2.14.0 发布",
            "detail": "升级镜像 notification-service:2.14.0，移除旧配置项映射；SMS_GATEWAY_URL 改由新 ConfigMap 注入但本次未同步",
            "operator": "周涛", "status": "已完成",
            "rollback_plan": "回滚到 notification-service:2.13.2",
        }
    ],
    "report-service": [],
}


def _now_iso(now: datetime | None = None) -> datetime:
    return now or datetime.now(timezone.utc)


def _iso_at(now: datetime, minutes_ago: int) -> str:
    return (now - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def list_services() -> list[dict[str, Any]]:
    return [
        {"service": name, **meta}
        for name, meta in SERVICES.items()
    ]


def has_service(name: str) -> bool:
    return str(name or "").strip().lower() in SERVICES


def normalize_service(name: str) -> str | None:
    value = str(name or "").strip().lower()
    if value in SERVICES:
        return value
    for key in SERVICES:
        if value and (value in key or key in value):
            return key
    return None


def _metric_value(base: float, current: dict[str, Any], key: str, minutes_ago: int, window: int) -> float:
    target = float(current["values"].get(key, base))
    since = int(current.get("since_minutes_ago", 0))
    if since <= 0 or minutes_ago >= since:
        return base
    ratio = (since - minutes_ago) / max(1, since)
    ratio = min(1.0, max(0.0, ratio))
    # small deterministic ripple so graphs do not look perfectly linear
    ripple = 0.0
    if key == "qps":
        ripple = math.sin(minutes_ago * 0.9) * max(1.0, abs(target - base) * 0.03)
    elif key in {"error_rate_pct", "p95_latency_ms"}:
        ripple = math.sin(minutes_ago * 1.3) * max(0.01, abs(target - base) * 0.04)
    return base + (target - base) * ratio + ripple


def _round_metric(key: str, value: float) -> float | int:
    if key == "qps":
        return int(round(value))
    if key == "error_rate_pct":
        return round(max(0.0, value), 2)
    if key == "p95_latency_ms":
        return int(round(max(0.0, value)))
    return round(max(0.0, value), 1)


def _detect_anomalies(service: str, baseline: dict[str, float], current: dict[str, float]) -> list[str]:
    anomalies: list[str] = []
    base_err = baseline.get("error_rate_pct", 0.0)
    cur_err = current.get("error_rate_pct", 0.0)
    if cur_err > max(1.0, base_err * 3):
        anomalies.append(f"错误率 {cur_err}% 显著高于基线 {base_err}%")
    base_p95 = baseline.get("p95_latency_ms", 0.0)
    cur_p95 = current.get("p95_latency_ms", 0.0)
    if cur_p95 > max(base_p95 * 2, 500):
        anomalies.append(f"P95 延迟 {cur_p95}ms 显著高于基线 {base_p95}ms")
    base_qps = baseline.get("qps", 0.0)
    cur_qps = current.get("qps", 0.0)
    if base_qps > 0 and cur_qps < base_qps * 0.5 and service != "report-service":
        drop = round((1 - cur_qps / base_qps) * 100)
        anomalies.append(f"QPS 由 {base_qps} 降至 {cur_qps}（下降 {drop}%）")
    if current.get("cpu_pct", 0.0) >= 85:
        anomalies.append(f"CPU 使用率 {current['cpu_pct']}% 偏高")
    if current.get("memory_pct", 0.0) >= 88:
        anomalies.append(f"内存使用率 {current['memory_pct']}% 偏高")
    if "disk_usage_pct" in baseline and current.get("disk_usage_pct", 0.0) >= 85:
        anomalies.append(f"磁盘使用率 {current['disk_usage_pct']}% 接近上限")
    if "memory_pct" in current and service == "cache-redis" and current.get("memory_pct", 0.0) >= 88:
        # already covered by generic memory check; add cache-specific note once
        pass
    return anomalies


def service_health(
    service: str,
    window_minutes: int = 15,
    *,
    now: datetime | None = None,
    scenario: str | None = None,
) -> dict[str, Any]:
    key = normalize_service(service)
    if not key:
        raise ValueError(f"未知服务：{service}")
    scenario_key = normalize_scenario(scenario, default_service=key)
    scenario_cfg = SCENARIOS[scenario_key]
    window = max(1, min(int(window_minutes or 15), 1440))
    meta = SERVICES[key]
    baseline_raw = _BASELINE[key]
    if key in scenario_cfg["anomaly"]:
        current_cfg = _ANOMALY.get(key)
    elif key in scenario_cfg.get("ramp", []):
        current_cfg = _RAMP.get(key)
    else:
        current_cfg = None
    keys = list(baseline_raw.keys())
    baseline = {k: _round_metric(k, float(baseline_raw[k])) for k in keys}
    if current_cfg is None:
        current = dict(baseline)
    else:
        current = {k: _round_metric(k, float(current_cfg["values"].get(k, baseline_raw[k]))) for k in keys}

    series: list[dict[str, Any]] = []
    step = 1 if window <= 30 else max(1, window // 30)
    points = sorted(set(list(range(window, -1, -step)) + [0]), reverse=True)
    for minutes_ago in points:
        point: dict[str, Any] = {"minutes_ago": minutes_ago}
        for k in keys:
            base = float(baseline_raw[k])
            if current_cfg is None:
                point[k] = _round_metric(k, base)
            else:
                point[k] = _round_metric(k, _metric_value(base, current_cfg, k, minutes_ago, window))
        series.append(point)

    peak = {k: max(p[k] for p in series) for k in keys}
    anomalies = (
        _detect_anomalies(key, {k: float(baseline_raw[k]) for k in keys}, current)
        if current_cfg is not None
        else []
    )
    return {
        "service": key,
        "scenario": scenario_key,
        "title": meta["title"],
        "window_minutes": window,
        "owner_department": meta["owner_department"],
        "tier": meta["tier"],
        "dependencies": list(meta["dependencies"]),
        "baseline": baseline,
        "current": current,
        "peak": peak,
        "anomalies": anomalies,
        "series_tail": series[-8:],
        "status": "anomaly" if anomalies else "normal",
        "data_source": "simulated_telemetry_fixture",
        "generated_at": _iso_at(_now_iso(now), 0),
    }


def query_logs(
    service: str,
    *,
    keyword: str = "",
    level: str = "",
    window_minutes: int = 15,
    limit: int = 8,
    now: datetime | None = None,
    scenario: str | None = None,
) -> dict[str, Any]:
    key = normalize_service(service)
    if not key:
        raise ValueError(f"未知服务：{service}")
    scenario_key = normalize_scenario(scenario, default_service=key)
    anomaly_active = key in SCENARIOS[scenario_key]["anomaly"]
    window = max(1, min(int(window_minutes or 15), 1440))
    limit = max(1, min(int(limit or 8), 20))
    level_value = str(level or "").strip().upper()
    keyword_value = str(keyword or "").strip().lower()
    entries = []
    for item in _LOGS.get(key, []):
        if int(item["minutes_ago"]) > window:
            continue
        if not anomaly_active and item["level"].upper() != "INFO":
            # baseline period for non-active scenarios only emits routine INFO logs
            continue
        if level_value and item["level"].upper() != level_value:
            continue
        if keyword_value and keyword_value not in item["message"].lower():
            continue
        entries.append(
            {
                "log_id": item["id"],
                "minutes_ago": int(item["minutes_ago"]),
                "at": _iso_at(_now_iso(now), int(item["minutes_ago"])),
                "level": item["level"],
                "message": item["message"],
            }
        )
    entries.sort(key=lambda item: item["minutes_ago"])
    total = len(entries)
    return {
        "service": key,
        "scenario": scenario_key,
        "window_minutes": window,
        "filters": {"keyword": keyword, "level": level_value or None, "limit": limit},
        "matched": total,
        "truncated": total > limit,
        "logs": entries[:limit],
        "data_source": "simulated_telemetry_fixture",
    }


def recent_changes(
    service: str,
    window_minutes: int = 120,
    *,
    now: datetime | None = None,
    scenario: str | None = None,
) -> dict[str, Any]:
    key = normalize_service(service)
    if not key:
        raise ValueError(f"未知服务：{service}")
    scenario_key = normalize_scenario(scenario, default_service=key)
    anomaly_active = key in SCENARIOS[scenario_key]["anomaly"]
    window = max(1, min(int(window_minutes or 120), 1440))
    entries = []
    for item in _CHANGES.get(key, []):
        if not anomaly_active:
            break
        if int(item["minutes_ago"]) <= window:
            entries.append(
                {
                    "change_id": item["change_id"],
                    "minutes_ago": int(item["minutes_ago"]),
                    "at": _iso_at(_now_iso(now), int(item["minutes_ago"])),
                    **{k: item[k] for k in ("type", "title", "detail", "operator", "status", "rollback_plan")},
                }
            )
    entries.sort(key=lambda item: item["minutes_ago"])
    return {
        "service": key,
        "scenario": scenario_key,
        "window_minutes": window,
        "count": len(entries),
        "changes": entries,
        "data_source": "simulated_telemetry_fixture",
    }


def telemetry_snapshot(
    service: str, window_minutes: int = 15, *, now: datetime | None = None, scenario: str | None = None
) -> dict[str, Any]:
    key = normalize_service(service)
    scenario_key = normalize_scenario(scenario, default_service=key or "none")
    health = service_health(service, window_minutes, now=now, scenario=scenario_key)
    logs = query_logs(service, window_minutes=window_minutes, limit=10, now=now, scenario=scenario_key)
    changes = recent_changes(service, window_minutes=240, now=now, scenario=scenario_key)
    return {
        "service": health["service"],
        "scenario": scenario_key,
        "health": health,
        "logs": logs,
        "changes": changes,
    }


def list_scenarios() -> list[dict[str, Any]]:
    return [
        {
            "scenario": name,
            "anomaly_services": cfg["anomaly"],
            "ramp_services": cfg.get("ramp", []),
        }
        for name, cfg in SCENARIOS.items()
    ]
