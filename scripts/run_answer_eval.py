"""Optional LLM-as-judge answer evaluation on top of the retrieval question set.

For each question it calls the live RAG pipeline (real LLM, no request logging)
and asks an LLM judge to score, given ONLY the retrieved context:
- faithfulness:     are the claims in the answer supported by the cited context?
- citation_support: do the [n] citations point at context that supports them?
- answer_relevance: does the answer actually address the question?

This is a lightweight stand-in for Ragas/DeepEval, not a replacement for human
review. Judge scores inherit the judge model's biases; keep the sample small and
treat results as directional. Requires configured LLM credentials in .env.

Usage:
    python scripts/run_answer_eval.py --limit 5
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import httpx

MVP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MVP_DIR))

from app import store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, make_vector_store  # noqa: E402
from app.query_service import run_query  # noqa: E402

JUDGE_PROMPT = """你是严格的 RAG 答案评审。只根据给出的【检索资料】评价【回答】，输出一个 JSON 对象，不要输出任何其他文字。

评分范围 0.0 到 1.0：
- faithfulness：回答中的事实性结论是否都能被检索资料支持（无编造、无与资料矛盾）。
- citation_support：回答标注的 [编号] 是否对应能支持该结论的资料；无引用或引用错配应扣分。
- answer_relevance：回答是否直接、完整地回应了问题。
- reason：一句话中文说明扣分原因（满分写“ok”）。

输出格式：{"faithfulness": 0.0, "citation_support": 0.0, "answer_relevance": 0.0, "reason": "..."}"""


def _extract_scores(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"评委未返回 JSON：{text[:160]}")
    data = json.loads(match.group(0))
    return {
        "faithfulness": max(0.0, min(1.0, float(data.get("faithfulness", 0.0)))),
        "citation_support": max(0.0, min(1.0, float(data.get("citation_support", 0.0)))),
        "answer_relevance": max(0.0, min(1.0, float(data.get("answer_relevance", 0.0)))),
        "reason": str(data.get("reason") or "")[:300],
    }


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
    parser.add_argument("--limit", type=int, default=5, help="number of questions to evaluate")
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--min-faithfulness", type=float, default=0.0)
    args = parser.parse_args()

    settings = Settings.from_env()
    if not settings.llm_enabled:
        print("未配置 LLM（MVP_LLM_API_KEY），无法运行 LLM-as-judge 评测。")
        sys.exit(2)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ensure_index(settings, provider, vector_store)
    questions = json.loads((MVP_DIR / "eval" / "questions.json").read_text(encoding="utf-8"))
    sample = questions[: max(1, args.limit)]

    print(f"评委模型：{settings.llm_model} | 生成/Embedding：{provider.name}/{provider.model} | 样本：{len(sample)} 题")
    totals = {"faithfulness": 0.0, "citation_support": 0.0, "answer_relevance": 0.0}
    for index, item in enumerate(sample, start=1):
        result = run_query(
            settings,
            provider,
            vector_store,
            item["question"],
            args.top_k,
            actor="answer-eval",
            record=False,
        )
        if result["mode"] in {"no_answer", "no_documents", "blocked"} or not result.get("citations"):
            print(f"[{index}] SKIP mode={result['mode']} Q: {item['question']}")
            continue
        try:
            scores = judge(settings, item["question"], result["answer"], result["citations"])
        except Exception as exc:  # noqa: BLE001
            print(f"[{index}] JUDGE_ERROR {type(exc).__name__}: {str(exc)[:160]} Q: {item['question']}")
            continue
        for key in totals:
            totals[key] += scores[key]
        print(
            f"[{index}] faith={scores['faithfulness']:.2f} cite={scores['citation_support']:.2f} "
            f"rel={scores['answer_relevance']:.2f} | {scores['reason']} | Q: {item['question']}"
        )

    count = max(1, len(sample))
    print("\n平均分（LLM-as-judge，自动评审，仅供参考）：")
    for key, value in totals.items():
        print(f"  {key} = {value / count:.3f}")

    if totals["faithfulness"] / count < args.min_faithfulness:
        print(f"GATE: FAIL - faithfulness {totals['faithfulness'] / count:.3f} < {args.min_faithfulness:.3f}")
        sys.exit(1)


if __name__ == "__main__":
    main()
