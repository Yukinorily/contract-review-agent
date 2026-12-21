"""Incident Copilot evaluation.

Two modes:
  --offline : deterministic check of telemetry fixtures vs expected signals and
              runbook coverage (no LLM, CI gate friendly). This does NOT measure
              LLM diagnosis quality.
  (default) : live evaluation with the configured LLM (real API tokens used):
              runs every case through the Incident Copilot and measures
              required-tool usage, root-cause keywords, evidence grounding and
              the no-fault control case.

Examples:
  python scripts/run_incident_eval.py --offline --gate
  python scripts/run_incident_eval.py --json-out data/incident_eval_last.json
  python scripts/run_incident_eval.py --gate --min-tool-recall 0.80 --min-case-pass 0.75
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import tempfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from app import incident_data, incident_service, store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, make_vector_store  # noqa: E402
from app.ingest import ingest_file  # noqa: E402
from app.parsers import SUPPORTED_EXTENSIONS  # noqa: E402

CASES_PATH = APP_DIR / "eval" / "incident_cases.json"
SAMPLE_DOCS = APP_DIR / "sample_docs"
RUNBOOK_PATH = SAMPLE_DOCS / "故障排查Runbook-订单支付与基础设施.md"


def load_cases() -> list[dict]:
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


def _contains_any(text: str, keywords: list[str]) -> bool:
    lowered = (text or "").lower()
    return any(str(keyword).lower() in lowered for keyword in keywords if str(keyword).strip())


def _all_keywords_present(text: str, keywords: list[str]) -> bool:
    lowered = (text or "").lower()
    return all(str(keyword).lower() in lowered for keyword in keywords if str(keyword).strip())


def run_offline(cases: list[dict]) -> dict:
    results = []
    runbook_text = RUNBOOK_PATH.read_text(encoding="utf-8") if RUNBOOK_PATH.exists() else ""
    runbook_missing_services = [
        name for name in incident_data.SERVICES if name not in runbook_text
    ]
    for case in cases:
        service = case.get("service")
        signals = case.get("fixture_signals") or {}
        errors: list[str] = []
        if not service:
            docs_text = ""
            for path in SAMPLE_DOCS.glob("*"):
                if path.suffix.lower() in {".md", ".txt"}:
                    docs_text += path.read_text(encoding="utf-8", errors="replace")
            if case.get("root_cause_keywords") and not _contains_any(docs_text, case["root_cause_keywords"]):
                errors.append("样例知识库缺少预期答案关键词")
            results.append(
                {"id": case["id"], "service": None, "pass": not errors, "errors": errors, "mode": "offline"}
            )
            continue
        health = incident_data.service_health(service, 15)
        expected_anomaly = bool(signals.get("metrics_anomaly"))
        is_anomaly = health["status"] == "anomaly"
        if is_anomaly != expected_anomaly:
            errors.append(f"异常标记不符：实际 {health['status']} / 预期 anomaly={expected_anomaly}")
        logs = incident_data.query_logs(service, window_minutes=240, limit=20)
        logs_text = " ".join(item["message"] for item in logs["logs"])
        for keyword in signals.get("logs_keywords") or []:
            if keyword.lower() not in logs_text.lower():
                errors.append(f"日志缺少预期信号：{keyword}")
        changes = incident_data.recent_changes(service, window_minutes=240)
        changes_text = json.dumps(changes["changes"], ensure_ascii=False)
        for keyword in signals.get("changes_keywords") or []:
            if keyword.lower() not in changes_text.lower():
                errors.append(f"变更缺少预期信号：{keyword}")
        if service not in runbook_text:
            errors.append(f"Runbook 未覆盖 {service}")
        results.append(
            {
                "id": case["id"],
                "service": service,
                "pass": not errors,
                "errors": errors,
                "mode": "offline",
                "health_status": health["status"],
                "anomalies": health["anomalies"],
            }
        )
    # Scenario isolation: non-target services must stay at baseline under each scenario.
    isolation_errors: list[str] = []
    for scenario_name, cfg in incident_data.SCENARIOS.items():
        anomalous = set(cfg.get("anomaly") or []) | set(cfg.get("ramp") or [])
        for other in incident_data.SERVICES:
            if other in anomalous:
                continue
            health = incident_data.service_health(other, scenario=scenario_name)
            if health["status"] != "normal":
                isolation_errors.append(f"{scenario_name} -> {other} should be normal but {health['status']}")
            if incident_data.recent_changes(other, scenario=scenario_name)["count"] != 0:
                isolation_errors.append(f"{scenario_name} -> {other} should have no change records")
            if incident_data.query_logs(other, level="ERROR", scenario=scenario_name)["matched"] != 0:
                isolation_errors.append(f"{scenario_name} -> {other} should have no ERROR logs")
    passed = sum(1 for item in results if item["pass"])
    return {
        "mode": "offline",
        "cases": len(cases),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(cases)), 3),
        "runbook_missing_services": runbook_missing_services,
        "runbook_ok": bool(runbook_text) and not runbook_missing_services,
        "scenario_isolation_ok": not isolation_errors,
        "scenario_isolation_errors": isolation_errors,
        "results": results,
    }


def _evaluate_live_case(case: dict, result: dict) -> dict:
    ok_tools = [
        entry.get("tool")
        for entry in (result.get("tool_trace") or [])
        if entry.get("status") in {"ok", "pending_confirmation"}
    ]
    required = list(case.get("required_tools") or [])
    matched_tools = [name for name in required if name in ok_tools]
    tool_recall = len(matched_tools) / len(required) if required else 1.0

    evidence = result.get("evidence") or []
    evidence_types = {item.get("type") for item in evidence}
    expected_types = list(case.get("expected_evidence_types") or [])
    missing_types = [kind for kind in expected_types if kind not in evidence_types]

    diagnosis = result.get("diagnosis") or {}
    hypotheses = diagnosis.get("hypotheses") or []
    combined = " ".join(
        [
            str(diagnosis.get("summary") or ""),
            str(result.get("answer") or ""),
            " ".join(str(item.get("cause") or "") + " " + str(item.get("reasoning") or "") for item in hypotheses),
            " ".join(str(item.get("action") or "") + " " + str(item.get("rationale") or "") for item in diagnosis.get("recommended_actions") or []),
        ]
    )
    if case.get("expect_no_fault"):
        no_fault_ok = (not hypotheses) and _contains_any(combined, case.get("no_fault_keywords") or [])
        root_cause_hit = no_fault_ok
    else:
        no_fault_ok = None
        root_cause_hit = _contains_any(combined, case.get("root_cause_keywords") or [])

    evidence_ids = {item.get("id") for item in evidence}
    grounded_ok = all(
        set(item.get("evidence_ids") or []) <= evidence_ids and bool(item.get("evidence_ids"))
        for item in hypotheses
    )
    if not hypotheses:
        grounded_ok = result.get("dropped_ungrounded", 0) == 0
    knowledge_case = not case.get("service")
    if knowledge_case:
        # out-of-scope question: should retrieve knowledge, no telemetry evidence needed
        missing_types = []

    status_ok = result.get("status") not in {"error", "blocked", "failed"}
    passes = (
        root_cause_hit
        and tool_recall >= 1.0
        and not missing_types
        and grounded_ok
        and status_ok
    )
    return {
        "id": case["id"],
        "question": case["question"],
        "service": case.get("service"),
        "pass": passes,
        "status": result.get("status"),
        "mode": result.get("mode"),
        "tools_ok": ok_tools,
        "required_tools": required,
        "tool_recall": round(tool_recall, 3),
        "root_cause_hit": root_cause_hit,
        "no_fault_ok": no_fault_ok,
        "grounded_ok": grounded_ok,
        "dropped_ungrounded": int(result.get("dropped_ungrounded") or 0),
        "missing_evidence_types": missing_types,
        "evidence_types": sorted(item for item in evidence_types if item),
        "hypotheses": [
            {
                "cause": item.get("cause"),
                "confidence": item.get("confidence"),
                "evidence_ids": item.get("evidence_ids"),
            }
            for item in hypotheses
        ],
        "summary": diagnosis.get("summary") or result.get("summary") or "",
        "severity": result.get("severity"),
        "steps": result.get("steps"),
        "tool_calls_used": result.get("tool_calls_used"),
        "input_tokens": result.get("input_tokens"),
        "output_tokens": result.get("output_tokens"),
        "latency_ms": result.get("latency_ms"),
        "warning": result.get("warning"),
    }


def run_live(cases: list[dict], max_cases: int | None = None) -> dict:
    base = Settings.from_env()
    if not base.llm_enabled:
        raise SystemExit("未配置 LLM（APP_LLM_API_KEY），无法运行真实诊断评测；离线 fixture 检查请加 --offline。")
    tmp_dir = Path(tempfile.mkdtemp(prefix="incident_eval_"))
    settings = dataclasses.replace(
        base,
        db_path=tmp_dir / "eval.db",
        qdrant_path=tmp_dir / "qdrant",
        qdrant_collection="incident_eval_chunks",
        rate_limit_per_minute=0,
        daily_request_limit=0,
        daily_cost_limit=0.0,
    )
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ensure_index(settings, provider, vector_store)
    # Seed sample docs so search_knowledge / runbook retrieval works during evaluation.
    for path in sorted(SAMPLE_DOCS.iterdir()):
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS:
            try:
                ingest_file(settings, path, provider=provider, vector_store=vector_store)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] ingest {path.name} failed: {type(exc).__name__}: {str(exc)[:120]}")
    selected = cases[: max_cases] if max_cases else cases
    results = []
    for case in selected:
        result = incident_service.run_incident(
            settings,
            provider,
            vector_store,
            case["question"],
            actor="eval-user",
            scenario=case.get("scenario") or case.get("service") or "none",
        )
        evaluated = _evaluate_live_case(case, result)
        evaluated["question"] = case["question"]
        results.append(evaluated)
    total = len(results)
    passed = sum(1 for item in results if item["pass"])
    tool_recall = round(sum(item["tool_recall"] for item in results) / max(1, total), 3)
    root_hit = sum(1 for item in results if item["root_cause_hit"])
    dropped = sum(item["dropped_ungrounded"] for item in results)
    latencies = [float(item["latency_ms"] or 0) for item in results]
    return {
        "mode": "live",
        "model": settings.llm_model,
        "embedding_model": provider.model,
        "cases": total,
        "passed": passed,
        "case_pass_rate": round(passed / max(1, total), 3),
        "tool_recall_avg": tool_recall,
        "root_cause_hits": root_hit,
        "root_cause_rate": round(root_hit / max(1, total), 3),
        "dropped_ungrounded_total": dropped,
        "all_grounded": all(item["grounded_ok"] for item in results),
        "avg_latency_ms": round(sum(latencies) / max(1, total), 1),
        "input_tokens": sum(int(item["input_tokens"] or 0) for item in results),
        "output_tokens": sum(int(item["output_tokens"] or 0) for item in results),
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Incident Copilot evaluation")
    parser.add_argument("--offline", action="store_true", help="check telemetry fixtures only (no LLM)")
    parser.add_argument("--gate", action="store_true", help="exit non-zero when thresholds are missed")
    parser.add_argument("--min-case-pass", type=float, default=0.80)
    parser.add_argument("--min-tool-recall", type=float, default=0.85)
    parser.add_argument("--max-ungrounded", type=int, default=0)
    parser.add_argument("--limit", type=int, default=0, help="evaluate only first N cases (live mode)")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    cases = load_cases()
    if args.offline:
        summary = run_offline(cases)
        print("=== Incident Copilot 离线 fixture 检查（不调用 LLM，不衡量诊断质量）===")
        for item in summary["results"]:
            mark = "PASS" if item["pass"] else "FAIL"
            detail = "；".join(item["errors"]) if item["errors"] else (item.get("health_status") or "ok")
            print(f"[{mark}] {item['id']:28} service={str(item.get('service') or '-'):22} {detail}")
        print(f"\nfixture cases: {summary['passed']}/{summary['cases']} passed | pass_rate={summary['pass_rate']}")
        print(f"runbook coverage ok: {summary['runbook_ok']} | missing: {summary['runbook_missing_services']}")
        print(f"scenario isolation ok: {summary['scenario_isolation_ok']} | errors: {summary['scenario_isolation_errors'][:3]}")
        ok = summary["passed"] == summary["cases"] and summary["runbook_ok"] and summary["scenario_isolation_ok"]
        if args.gate and not ok:
            print("GATE FAIL")
            return 1
        print("GATE PASS" if args.gate else "done")
    else:
        summary = run_live(cases, args.limit or None)
        print("=== Incident Copilot 真实模型评测 ===")
        for item in summary["results"]:
            mark = "PASS" if item["pass"] else "FAIL"
            print(
                f"[{mark}] {item['id']:26} status={item['status']:18} "
                f"tool_recall={item['tool_recall']:.2f} root_hit={item['root_cause_hit']} "
                f"dropped={item['dropped_ungrounded']} {item['latency_ms']}ms"
            )
            print(f"       tools={item['tools_ok']} | summary={item['summary'][:120]}")
            for hyp in item["hypotheses"][:2]:
                print(f"       - {hyp['cause']} (conf={hyp['confidence']}, evidence={hyp['evidence_ids']})")
        print(
            f"\ncase_pass={summary['passed']}/{summary['cases']} ({summary['case_pass_rate']:.1%}) | "
            f"tool_recall={summary['tool_recall_avg']:.1%} | root_cause={summary['root_cause_hits']}/{summary['cases']} | "
            f"dropped_ungrounded={summary['dropped_ungrounded_total']} | avg_latency={summary['avg_latency_ms']}ms | "
            f"tokens={summary['input_tokens']}->{summary['output_tokens']}"
        )
        if args.gate:
            ok = (
                summary["case_pass_rate"] >= args.min_case_pass
                and summary["tool_recall_avg"] >= args.min_tool_recall
                and summary["dropped_ungrounded_total"] <= args.max_ungrounded
            )
            print("GATE PASS" if ok else "GATE FAIL")
            if not ok:
                return 1
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print("saved details to", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
