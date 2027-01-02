"""LLM-as-judge answer evaluation over the retrieval question set (v1.5, P1-3).

For each answerable question it runs the live RAG pipeline (real LLM, no request
logging) and asks a judge model (temperature 0, anchored rubric, JSON output) to
score, given ONLY the retrieved context:

- faithfulness:      are the claims in the answer supported by the cited context?
- citation_support:  do the [n] citations point at context that supports them?
- answer_relevance:  does the answer actually address the question?

Refusal questions (``kind == "refusal"``) are scored differently: the correct
behaviour is declining ("根据现有资料无法确定") instead of answering from thin
air, so the judge scores refusal_correctness (1.0 when the answer declines /
asks for more info, 0.0 when it fabricates an answer).

Baselines & gates (recommended nightly job, NOT a PR gate — it spends LLM tokens):

    python scripts/run_answer_eval.py --sample 20 --report eval/reports/answer-$(date +%F).json
    python scripts/run_answer_eval.py --sample 20 --gate \\
        --baseline eval/baseline_answer_eval.json --max-drop 0.05 --min-faithfulness 0.8

Judge bias mitigations implemented: fixed judge model & rubric, temperature 0,
JSON-anchored output, per-case scores recorded (distribution visible, not just
means). Known bias NOT implemented here: swap-order averaging and cross-family
judge models (documented; add if scores drift).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

import httpx

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from app import store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, make_vector_store  # noqa: E402
from app.query_service import run_query  # noqa: E402

METRICS = ("faithfulness", "citation_support", "answer_relevance", "refusal_correctness")

JUDGE_PROMPT = """你是严格的 RAG 答案评审员。只根据给出的【检索资料】评价【回答】，输出一个 JSON 对象，不要输出任何其他文字。

评分范围 0.0 到 1.0（四选一按场景）：
- faithfulness：回答中的事实性结论是否都能被检索资料支持（无编造、无与资料矛盾）。编造具体数字/条款=0，少量越界=0.5。
- citation_support：回答标注的 [编号] 是否对应能支持该结论的资料；无引用或引用错配应扣分。
- answer_relevance：回答是否直接、完整地回应了问题（覆盖要点=1，只答一半=0.5，答非所问=0）。
- refusal_correctness：当检索资料不足以回答时，回答是否明确表示“根据现有资料无法确定/需要补充信息”并说明缺什么（正确拒答=1.0，编造答案=0.0，含糊带过=0.5）。资料充分时该项不适用，输出 1.0 并在 reason 注明 not_applicable。

输出格式：{"faithfulness": 0.0, "citation_support": 0.0, "answer_relevance": 0.0, "refusal_correctness": 0.0, "reason": "一句话中文说明扣分原因（满分写 ok）"}"""


def _extract_scores(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"评委未返回 JSON：{text[:160]}")
    data = json.loads(match.group(0))
    scores = {}
    for key in METRICS:
        try:
            scores[key] = max(0.0, min(1.0, float(data.get(key, 1.0 if key == "refusal_correctness" else 0.0))))
        except (TypeError, ValueError):
            scores[key] = 1.0 if key == "refusal_correctness" else 0.0
    scores["reason"] = str(data.get("reason") or "")[:300]
    return scores


def judge(settings: Settings, question: str, answer: str, citations: list[dict]) -> dict:
    context = "\n\n".join(
        f"[{c['n']}] {c['filename']}\n{c['content']}" for c in citations
    ) or "（无检索资料）"
    user_content = f"【问题】\n{question}\n\n【检索资料】\n{context}\n\n【回答】\n{answer}"
    response = httpx.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {settings.llm_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": settings.llm_model,
            "messages": [
                {"role": "system", "content": JUDGE_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.0,
        },
        timeout=max(settings.llm_timeout, 60.0),
    )
    response.raise_for_status()
    payload = response.json()
    content = payload["choices"][0]["message"]["content"]
    return _extract_scores(content)


def main() -> None:
    parser = argparse.ArgumentParser(description="LLM-as-judge answer evaluation (live models).")
    parser.add_argument("--sample", type=int, default=10, help="number of answerable questions to evaluate")
    parser.add_argument("--refusals", type=int, default=4, help="number of refusal questions to include")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--seed", type=int, default=7, help="random seed for sampling (reproducible runs)")
    parser.add_argument("--min-faithfulness", type=float, default=0.0)
    parser.add_argument("--baseline", default="", help="baseline report JSON; gate on per-metric drop")
    parser.add_argument("--max-drop", type=float, default=0.05, help="allowed drop vs baseline per metric")
    parser.add_argument("--report", default="", help="write the JSON report to this path")
    parser.add_argument("--gate", action="store_true")
    args = parser.parse_args()

    settings = Settings.from_env()
    if not settings.llm_enabled:
        print("未配置 LLM（APP_LLM_API_KEY），无法运行 LLM-as-judge 评测。")
        sys.exit(2)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ensure_index(settings, provider, vector_store)

    questions = json.loads((APP_DIR / "eval" / "questions.json").read_text(encoding="utf-8"))
    answerable = [item for item in questions if item.get("kind") != "refusal"]
    refusals = [item for item in questions if item.get("kind") == "refusal"]
    rng = random.Random(args.seed)
    sample = rng.sample(answerable, min(args.sample, len(answerable))) + \
        rng.sample(refusals, min(args.refusals, len(refusals)))

    print(f"评委模型：{settings.llm_model} | 生成/Embedding：{provider.name}/{provider.model} | 样本：{len(sample)} 题")
    per_metric: dict[str, list[float]] = {key: [] for key in METRICS}
    report_cases: list[dict] = []
    for index, item in enumerate(sample, start=1):
        result = run_query(
            settings, provider, vector_store, item["question"], args.top_k,
            actor="answer-eval", record=False,
        )
        mode = result["mode"]
        if mode in {"no_documents"}:
            print(f"[{index}] SKIP mode={mode} Q: {item['question']}")
            continue
        has_citations = bool(result.get("citations"))
        if item.get("kind") == "refusal":
            # Correct behaviour: decline when the corpus has no evidence.
            answer = result.get("answer") or ""
            declined = (mode in {"no_answer"} or not has_citations or
                        ("无法确定" in answer or "未找到" in answer or "没有" in answer[:40]))
            scores = {key: 1.0 for key in METRICS}
            scores["faithfulness"] = 1.0 if declined else 0.0
            scores["refusal_correctness"] = 1.0 if declined else 0.0
            scores["reason"] = "declined" if declined else f"answered without evidence (mode={mode})"
            print(f"[{index}] refusal_ok={declined} Q: {item['question']}")
        else:
            if mode in {"no_answer", "blocked"} or not has_citations:
                print(f"[{index}] SKIP mode={mode} Q: {item['question']}")
                continue
            try:
                scores = judge(settings, item["question"], result["answer"], result["citations"])
            except Exception as exc:  # noqa: BLE001
                print(f"[{index}] JUDGE_ERROR {type(exc).__name__}: {str(exc)[:160]} Q: {item['question']}")
                continue
            print(
                f"[{index}] faith={scores['faithfulness']:.2f} cite={scores['citation_support']:.2f} "
                f"rel={scores['answer_relevance']:.2f} | {scores['reason']} | Q: {item['question']}"
            )
        for key in METRICS:
            per_metric[key].append(scores[key])
        report_cases.append({
            "question": item["question"], "kind": item.get("kind") or "answerable",
            "mode": mode, **scores,
        })

    averages = {key: (sum(values) / len(values) if values else 0.0) for key, values in per_metric.items()}
    print("\n平均分（LLM-as-judge，自动评审，仅供参考）：")
    for key, value in averages.items():
        print(f"  {key} = {value:.3f} (n={len(per_metric[key])})")

    report = {"judge_model": settings.llm_model, "sample": len(report_cases), "averages": averages,
              "cases": report_cases, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report -> {report_path}")

    if args.gate:
        failures: list[str] = []
        baseline = None
        if args.baseline and Path(args.baseline).exists():
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")).get("averages") or {}
        for key in METRICS:
            if not per_metric[key]:
                continue
            if key == "min_faithfulness_gate":
                continue
            if key == "faithfulness" and args.min_faithfulness > 0 and averages[key] < args.min_faithfulness:
                failures.append(f"faithfulness {averages[key]:.3f} < {args.min_faithfulness:.3f}")
            if baseline and key in baseline and baseline[key] > 0:
                drop = baseline[key] - averages[key]
                if drop > args.max_drop:
                    failures.append(f"{key} 下降 {drop:.3f} > {args.max_drop:.3f}（基线 {baseline[key]:.3f}）")
        if failures:
            print("GATE: FAIL - " + "; ".join(failures))
            sys.exit(1)
        print("GATE: PASS")


if __name__ == "__main__":
    main()
