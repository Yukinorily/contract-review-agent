"""v1.3 P0-4: account & secret baseline -- demo users off by default, bootstrap
admin, HttpOnly cookie session + CSRF double submit, login lockout, password
change with policy + session revocation, admin disable/enable, log redaction
and retention pruning."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import observability, store
from app.config import Settings
from app.main import create_app

BOOT_USER = "root"
BOOT_PASS = "RootPass2027"


def make_settings(tmp_path, name="test.db", **overrides):
    values = {
        "db_path": tmp_path / name,
        "qdrant_path": tmp_path / f"qdrant_{name}",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "chunk_size": 300,
        "chunk_overlap": 40,
        "auth_required": True,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "admin_bootstrap_username": BOOT_USER,
        "admin_bootstrap_password": BOOT_PASS,
    }
    values.update(overrides)
    return Settings(**values)


def csrf_headers(client) -> dict:
    return {"X-CSRF-Token": client.cookies.get("app_csrf") or ""}


def cookie_login(client, username: str, password: str):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def test_defaults_disable_demo_users_and_bootstrap_admin(tmp_path):
    # Dataclass default itself is now secure-by-default.
    defaults = Settings(db_path=tmp_path / "defaults.db")
    assert defaults.seed_demo_users is False
    assert defaults.audit_retention_days >= 180
    assert defaults.login_max_failures >= 3

    # No demo users and no bootstrap credentials -> no account exists, login fails.
    settings = make_settings(tmp_path, name="empty.db", admin_bootstrap_username="", admin_bootstrap_password="")
    app = create_app(settings)
    client = TestClient(app)
    assert store.count_users(settings.db_path) == 0
    failed = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert failed.status_code == 401
    health = client.get("/api/health").json()
    assert health["version"] == "1.3.0"
    assert health["governance"]["demo_users"] == []
    assert health["governance"]["seed_demo_users"] is False
    assert "contract.review" in health["jobs"]["kinds"] and "workflow.execute" in health["jobs"]["kinds"]
    assert health["checkpointing"]["enabled"] is True
    assert "node_timeout" in health["workflow_automation"]["features"]
    assert "gate_ttl_expiry" in health["workflow_automation"]["features"]

    # With bootstrap credentials the first admin is created automatically.
    settings2 = make_settings(tmp_path, name="boot.db")
    client2 = TestClient(create_app(settings2))
    users = store.list_users(settings2.db_path)
    assert [user["username"] for user in users] == [BOOT_USER]
    assert users[0]["role"] == "admin"
    response = cookie_login(client2, BOOT_USER, BOOT_PASS)
    assert response.status_code == 200, response.text
    assert response.json()["user"]["role"] == "admin"
    set_cookies = response.headers.get_list("set-cookie")
    session_cookie = next(item for item in set_cookies if item.startswith("app_session="))
    csrf_cookie = next(item for item in set_cookies if item.startswith("app_csrf="))
    assert "httponly" in session_cookie.lower() and "samesite=lax" in session_cookie.lower()
    assert "httponly" not in csrf_cookie.lower()


def test_cookie_auth_csrf_double_submit_and_logout(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    client = TestClient(app)
    assert cookie_login(client, BOOT_USER, BOOT_PASS).status_code == 200

    # Cookie alone authenticates reads.
    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["user"]["username"] == BOOT_USER

    # Cookie-authenticated writes without / with wrong CSRF header are rejected.
    payload = {"username": "dave", "password": "DavePass2027", "role": "member", "department": "engineering"}
    no_csrf = client.post("/api/admin/users", json=payload)
    assert no_csrf.status_code == 403 and "CSRF" in no_csrf.json()["detail"]
    bad_csrf = client.post("/api/admin/users", json=payload, headers={"X-CSRF-Token": "wrong-token"})
    assert bad_csrf.status_code == 403
    ok = client.post("/api/admin/users", json=payload, headers=csrf_headers(client))
    assert ok.status_code == 200, ok.text

    # Bearer-token API clients are exempt from CSRF and still work.
    api_client = TestClient(app)
    api_login = api_client.post("/api/auth/login", json={"username": BOOT_USER, "password": BOOT_PASS})
    api_client.cookies.clear()
    bearer = {"Authorization": f"Bearer {api_login.json()['token']}"}
    created = api_client.post(
        "/api/admin/users", headers=bearer,
        json={"username": "erin", "password": "ErinPass2027", "role": "member"},
    )
    assert created.status_code == 200, created.text

    # Cookie logout requires CSRF and clears both cookies + revokes the session.
    no_csrf_logout = client.post("/api/auth/logout")
    assert no_csrf_logout.status_code == 403
    logged_out = client.post("/api/auth/logout", headers=csrf_headers(client))
    assert logged_out.status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_login_failures_lock_account_and_admin_can_unlock(tmp_path):
    settings = make_settings(tmp_path, login_max_failures=3, login_lockout_seconds=60)
    app = create_app(settings)
    admin = TestClient(app)
    assert cookie_login(admin, BOOT_USER, BOOT_PASS).status_code == 200
    created = admin.post(
        "/api/admin/users", headers=csrf_headers(admin),
        json={"username": "alice", "password": "AlicePass1", "role": "member", "department": "engineering"},
    )
    assert created.status_code == 200, created.text

    attacker = TestClient(app)
    assert cookie_login(attacker, "alice", "wrong-pass1").status_code == 401
    assert cookie_login(attacker, "alice", "wrong-pass2").status_code == 401
    locked = cookie_login(attacker, "alice", "wrong-pass3")
    assert locked.status_code == 429 and locked.headers.get("retry-after")
    # Even the correct password is refused while locked.
    assert cookie_login(attacker, "alice", "AlicePass1").status_code == 429
    audits = store.list_audit(settings.db_path, 100)
    assert any(item["action"] == "auth_login" and item["outcome"] == "locked" for item in audits)

    unlock = admin.post("/api/admin/users/alice/unlock", headers=csrf_headers(admin))
    assert unlock.status_code == 200, unlock.text
    assert unlock.json()["user"]["locked"] is False and unlock.json()["user"]["failed_attempts"] == 0
    assert cookie_login(attacker, "alice", "AlicePass1").status_code == 200


def test_change_password_policy_and_revokes_other_sessions(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    admin = TestClient(app)
    assert cookie_login(admin, BOOT_USER, BOOT_PASS).status_code == 200
    admin.post(
        "/api/admin/users", headers=csrf_headers(admin),
        json={"username": "alice", "password": "AlicePass1", "role": "member", "department": "engineering"},
    )

    client_a = TestClient(app)
    client_b = TestClient(app)
    assert cookie_login(client_a, "alice", "AlicePass1").status_code == 200
    token_b = cookie_login(client_b, "alice", "AlicePass1").json()["token"]

    wrong_current = client_a.post(
        "/api/auth/change-password", headers=csrf_headers(client_a),
        json={"current_password": "nope", "new_password": "AlicePass2"},
    )
    assert wrong_current.status_code == 400
    weak = client_a.post(
        "/api/auth/change-password", headers=csrf_headers(client_a),
        json={"current_password": "AlicePass1", "new_password": "abcdefgh"},
    )
    assert weak.status_code == 400 and "字母和数字" in weak.json()["detail"]
    same = client_a.post(
        "/api/auth/change-password", headers=csrf_headers(client_a),
        json={"current_password": "AlicePass1", "new_password": "AlicePass1"},
    )
    assert same.status_code == 400
    changed = client_a.post(
        "/api/auth/change-password", headers=csrf_headers(client_a),
        json={"current_password": "AlicePass1", "new_password": "AlicePass2"},
    )
    assert changed.status_code == 200, changed.text

    # Other session is revoked; the calling client keeps a freshly issued session.
    assert client_b.get("/api/auth/me", headers={"Authorization": f"Bearer {token_b}"}).status_code == 401
    assert client_b.get("/api/auth/me").status_code == 401
    assert client_a.get("/api/auth/me").status_code == 200

    fresh = TestClient(app)
    assert cookie_login(fresh, "alice", "AlicePass1").status_code == 401
    assert cookie_login(fresh, "alice", "AlicePass2").status_code == 200


def test_admin_disable_enable_and_role_checks(tmp_path):
    settings = make_settings(tmp_path)
    app = create_app(settings)
    admin = TestClient(app)
    assert cookie_login(admin, BOOT_USER, BOOT_PASS).status_code == 200
    admin.post(
        "/api/admin/users", headers=csrf_headers(admin),
        json={"username": "bob", "password": "BobPass2027", "role": "member", "department": "hr"},
    )
    bob = TestClient(app)
    assert cookie_login(bob, "bob", "BobPass2027").status_code == 200

    # Non-admins cannot list or create accounts.
    assert bob.get("/api/admin/users").status_code == 403
    assert bob.post(
        "/api/admin/users", headers=csrf_headers(bob),
        json={"username": "mallory", "password": "MalloryPass1"},
    ).status_code == 403

    disabled = admin.post("/api/admin/users/bob/disable", headers=csrf_headers(admin))
    assert disabled.status_code == 200 and disabled.json()["user"]["active"] is False
    assert disabled.json()["revoked_sessions"] >= 1
    assert bob.get("/api/auth/me").status_code == 401
    assert cookie_login(bob, "bob", "BobPass2027").status_code == 401

    enabled = admin.post("/api/admin/users/bob/enable", headers=csrf_headers(admin))
    assert enabled.status_code == 200 and enabled.json()["user"]["active"] is True
    assert cookie_login(bob, "bob", "BobPass2027").status_code == 200

    # Admin cannot lock themselves out via disable.
    self_disable = admin.post(f"/api/admin/users/{BOOT_USER}/disable", headers=csrf_headers(admin))
    assert self_disable.status_code == 400


def test_log_redaction_and_retention_pruning(tmp_path):
    settings = make_settings(tmp_path, name="logs.db", auth_required=False)
    store.init_db(settings.db_path)

    store.audit(
        settings.db_path, "alice", "demo_action",
        {
            "api_key": "sk-abcdef123456",
            "note": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "nested": {"password": "hunter2pass", "token": "ghp_abcdefghijklmnop"},
        },
        "ok",
    )
    audit_payload = json.dumps(store.list_audit(settings.db_path, 5)[0]["payload"], ensure_ascii=False)
    assert "sk-abcdef123456" not in audit_payload
    assert "abcdefghijklmnopqrstuvwxyz" not in audit_payload
    assert "hunter2pass" not in audit_payload
    assert "ghp_" not in audit_payload
    assert "***REDACTED***" in audit_payload

    observability.record_query(
        settings, kind="rag", actor="alice",
        question="我的 key 是 sk-zzzzzzzzzz12 请帮我记住", mode="stub", status="ok",
        warning="password=supersecret123",
    )
    log = store.list_query_logs(settings.db_path, 5)[0]
    assert "sk-zzzzzzzzzz" not in log["question"] and "***REDACTED***" in log["question"]
    assert "supersecret123" not in (log.get("warning") or "")

    now = datetime.now(timezone.utc)
    old_audit = (now - timedelta(days=250)).isoformat(timespec="seconds")
    old_log = (now - timedelta(days=120)).isoformat(timespec="seconds")
    with sqlite3.connect(settings.db_path) as connection:
        connection.execute(
            "INSERT INTO audit_log (ts, actor, action, payload_json, outcome) VALUES (?, 'old', 'legacy', '{}', 'ok')",
            (old_audit,),
        )
        connection.execute(
            "INSERT INTO query_logs (id, ts, kind, actor, question) VALUES ('q_old', ?, 'rag', 'old', 'old q')",
            (old_log,),
        )
        connection.execute(
            "INSERT INTO sessions (token_hash, username, created_at, expires_at) VALUES ('h_old', 'x', ?, ?)",
            (old_audit, old_audit),
        )
    result = store.prune_old_records(
        settings.db_path, audit_retention_days=180, query_log_retention_days=90, now=now
    )
    assert result["audit_deleted"] == 1
    assert result["query_logs_deleted"] == 1
    assert result["sessions_deleted"] >= 1
    # Recent rows survive.
    assert any(item["action"] == "demo_action" for item in store.list_audit(settings.db_path, 20))
    assert all(row["id"] != "q_old" for row in store.list_query_logs(settings.db_path, 20))
