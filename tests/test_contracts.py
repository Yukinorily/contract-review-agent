"""v0.6 contract review tests: clause parsing, playbook rules, quote grounding,
API ACL, human decisions and report export."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import contracts as contract_service
from app import store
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
    }
    values.update(overrides)
    return Settings(**values)


def make_client(tmp_path, **overrides):
    return TestClient(create_app(make_settings(tmp_path, **overrides)))


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    client.cookies.clear()  # keep bearer-only API semantics (cookie auth is tested separately)
    return {"Authorization": f"Bearer {response.json()['token']}"}


def upload_contract(client, filename="service_contract_missing.md", *, headers=None, **data):
    content = (SAMPLE_DIR / filename).read_bytes()
    form = {"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"}
    form.update(data)
    return client.post(
        "/api/contracts",
        headers=headers or {},
        files=[("file", (filename, content, "text/markdown"))],
        data=form,
    )


def test_segment_clauses_keeps_preamble_ids_and_offsets():
    path = SAMPLE_DIR / "software_procurement_risky.md"
    from app.parsers import parse_document

    pages = parse_document(path.name, path.read_bytes())
    full_text, clauses, mode = contract_service.segment_clauses(pages)
    assert mode == "clause"
    ids = [clause["clause_id"] for clause in clauses]
    assert ids[:3] == ["首部", "第一条", "第二条"]
    assert "第十条" in ids and len(clauses) == 11
    for clause in clauses:
        assert full_text[clause["char_start"] : clause["char_end"]] == clause["content"]
    assert any("甲方" in clause["content"] and "乙方" in clause["content"] for clause in clauses)

    # fallback: no numbered headings -> single whole-text clause
    from app.parsers import ParsedPage

    plain = [ParsedPage(text="这是一份没有条款编号的简单协议，甲方应于三日内付款。", page=1)]
    full2, clauses2, mode2 = contract_service.segment_clauses(plain)
    assert mode2 == "whole_text" and len(clauses2) == 1 and clauses2[0]["clause_id"] == "全文"
    assert clauses2[0]["content"] == full2.strip()

    # markdown-prefixed clause headings are recognised too
    md = [ParsedPage(text="# 第一条 总则\n内容一\n\n## 第二条 付款\n内容二", page=None)]
    _, clauses3, mode3 = contract_service.segment_clauses(md)
    assert mode3 == "clause" and [c["clause_id"] for c in clauses3] == ["第一条", "第二条"]


def test_locate_quote_returns_exact_source_slice():
    text = "甲方应于合同签署后 10 个工作日内支付预付款，预付款比例为合同总价的 60%。"
    quote = "甲方应于合同签署后10个工作日内支付预付款"
    located = contract_service.locate_quote(text, quote)
    assert located is not None and located in text
    assert contract_service.locate_quote(text, "合同签署后 90 个工作日内支付") is None


def test_rules_only_review_decisions_and_report(tmp_path):
    client = make_client(tmp_path)
    uploaded = upload_contract(client)
    assert uploaded.status_code == 200, uploaded.text
    payload = uploaded.json()
    contract_id = payload["contract"]["id"]
    assert payload["contract"]["clause_count"] == 7
    assert payload["contract"]["parse_mode"] == "clause"
    assert len(payload["clauses"]) == 7

    bad_type = upload_contract(client, contract_type="unknown_type")
    assert bad_type.status_code == 422 and "未知合同类型" in bad_type.json()["detail"]
    bad_stance = upload_contract(client, stance="party_c")
    assert bad_stance.status_code == 422 and "审核立场" in bad_stance.json()["detail"]

    reviewed = client.post(f"/api/contracts/{contract_id}/review").json()
    assert reviewed["review"]["mode"] == "rules_only"
    assert reviewed["review"]["status"] == "completed"
    assert "未配置 LLM" in reviewed["review"]["warning"]
    rule_ids = {item["rule_id"] for item in reviewed["findings"]}
    assert {"R06", "R07"} <= rule_ids
    for item in reviewed["findings"]:
        if item["category"] == "missing":
            assert item["quote"] == "" and item["clause_id"] is None
            assert item["source"] == "deterministic"
        else:
            assert item["quote"] and item["quote"] in next(
                c["content"] for c in payload["clauses"] if c["clause_id"] == item["clause_id"]
            )
    assert reviewed["log_id"].startswith("q_")
    assert reviewed["cost"] == 0

    finding_id = reviewed["findings"][0]["id"]
    decided = client.post(
        f"/api/contracts/{contract_id}/findings/{finding_id}/decision",
        json={"decision": "accepted", "note": "法务确认需补充"},
    ).json()
    assert decided["ok"] is True and decided["finding"]["decision"] == "accepted"
    assert decided["finding"]["decided_by"] == "demo-user"
    assert decided["finding"]["decision_note"] == "法务确认需补充"

    missing_finding = client.post(
        f"/api/contracts/{contract_id}/findings/99999/decision", json={"decision": "rejected"}
    )
    assert missing_finding.status_code == 404

    detail = client.get(f"/api/contracts/{contract_id}").json()
    assert detail["decision_counts"]["accepted"] == 1
    assert detail["risk_counts"]["high"] + detail["risk_counts"]["medium"] + detail["risk_counts"]["low"] == len(
        reviewed["findings"]
    )
    assert detail["reviews_count"] == 1

    report = client.get(f"/api/contracts/{contract_id}/report")
    assert report.status_code == 200
    assert "text/markdown" in report.headers["content-type"]
    assert "attachment" in report.headers["content-disposition"]
    assert "合同审查报告" in report.text and "不构成法律意见" in report.text
    assert "法务确认需补充" in report.text

    listing = client.get("/api/contracts").json()
    entry = next(item for item in listing["contracts"] if item["id"] == contract_id)
    assert entry["status"] == "reviewed" and entry["findings_count"] == len(reviewed["findings"])
    assert listing["types"][0]["contract_type"] == "purchase_service"
    assert "party_a" in listing["stances"]

    assert client.delete(f"/api/contracts/{contract_id}").json()["deleted"] is True
    assert client.get(f"/api/contracts/{contract_id}").status_code == 404
    assert client.get("/api/contracts").json()["contracts"] == []

    audit_actions = [item["action"] for item in store.list_audit(client.app.state.settings.db_path, 100)]
    assert "contract_upload" in audit_actions
    assert "contract_review" in audit_actions
    assert "contract_finding_decision" in audit_actions
    assert "contract_report" in audit_actions
    assert "contract_delete" in audit_actions


def test_llm_findings_require_verbatim_quotes(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key")
    contract_id = upload_contract(client, "software_procurement_risky.md").json()["contract"]["id"]
    full_text = store.get_contract(client.app.state.settings.db_path, contract_id)["full_text"]

    fake_payload = {
        "summary": "付款与责任条款明显偏向乙方，建议重点谈判。",
        "findings": [
            {
                "rule_id": "R03",
                "clause_id": "第三条",
                "quote": "合同签署后 10 个工作日内，甲方支付预付款，预付款比例为合同总价的 60%",
                "severity": "high",
                "issue": "预付款比例过高，付款与验收脱钩",
                "suggestion": "预付款降至 30% 以内，其余与验收挂钩",
                "confidence": 0.9,
            },
            {
                "rule_id": "R03",
                "clause_id": "第九条",
                "quote": "乙方应在每笔付款前向甲方开具等额合法有效的增值税专用发票",
                "severity": "medium",
                "issue": "发票条款表述可更明确",
                "suggestion": "明确发票不合规时的重开与付款顺延",
                "confidence": 0.7,
            },
            {
                "rule_id": "R03",
                "clause_id": "第三条",
                "quote": "乙方应于签约后支付 90% 预付款",
                "severity": "high",
                "issue": "编造的条款",
                "suggestion": "忽略",
                "confidence": 0.9,
            },
            {
                "rule_id": "R99",
                "clause_id": "第三条",
                "quote": "合同总价为人民币 500,000.00 元",
                "severity": "high",
                "issue": "不存在的规则",
                "suggestion": "忽略",
                "confidence": 0.8,
            },
        ],
    }
    usage = {"input_tokens": 300, "output_tokens": 120}
    monkeypatch.setattr(
        contract_service,
        "call_review_llm",
        lambda settings, system, user: (json.dumps(fake_payload, ensure_ascii=False), usage),
    )
    result = client.post(f"/api/contracts/{contract_id}/review").json()
    review = result["review"]
    assert review["mode"] == "llm_plus_rules" and review["status"] == "completed"
    assert review["model"] == "stub-model"
    assert review["input_tokens"] == 300 and review["output_tokens"] == 120
    assert review["dropped_unverified"] == 1, "fabricated quote must be dropped"
    assert review["summary"].startswith("付款与责任条款")
    assert review["log_id"].startswith("q_")

    llm_findings = [item for item in result["findings"] if item["source"] == "llm"]
    assert len(llm_findings) == 2
    for item in llm_findings:
        assert item["quote"] in full_text
        assert item["clause_id"] == "第三条", "a quote found in another clause is relocated to that clause"
    # heuristic findings also exist and all quotes are verbatim
    assert any(item["source"] == "heuristic" and item["rule_id"] == "R03" for item in result["findings"])
    for item in result["findings"]:
        if item["quote"]:
            assert item["quote"] in full_text
    log = client.get("/api/logs?limit=1").json()["logs"][0]
    assert log["kind"] == "contract_review" and log["input_tokens"] == 300


def test_llm_failure_falls_back_to_rules_only(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key")
    contract_id = upload_contract(client).json()["contract"]["id"]

    def boom(settings, system, user):
        raise RuntimeError("simulated timeout")

    monkeypatch.setattr(contract_service, "call_review_llm", boom)
    result = client.post(f"/api/contracts/{contract_id}/review").json()
    assert result["review"]["mode"] == "rules_only" and result["review"]["status"] == "partial"
    assert "LLM 审查失败" in result["review"]["warning"] and "simulated timeout" in result["review"]["warning"]
    assert {"R06", "R07"} <= {item["rule_id"] for item in result["findings"]}


def test_contract_acl_and_permissions(tmp_path):
    client = make_client(tmp_path, auth_required=True, seed_demo_users=True)
    alice = login(client, "alice", "alice123")
    bob = login(client, "bob", "bob123")
    approver = login(client, "approver", "approver123")
    admin = login(client, "admin", "admin123")

    uploaded = upload_contract(client, headers=alice).json()["contract"]
    contract_id = uploaded["id"]
    assert uploaded["department"] == "engineering" and uploaded["uploaded_by"] == "alice"

    # bob (hr) cannot see or access alice's engineering contract
    assert client.get("/api/contracts", headers=bob).json()["contracts"] == []
    assert client.get(f"/api/contracts/{contract_id}", headers=bob).status_code == 403
    assert client.get(f"/api/contracts/{contract_id}/report", headers=bob).status_code == 403
    assert client.post(f"/api/contracts/{contract_id}/review", headers=bob).status_code == 403
    assert client.delete(f"/api/contracts/{contract_id}", headers=bob).status_code == 403

    # approver in engineering can read/review; member cannot delete someone else's contract
    detail = client.get(f"/api/contracts/{contract_id}", headers=approver)
    assert detail.status_code == 200
    assert client.delete(f"/api/contracts/{contract_id}", headers=approver).status_code == 403
    # alice cannot upload confidential or cross-department contracts
    denied_cls = upload_contract(client, headers=alice, classification="confidential")
    assert denied_cls.status_code == 403 and "密级" in denied_cls.json()["detail"]
    denied_dept = upload_contract(client, headers=alice, department="hr")
    assert denied_dept.status_code == 403 and "本部门" in denied_dept.json()["detail"]
    # admin can delete
    assert client.delete(f"/api/contracts/{contract_id}", headers=admin).status_code == 200
    audit = client.get("/api/audit?limit=50", headers=admin).json()["audit"]
    assert any(a["action"] == "contract_view" and a["outcome"] == "forbidden" for a in audit)
    assert any(a["action"] == "contract_upload" and a["outcome"].startswith("denied:") for a in audit)
