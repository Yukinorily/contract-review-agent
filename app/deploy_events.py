"""Deploy-event ingestion (v1.6).

Closes the "changes have no real source" gap in Prometheus telemetry mode:
CI/CD (GitHub Actions, GitLab CI, Jenkins) posts deployment records to
``POST /api/incident/deployments``; incident tools then read them via
``telemetry.get_recent_changes`` and can correlate an anomaly with the deploy
that preceded it — the same "recent changes" signal mature incident copilots
(Keep / HolmesGPT data sources) rely on.

Payloads are normalised from two shapes:

- **GitLab deployment webhook** (``object_kind == "deployment"``)
- **generic CI payload**: ``{"service", "version", "commit", "actor",
  "status", "environment", "occurred_at", "detail", "rollback_plan"}``

Validation lives here (raises ``ValueError``); persistence is in
``store.record_deploy_event`` (idempotent by ``event_id``).
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

MAX_TEXT = 300


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return re.sub(r"\s+", " ", value).strip()[:limit]


def parse_timestamp(value: Any) -> str:
    """Coerce common CI timestamp formats into an ISO-8601 UTC string.

    Accepts ISO-8601 (``...Z`` / ``+08:00``), ``YYYY-MM-DD HH:MM:SS +0000``,
    and unix epoch seconds/milliseconds. Bad/absent values become "now" so a
    slightly malformed webhook still records something honest (the caller sees
    the stored ``occurred_at``).
    """
    now = datetime.now(timezone.utc)
    if value in (None, ""):
        return now.isoformat(timespec="seconds")
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        try:
            number = float(value)
            if number > 1e11:  # epoch milliseconds
                number /= 1000.0
            return datetime.fromtimestamp(number, tz=timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            return now.isoformat(timespec="seconds")
    text = str(value).strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
        except ValueError:
            return now.isoformat(timespec="seconds")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def normalize_deploy_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Map a GitLab deployment webhook or a generic CI payload to one record.

    Raises ``ValueError`` when no service can be determined.
    """
    if not isinstance(payload, dict):
        raise ValueError("部署事件必须是 JSON 对象")
    gitlab = str(payload.get("object_kind") or "").lower() == "deployment"
    if gitlab:
        project = payload.get("project") or {}
        deployable = payload.get("deployable") or {}
        commit = deployable.get("commit") or {}
        user = payload.get("user") or {}
        service = _text(project.get("name") or project.get("path_with_namespace"), 120)
        version = _text(deployable.get("ref"), 120)
        commit_sha = _text(deployable.get("sha") or commit.get("id"), 64)
        actor = _text(user.get("username") or user.get("name"), 120)
        environment = _text(payload.get("environment"), 80)
        status = _text(payload.get("status") or "success", 40)
        occurred_at = parse_timestamp(
            payload.get("status_changed_at") or payload.get("finished_at") or payload.get("created_at")
        )
        detail = _text(deployable.get("commit", {}).get("title") or deployable.get("name"), MAX_TEXT)
        title = ""
        rollback_plan = ""
        source = "gitlab"
        default_event_id = (
            f"gitlab:{payload.get('deployment_id')}" if payload.get("deployment_id") else ""
        )
    else:
        service = _text(
            payload.get("service") or payload.get("service_name") or payload.get("serviceName"), 120
        )
        version = _text(payload.get("version") or payload.get("tag") or payload.get("ref"), 120)
        commit_sha = _text(payload.get("commit") or payload.get("commit_sha") or payload.get("sha"), 64)
        actor = _text(
            payload.get("actor") or payload.get("operator") or payload.get("deployed_by")
            or payload.get("user"), 120
        )
        environment = _text(payload.get("environment") or payload.get("env"), 80)
        status = _text(payload.get("status") or payload.get("state") or "success", 40)
        occurred_at = parse_timestamp(
            payload.get("occurred_at") or payload.get("deployed_at") or payload.get("timestamp")
            or payload.get("finished_at")
        )
        title = _text(payload.get("title") or payload.get("summary"), MAX_TEXT)
        detail = _text(payload.get("detail") or payload.get("message") or payload.get("description"), MAX_TEXT)
        rollback_plan = _text(payload.get("rollback_plan") or payload.get("rollback"), MAX_TEXT)
        source = _text(payload.get("source") or "generic", 40)
        default_event_id = ""

    service = service.strip().lower()
    if not service:
        raise ValueError("部署事件缺少 service")
    if not title:
        parts = ["部署"]
        if version:
            parts.append(version)
        if environment:
            parts.append(f"到 {environment}")
        title = " ".join(parts)
    event_id = _text(payload.get("event_id"), 120) or default_event_id
    if not event_id:
        fingerprint = "|".join([service, version, commit_sha, occurred_at, status])
        event_id = "dep_" + hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
    return {
        "event_id": event_id,
        "service": service,
        "version": version,
        "commit_sha": commit_sha,
        "environment": environment,
        "actor": actor,
        "status": status,
        "title": title,
        "detail": detail,
        "rollback_plan": rollback_plan,
        "source": source,
        "occurred_at": occurred_at,
    }
