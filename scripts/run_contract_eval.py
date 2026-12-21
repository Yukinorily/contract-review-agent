"""Contract review evaluation over synthetic sample contracts (v0.6 → v1.0).

Metrics (rule-level, coarse):
- issue recall: fraction of expected risk rules that produced at least one finding;
- missing-clause recall: fraction of expected missing rules detected structurally;
- extra rules: rules that produced findings but were not expected (false-positive signal);
- quote validity: non-empty quotes that are exact substrings of the stored contract text.

The sample set is tiny and synthetic; treat numbers as a smoke test / direction,
not as evidence of real-world legal review quality.

Usage:
    python scripts/run_contract_eval.py
    python scripts/run_contract_eval.py --rules-only
    python scripts/run_contract_eval.py --gate --min-recall 0.75 --max-extra 1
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

from app import contracts, store  # noqa: E402
from app.config import Settings  # noqa: E402


def run_case(settings: Settings, case: dict) -> dict:
    path = APP_DIR / "sample_contracts" / case["file"]
    # ignore_cleanup_errors: Windows may keep the SQLite file handle briefly after the last query
    with tempfile.TemporaryDirectory(prefix="contract_eval_", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp) / "app.db"
        store.init_db(work)
        # contract review uses SQLite only; disable vector index side effects by using a temp db
        run_settings = dataclasses.replace(settings, db_path=work)
        outcome = contracts.ingest_contract(
            run_settings,
            path.name,
            path.read_bytes(),
            contract_type=case.get("contract_type") or "purchase_service",
            stance=case.get("stance") or "party_a",
            department="general",
            classification="internal",
            uploaded_by="eval",
        )
        contract = store.get_contract(work, outcome["contract"]["id"])
        reviewed = contracts.run_contract_review(run_settings, contract, actor="eval")
        full_text = contract["full_text"]
        findings = reviewed["findings"]
        review = reviewed["review"]
        found_rules = sorted({item["rule_id"] for item in findings})
        found_missing = sorted(
            {item["rule_id"] for item in findings if item["category"] == "missing"}
        )
        expected = sorted(set(case.get("expected_rules") or []))
        expected_missing = sorted(set(case.get("expected_missing") or []))
        matched = sorted(set(found_rules) & set(expected))
        extra = sorted(set(found_rules) - set(expected))
        matched_missing = sorted(set(found_missing) & set(expected_missing))
        quotes = [item for item in findings if item.get("quote")]
        valid_quotes = [item for item in quotes if item["quote"] in full_text]
        actionable = [
            item for item in findings
            if item.get("action") in {"replace", "insert", "delete"}
            and (item.get("action") == "delete" or item.get("replacement_text"))
        ]
        return {
            "file": case["file"],
            "description": case.get("description") or "",
            "mode": review["mode"],
            "review_status": review["status"],
            "warning": review.get("warning"),
            "expected_rules": expected,
            "found_rules": found_rules,
            "matched_rules": matched,
            "extra_rules": extra,
            "expected_missing": expected_missing,
            "found_missing": found_missing,
            "matched_missing": matched_missing,
            "findings_count": len(findings),
            "high": sum(1 for item in findings if item["severity"] == "high"),
            "medium": sum(1 for item in findings if item["severity"] == "medium"),
            "low": sum(1 for item in findings if item["severity"] == "low"),
            "quotes_total": len(quotes),
            "quotes_valid": len(valid_quotes),
            "actionable_total": len(actionable),
            "pii_redacted": review.get("pii_redacted", 0),
            "validator_applied": bool(review.get("validator_applied")),
            "dropped_unverified": review.get("dropped_unverified", 0),
            "dropped_validator": review.get("dropped_validator", 0),
            "latency_ms": review.get("latency_ms"),
            "input_tokens": review.get("input_tokens"),
            "output_tokens": review.get("output_tokens"),
            "cost": review.get("cost"),
            "review_id": review["id"],
            "findings": [
                {
                    "id": item["id"],
                    "rule_id": item["rule_id"],
                    "severity": item["severity"],
                    "clause_id": item.get("clause_id"),
                    "source": item.get("source"),
                    "category": item.get("category"),
                    "action": item.get("action"),
                    "negotiation_tier": item.get("negotiation_tier"),
                    "has_replacement": bool(item.get("replacement_text")),
                    "quote": item.get("quote"),
                    "issue": item.get("issue"),
                }
                for item in findings
            ],
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate contract review on synthetic contracts.")
    parser.add_argument("--rules-only", action="store_true", help="disable LLM and only run deterministic rules/heuristics")
    parser.add_argument("--limit", type=int, default=0, help="limit number of cases (0 = all)")
    parser.add_argument("--gate", action="store_true", help="exit 1 when metrics miss thresholds")
    parser.add_argument("--min-recall", type=float, default=0.75)
    parser.add_argument("--max-extra", type=int, default=1, help="max total unexpected rules allowed across cases")
    parser.add_argument("--json-out", default="", help="optional path to write full JSON results")
    args = parser.parse_args()

    settings = Settings.from_env()
    if args.rules_only:
        settings = dataclasses.replace(settings, llm_api_key="")
    cases = json.loads((APP_DIR / "eval" / "contract_cases.json").read_text(encoding="utf-8"))
    if args.limit > 0:
        cases = cases[: args.limit]
    print(f"模式：{'仅规则/启发式（无 LLM）' if args.rules_only else '真实 LLM + 规则'} | 样本合同：{len(cases)} 份")
    if not args.rules_only:
        print(f"模型：{'已配置 ' + settings.llm_model if settings.llm_enabled else '未配置（将自动降级为规则检查）'}")

    results = []
    for case in cases:
        result = run_case(settings, case)
        results.append(result)
        recall = (
            f"{len(result['matched_rules'])}/{len(result['expected_rules'])}"
            if result["expected_rules"]
            else "n/a（期望 0）"
        )
        print(f"\n[{case['file']}] mode={result['mode']} status={result['review_status']} findings={result['findings_count']} "
              f"latency={result['latency_ms']}ms tokens={result['input_tokens']}->{result['output_tokens']}")
        print(f"  expected rules = {result['expected_rules']}")
        print(f"  found rules    = {result['found_rules']}  (matched={recall}, extra={result['extra_rules']})")
        if result["expected_missing"]:
            print(f"  missing expected={result['expected_missing']} detected={result['found_missing']}")
        print(f"  quotes valid = {result['quotes_valid']}/{result['quotes_total']} | actionable = {result['actionable_total']} | "
              f"dropped_unverified={result['dropped_unverified']} dropped_validator={result['dropped_validator']}")
        if result.get("warning"):
            print(f"  warning: {result['warning']}")
        for item in result["findings"]:
            quote = (item["quote"] or "").replace("\n", " ")
            if len(quote) > 42:
                quote = quote[:42] + "…"
            print(f"    - {item['rule_id']} [{item['severity']}/{item['source']}/{item['category']}] {item['clause_id'] or '-'} | {quote}")

    expected_total = sum(len(r["expected_rules"]) for r in results)
    matched_total = sum(len(r["matched_rules"]) for r in results)
    missing_expected_total = sum(len(r["expected_missing"]) for r in results)
    missing_matched_total = sum(len(r["matched_missing"]) for r in results)
    extra_total = sum(len(r["extra_rules"]) for r in results)
    quotes_total = sum(r["quotes_total"] for r in results)
    quotes_valid = sum(r["quotes_valid"] for r in results)
    issue_recall = matched_total / expected_total if expected_total else 1.0
    missing_recall = missing_matched_total / missing_expected_total if missing_expected_total else None
    quote_validity = quotes_valid / quotes_total if quotes_total else 1.0
    print("\n汇总：")
    print(f"  问题规则召回率 = {matched_total}/{expected_total} ({issue_recall:.1%})")
    if missing_recall is not None:
        print(f"  缺失条款召回率 = {missing_matched_total}/{missing_expected_total} ({missing_recall:.1%})")
    print(f"  规则级误报（未在预期集合中的规则数）= {extra_total}")
    print(f"  引用逐字校验通过 = {quotes_valid}/{quotes_total} ({quote_validity:.1%})")
    actionable_total = sum(r["actionable_total"] for r in results)
    findings_total = sum(r["findings_count"] for r in results)
    print(f"  可执行修订（含改写/新增/删除文本）占发现总数 = {actionable_total}/{findings_total}")
    dropped_validator_total = sum(r["dropped_validator"] for r in results)
    print(f"  独立校验丢弃的发现合计 = {dropped_validator_total}")
    print("  说明：样本为 4 份合成合同（含 1 份高风险、1 份缺条款、1 份对照、1 份交叉一致性冲突），指标仅作冒烟与方向参考，不代表真实合同审查质量。")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  明细已写入：{args.json_out}")

    if args.gate:
        failures = []
        if issue_recall < args.min_recall:
            failures.append(f"issue_recall {issue_recall:.3f} < {args.min_recall:.3f}")
        if extra_total > args.max_extra:
            failures.append(f"extra_rules {extra_total} > {args.max_extra}")
        if quote_validity < 1.0:
            failures.append(f"quote_validity {quote_validity:.3f} < 1.0")
        if failures:
            print("GATE: FAIL - " + "; ".join(failures))
            sys.exit(1)
        print("GATE: PASS")


if __name__ == "__main__":
    main()
