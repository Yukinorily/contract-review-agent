"""v1.0 contract review tests: executable revisions, validators, PII redaction,
consistency checks, NDA playbook, cache, async jobs, diff, redline DOCX, RBAC/analytics."""
from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app import contracts as contract_service
from app import store
from app.config import Settings
from app.main import create_app
from app.redaction import redact, restore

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


def upload(client, filename="software_procurement_risky.md", *, headers=None, **data):
    content = (SAMPLE_DIR / filename).read_bytes()
    form = {"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"}
    form.update(data)
    return client.post(
        "/api/contracts",
        headers=headers or {},
        files=[("file", (filename, content, "text/markdown"))],
        data=form,
    )


def upload_text(client, text, filename="custom.md", *, headers=None, **data):
    form = {"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"}
    form.update(data)
    return client.post(
        "/api/contracts",
        headers=headers or {},
        files=[("file", (filename, text.encode("utf-8"), "text/markdown"))],
        data=form,
    )


# ------------------------------------------------------------------ unit helpers
def test_redaction_roundtrip_and_patterns():
    text = "联系人手机 13812345678，身份证 110101199003071234，邮箱 a.b@example.com，账号 6222020200112345678。"
    masked, mapping, count = redact(text)
    assert count == 4
    for value in ("13812345678", "110101199003071234", "a.b@example.com", "6222020200112345678"):
        assert value not in masked
    assert restore(masked, mapping) == text
    # unified social credit code is not silently mangled
    credit = "统一社会信用代码：91110000TEST00001X"
    assert redact(credit)[2] == 0
    assert redact("合同总价 500,000.00 元，日期 2027 年 1 月 15 日")[2] == 0


def test_chinese_amount_parser():
    assert contract_service.parse_chinese_amount("伍拾万元整") == 500000
    assert contract_service.parse_chinese_amount("伍拾伍万元整") == 550000
    assert contract_service.parse_chinese_amount("贰拾肆万元整") == 240000
    assert contract_service.parse_chinese_amount("壹佰贰拾叁万肆仟伍佰陆拾柒元") == 1234567
    assert contract_service.parse_chinese_amount("壹拾万元整") == 100000
    assert contract_service.parse_chinese_amount("abc") is None


def test_consistency_checks_detect_conflicts():
    clauses = [
        {"clause_id": "首部", "idx": 0, "heading": "首部", "content": "甲方：星河科技有限公司\n乙方：云杉软件有限公司\n联系人：________"},
        {"clause_id": "第三条", "idx": 1, "heading": "第三条", "content": "3.1 合同总价为人民币 500,000.00 元（大写：伍拾伍万元整）。"},
        {"clause_id": "第九条", "idx": 2, "heading": "第九条",
         "content": "9.1 因本合同争议，提交北京仲裁委员会仲裁。\n9.2 协商不成的，向甲方所在地人民法院提起诉讼。\n9.3 详见附件二。"},
    ]
    playbook = contract_service.load_playbook("purchase_service")
    found = contract_service.consistency_findings(clauses, playbook)
    kinds = {item["meta"]["check_id"] for item in found}
    assert {"C_AMOUNT_CASE", "C_DISPUTE_FORUM", "C_ANNEX_REF", "C_BLANK_FIELD"} <= kinds
    for item in found:
        assert item["source"] == "consistency" and item["category"] == "consistency"
        assert item["rule_id"] in {"R09", "R10"}
        if item["quote"]:
            assert any(item["quote"] in clause["content"] for clause in clauses)
    amount = next(item for item in found if item["meta"]["check_id"] == "C_AMOUNT_CASE")
    assert "550,000.00" in amount["issue"] and "500,000.00" in amount["issue"]


def test_clean_and_existing_samples_have_no_amount_or_dispute_false_positives():
    playbook = contract_service.load_playbook("purchase_service")
    from app.parsers import parse_document

    for name in ("software_procurement_clean.md", "service_contract_missing.md"):
        path = SAMPLE_DIR / name
        _, clauses, _ = contract_service.segment_clauses(parse_document(name, path.read_bytes()))
        found = contract_service.consistency_findings(clauses, playbook)
        kinds = {item["meta"]["check_id"] for item in found}
        assert "C_AMOUNT_CASE" not in kinds
        assert "C_DISPUTE_FORUM" not in kinds
        assert "C_BLANK_FIELD" not in kinds
    # risky references 附件一 but has no attachment heading -> real finding
    path = SAMPLE_DIR / "software_procurement_risky.md"
    _, clauses, _ = contract_service.segment_clauses(parse_document("risky.md", path.read_bytes()))
    risky_kinds = {item["meta"]["check_id"] for item in contract_service.consistency_findings(clauses, playbook)}
    assert "C_ANNEX_REF" in risky_kinds
    # clean includes 附件一 heading -> no annex finding
    path = SAMPLE_DIR / "software_procurement_clean.md"
    _, clauses, _ = contract_service.segment_clauses(parse_document("clean.md", path.read_bytes()))
    kinds = {item["meta"]["check_id"] for item in contract_service.consistency_findings(clauses, playbook)}
    assert "C_ANNEX_REF" not in kinds


def test_entity_extraction():
    from app.parsers import parse_document

    path = SAMPLE_DIR / "software_procurement_risky.md"
    _, clauses, _ = contract_service.segment_clauses(parse_document("risky.md", path.read_bytes()))
    entities = contract_service.extract_entities(clauses)
    assert entities["parties"]["party_a"] == "星河科技有限公司"
    assert entities["parties"]["party_b"] == "云杉软件有限公司"
    assert any(item["value"] == 500000.0 for item in entities["amounts"])
    assert any(item["value"] == 60.0 for item in entities["percentages"])
    assert any("2027" in token for token in entities["dates"])
    assert entities["governing_law"], "should capture governing law phrase"
    assert any("仲裁" in item or "人民法院" in item for item in entities["dispute_forums"])


# ------------------------------------------------------------------ API: playbooks & executable revisions
def test_nda_playbook_and_executable_rules_only_findings(tmp_path):
    client = make_client(tmp_path)
    listing = client.get("/api/contracts").json()
    types = [item["contract_type"] for item in listing["types"]]
    assert types[0] == "purchase_service" and "nda" in types

    nda_text = "保密协议\n甲方：星河科技有限公司\n乙方：云杉软件有限公司\n第一条 保密信息\n接收方应对保密信息严格保密，不得向第三方披露；保密期限为 3 年。"
    uploaded = upload_text(client, nda_text, "nda.md", contract_type="nda")
    assert uploaded.status_code == 200, uploaded.text
    contract_id = uploaded.json()["contract"]["id"]
    reviewed = client.post(f"/api/contracts/{contract_id}/review").json()
    rules = {item["rule_id"] for item in reviewed["findings"]}
    assert {"N05", "N06"} <= rules, f"expected missing return/destroy and liability rules, got {rules}"
    for item in reviewed["findings"]:
        assert item["action"] in contract_service.ACTIONS
        assert item["negotiation_tier"] in contract_service.TIERS
        if item["category"] == "missing":
            assert item["action"] == "insert"
            assert item["replacement_text"], "missing-clause findings should carry insertable model clause"


def test_llm_finding_action_fields_validator_and_redline_docx(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key", contract_verify_llm=True, contract_pii_redaction=True)
    text = (
        "# 服务合同\n甲方：星河科技有限公司（联系人手机：13812345678）\n乙方：云杉软件有限公司\n"
        "第一条 合同价款与付款\n1.1 合同总价为人民币 100,000.00 元（大写：壹拾万元整）。\n"
        "1.2 合同签署后 10 个工作日内，甲方支付预付款，预付款比例为合同总价的 60%。\n"
        "1.3 甲方应在收到发票前先行付款，乙方未开具发票不构成违约。\n"
        "1.4 甲方逾期付款的，每逾期一日按应付未付金额的 1% 向乙方支付违约金。\n"
        "第二条 违约责任\n2.1 甲方违约应赔偿乙方一切损失并承担无限责任。\n"
        "第三条 争议解决\n3.1 双方争议提交甲方所在地有管辖权的人民法院诉讼解决。\n"
        "第四条 其他\n4.1 本合同自双方签字盖章之日起生效。"
    )
    uploaded = upload_text(client, text)
    contract_id = uploaded.json()["contract"]["id"]
    seen_prompts: list[str] = []

    def fake_review(settings, system, user_content):
        seen_prompts.append(user_content)
        assert "13812345678" not in user_content, "PII must be masked before leaving for LLM"
        assert "[PII_" in user_content
        payload = {
            "summary": "预付款比例偏高，甲方违约责任没有上限。联系人手机 13812345678。",
            "findings": [
                {
                    "rule_id": "R03", "clause_id": "第一条",
                    "quote": "甲方应在收到发票前先行付款，乙方未开具发票不构成违约",
                    "severity": "high", "action": "replace",
                    "replacement_text": "乙方应先开具合法有效的增值税专用发票，甲方在收到合规发票后 30 日内付款",
                    "negotiation_tier": "must",
                    "issue": "先付款后开票使甲方失去发票制约", "suggestion": "改为先票后款", "confidence": 0.85,
                },
                {
                    "rule_id": "R05", "clause_id": "第二条",
                    "quote": "甲方违约应赔偿乙方一切损失并承担无限责任",
                    "severity": "medium", "action": "replace",
                    "replacement_text": "甲方违约应赔偿乙方直接损失，累计赔偿责任不超过合同总价的 100%",
                    "negotiation_tier": "tradeable",
                    "issue": "甲方承担无限责任", "suggestion": "增加责任上限", "confidence": 0.7,
                },
                {
                    "rule_id": "R05", "clause_id": "第二条",
                    "quote": "合同中不存在的编造引用", "severity": "high",
                    "issue": "伪造", "suggestion": "忽略", "confidence": 0.9,
                },
            ],
        }
        return json.dumps(payload, ensure_ascii=False), {"input_tokens": 120, "output_tokens": 80}

    validator_prompts: list[str] = []

    def fake_validator(settings, system, user_content):
        validator_prompts.append(user_content)
        assert "13812345678" not in user_content, "validator input should also be masked"
        payload = {
            "verdicts": [
                {"ref": 0, "verdict": "valid", "reason": "确实无限责任"},
                {"ref": 1, "verdict": "invalid", "reason": "规则未要求、且该条款未超上限？"},
            ]
        }
        return json.dumps(payload, ensure_ascii=False), {"input_tokens": 40, "output_tokens": 20}

    monkeypatch.setattr(contract_service, "call_review_llm", fake_review)
    monkeypatch.setattr(contract_service, "call_validator_llm", fake_validator)
    result = client.post(f"/api/contracts/{contract_id}/review?force=true").json()
    review = result["review"]
    assert review["mode"] == "llm_plus_rules" and review["status"] == "completed"
    assert review["pii_redacted"] >= 1
    assert review["validator_applied"] == 1
    assert review["dropped_unverified"] == 1
    assert review["dropped_validator"] == 1
    assert review["input_tokens"] == 160 and review["output_tokens"] == 100
    assert "13812345678" in review["summary"], "PII must be restored in stored summary"
    llm_findings = [item for item in result["findings"] if item["source"] == "llm"]
    assert len(llm_findings) == 1
    kept = llm_findings[0]
    assert kept["rule_id"] == "R03"
    assert kept["action"] == "replace" and kept["negotiation_tier"] == "must"
    assert kept["replacement_text"].startswith("乙方应先开具合法有效的增值税专用发票")
    assert kept["quote"] in next(c["content"] for c in uploaded.json()["clauses"] if c["clause_id"] == "第一条")
    assert kept["meta"]["validator"] == "valid"
    assert any("[PII_" in prompt for prompt in seen_prompts + validator_prompts)

    # redline DOCX contains native tracked changes (w:ins / w:del) and opens with python-docx
    response = client.get(f"/api/contracts/{contract_id}/redline.docx")
    assert response.status_code == 200
    assert "wordprocessingml.document" in response.headers["content-type"]
    assert "redlined.docx" in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        xml = archive.read("word/document.xml").decode("utf-8")
    assert "<w:del" in xml and "<w:ins" in xml
    assert "乙方应先开具合法有效的增值税专用发票" in xml
    from docx import Document

    reopened = Document(io.BytesIO(response.content))
    assert any("合同审查修订稿" in p.text for p in reopened.paragraphs)
    # accepted vs rejected behavior: reject the kept LLM finding -> excluded
    fid = kept["id"]
    client.post(f"/api/contracts/{contract_id}/findings/{fid}/decision", json={"decision": "rejected"})
    response2 = client.get(f"/api/contracts/{contract_id}/redline.docx?only_accepted=true")
    assert response2.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response2.content)) as archive:
        xml2 = archive.read("word/document.xml").decode("utf-8")
    assert "乙方应先开具合法有效的增值税专用发票" not in xml2

    # analytics counts decisions per rule/source
    analytics = client.get("/api/contracts/analytics").json()
    assert analytics["totals"]["total"] >= 1
    assert analytics["totals"]["rejected"] >= 1
    assert any(row["key"] == "R03" for row in analytics["by_rule"])


# ------------------------------------------------------------------ JSON repair / retry / validator errors
def test_parse_json_repair_and_retry(tmp_path, monkeypatch):
    payload = '{"summary": "ok", "findings": [{"rule_id": "R03", "clause_id": "第三条", "quote": "预付款比例为合同总价的 60%", "severity": "high", "issue": "预付款过高", "suggestion": "降低", "confidence": 0.8},],}'
    parsed = contract_service.parse_review_json("```json\n" + payload + "\n```")
    assert parsed["summary"] == "ok" and len(parsed["findings"]) == 1

    client = make_client(tmp_path, llm_api_key="test-key", contract_verify_llm=False, contract_json_retries=1)
    contract_id = upload(client).json()["contract"]["id"]
    calls = {"n": 0}

    def flaky(settings, system, user_content):
        calls["n"] += 1
        if calls["n"] == 1:
            return "这不是 JSON", {"input_tokens": 10, "output_tokens": 5}
        return json.dumps(
            {"summary": "重试成功", "findings": [{
                "rule_id": "R03", "clause_id": "第三条", "quote": "预付款比例为合同总价的 60%",
                "severity": "high", "action": "replace", "replacement_text": "预付款比例调整为 20%",
                "negotiation_tier": "must", "issue": "预付款比例过高", "suggestion": "降低至 20%", "confidence": 0.86,
            }]},
            ensure_ascii=False,
        ), {"input_tokens": 20, "output_tokens": 10}

    monkeypatch.setattr(contract_service, "call_review_llm", flaky)
    result = client.post(f"/api/contracts/{contract_id}/review?force=true").json()
    assert calls["n"] == 2
    assert result["review"]["mode"] == "llm_plus_rules"
    assert result["review"]["input_tokens"] == 30 and result["review"]["output_tokens"] == 15
    assert "自动重试" in (result["review"]["warning"] or "")
    llm_item = next(item for item in result["findings"] if item["source"] == "llm")
    assert llm_item["action"] == "replace" and llm_item["replacement_text"] == "预付款比例调整为 20%"


# ------------------------------------------------------------------ cache / async / diff / tracked changes
def test_cache_reuses_review_and_force_recomputes(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key", contract_verify_llm=False)
    contract_id = upload(client).json()["contract"]["id"]
    calls = {"n": 0}

    def fake(settings, system, user_content):
        calls["n"] += 1
        return json.dumps({"summary": f"第 {calls['n']} 次", "findings": []}), {"input_tokens": 5, "output_tokens": 3}

    monkeypatch.setattr(contract_service, "call_review_llm", fake)
    first = client.post(f"/api/contracts/{contract_id}/review").json()
    assert first["cached"] is False and calls["n"] == 1
    second = client.post(f"/api/contracts/{contract_id}/review").json()
    assert second["cached"] is True and calls["n"] == 1
    assert second["review"]["meta"]["cached"] is True
    assert second["review"]["meta"]["cached_from"] == first["review"]["id"]
    # findings are cloned even though the review id is new
    assert len(second["findings"]) == len(first["findings"])
    third = client.post(f"/api/contracts/{contract_id}/review?force=true").json()
    assert third["cached"] is False and calls["n"] == 2
    # a distinct contract with identical content hits the cache key too
    other_id = upload(client).json()["contract"]["id"]
    fourth = client.post(f"/api/contracts/{other_id}/review").json()
    assert fourth["cached"] is True and calls["n"] == 2


def test_async_review_job_poll_and_sse(tmp_path):
    client = make_client(tmp_path)
    contract_id = upload(client).json()["contract"]["id"]
    started = client.post(f"/api/contracts/{contract_id}/review/async")
    assert started.status_code == 200
    job_id = started.json()["job"]["id"]
    assert job_id.startswith("cjob_")
    job = None
    for _ in range(100):
        job = client.get(f"/api/contracts/review-jobs/{job_id}").json()["job"]
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert job and job["status"] == "completed", job
    assert job["progress"] == 100 and job["review_id"].startswith("crv_")
    detail = client.get(f"/api/contracts/{contract_id}").json()
    assert detail["review"]["id"] == job["review_id"]
    events = client.get(f"/api/contracts/review-jobs/{job_id}/events")
    assert events.status_code == 200
    assert events.headers["content-type"].startswith("text/event-stream")
    assert "event: done" in events.text and job_id in events.text
    assert client.get("/api/contracts/review-jobs/cjob_missing").status_code == 404


def test_contract_diff_and_previous_version(tmp_path):
    client = make_client(tmp_path)
    old = upload(client).json()["contract"]
    # new version: add a clause, modify one, remove one
    new_text = (SAMPLE_DIR / "software_procurement_risky.md").read_text(encoding="utf-8")
    new_text = new_text.replace(
        "3.2 付款安排：合同签署后 10 个工作日内，甲方支付预付款，预付款比例为合同总价的 60%；",
        "3.2 付款安排：合同签署后 10 个工作日内，甲方支付预付款，预付款比例为合同总价的 20%；",
    )
    new_text += "\n第十一条 数据合规补充\n11.1 乙方应遵守《个人信息保护法》并配合甲方审计。\n"
    uploaded = upload_text(client, new_text, "risky-v2.md", previous_contract_id=old["id"])
    assert uploaded.status_code == 200, uploaded.text
    new = uploaded.json()["contract"]
    assert new["previous_contract_id"] == old["id"]
    diff = client.get(f"/api/contracts/{new['id']}/diff").json()
    assert diff["old_contract"]["id"] == old["id"] and diff["new_contract"]["id"] == new["id"]
    assert diff["counts"]["changed"] == 1 and diff["counts"]["added"] == 1
    assert diff["changed"][0]["clause_id"] == "第三条"
    assert "60%" in diff["changed"][0]["old_content"] and "20%" in diff["changed"][0]["new_content"]
    assert diff["added"][0]["clause_id"] == "第十一条"
    assert diff["counts"]["removed"] == 0
    # explicit against works in both directions
    reverse = client.get(f"/api/contracts/{old['id']}/diff?against={new['id']}").json()
    assert reverse["counts"]["removed"] == 1
    # contract without previous version and no against -> 422
    other = upload(client).json()["contract"]
    assert client.get(f"/api/contracts/{other['id']}/diff").status_code == 422


def test_docx_tracked_changes_detection(tmp_path):
    from docx import Document

    document = Document()
    document.add_paragraph("第一条 合同价款")
    document.add_paragraph("1.1 合同总价为人民币 100,000.00 元。")
    buffer = io.BytesIO()
    document.save(buffer)
    raw = buffer.getvalue()
    # inject a tracked insertion marker into word/document.xml
    rebuilt = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "word/document.xml":
                xml = data.decode("utf-8")
                insert = (
                    '<w:p><w:ins w:id="99" w:author="tester" w:date="2026-12-21T00:00:00Z">'
                    "<w:r><w:t>隐藏修订测试</w:t></w:r></w:ins></w:p>"
                )
                xml = xml.replace("</w:body>", insert + "</w:body>")
                data = xml.encode("utf-8")
            target.writestr(item, data)
    docx_bytes = rebuilt.getvalue()
    assert contract_service.detect_tracked_changes(docx_bytes) >= 1
    client = make_client(tmp_path)
    uploaded = client.post(
        "/api/contracts",
        files=[("file", ("tracked.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"))],
        data={"contract_type": "purchase_service", "stance": "party_a", "classification": "internal"},
    )
    assert uploaded.status_code == 200, uploaded.text
    contract = uploaded.json()["contract"]
    assert contract["tracked_changes"] >= 1
    reviewed = client.post(f"/api/contracts/{contract['id']}/review").json()
    assert "Word 修订/批注标记" in (reviewed["review"]["warning"] or "")


# ------------------------------------------------------------------ RBAC / analytics
def test_legal_role_and_decision_permissions(tmp_path):
    client = make_client(tmp_path, auth_required=True, seed_demo_users=True)
    alice = login(client, "alice", "alice123")
    legal = login(client, "legal", "legal123")
    bob = login(client, "bob", "bob123")
    approver = login(client, "approver", "approver123")

    contract_id = upload(client, headers=alice).json()["contract"]["id"]
    reviewed = client.post(f"/api/contracts/{contract_id}/review", headers=alice).json()
    assert len(reviewed["findings"]) >= 2
    finding_id = reviewed["findings"][0]["id"]
    second_finding_id = reviewed["findings"][1]["id"]

    # member cannot decide; forbidden is audited
    denied = client.post(
        f"/api/contracts/{contract_id}/findings/{finding_id}/decision",
        headers=alice, json={"decision": "accepted", "note": "member try"},
    )
    assert denied.status_code == 403 and "法务复核人" in denied.json()["detail"]
    # bob (hr) still cannot even see engineering contract
    assert client.get(f"/api/contracts/{contract_id}", headers=bob).status_code == 403
    # legal reviewer sees all departments/classifications and can decide
    assert len(client.get("/api/contracts", headers=legal).json()["contracts"]) == 1
    allowed = client.post(
        f"/api/contracts/{contract_id}/findings/{finding_id}/decision",
        headers=legal, json={"decision": "accepted", "note": "法务确认"},
    )
    assert allowed.status_code == 200 and allowed.json()["finding"]["decided_by"] == "legal"
    approver_ok = client.post(
        f"/api/contracts/{contract_id}/findings/{second_finding_id}/decision",
        headers=approver, json={"decision": "rejected", "note": "误报驳回"},
    )
    assert approver_ok.status_code == 200 and approver_ok.json()["finding"]["decision"] == "rejected"
    # analytics gated to legal/approver/admin, not member
    assert client.get("/api/contracts/analytics", headers=alice).status_code == 403
    analytics = client.get("/api/contracts/analytics", headers=legal).json()
    assert analytics["totals"]["rejected"] >= 1 and analytics["totals"]["accepted"] >= 1
    assert analytics["by_rule"] and analytics["by_source"]
    audit = client.get("/api/audit?limit=50", headers=approver).json()["audit"]
    assert any(a["action"] == "contract_finding_decision" and a["outcome"] == "forbidden" for a in audit)
    assert "legal" in client.get("/api/health").json()["governance"]["demo_users"]
