"""Local authentication, RBAC and document-level ACL helpers (v0.5).

This is a self-contained local identity layer (PBKDF2 password hashes + opaque
session tokens stored hashed in SQLite) for deployments without SSO. It is
NOT an SSO integration; swap it for your IdP / reverse-proxy auth in production.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

from . import store

ROLES = ("member", "legal_reviewer", "approver", "admin")
CLASSIFICATIONS = ("public", "internal", "confidential")
CLASSIFICATION_RANK = {"public": 0, "internal": 1, "confidential": 2}
_DEPARTMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]{1,31}$")
PBKDF2_ITERATIONS = 120_000
PASSWORD_MIN_LENGTH = 8

# Demo accounts seeded on an empty database. Change/remove them for anything real.
DEMO_USERS = [
    {
        "username": "admin",
        "password": "admin123",
        "display_name": "系统管理员",
        "role": "admin",
        "department": "platform",
        "clearance": "confidential",
    },
    {
        "username": "approver",
        "password": "approver123",
        "display_name": "王审批",
        "role": "approver",
        "department": "engineering",
        "clearance": "internal",
    },
    {
        "username": "legal",
        "password": "legal123",
        "display_name": "陈法务",
        "role": "legal_reviewer",
        "department": "legal",
        "clearance": "confidential",
    },
    {
        "username": "alice",
        "password": "alice123",
        "display_name": "张伟",
        "role": "member",
        "department": "engineering",
        "clearance": "internal",
    },
    {
        "username": "bob",
        "password": "bob123",
        "display_name": "李娜",
        "role": "member",
        "department": "hr",
        "clearance": "internal",
    },
    {
        "username": "carol",
        "password": "carol123",
        "display_name": "王强",
        "role": "member",
        "department": "engineering",
        "clearance": "confidential",
    },
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ passwords
def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    if not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations_raw, salt, expected = (stored or "").split("$", 3)
        iterations = int(iterations_raw)
    except (ValueError, AttributeError):
        return False
    if algorithm != "pbkdf2_sha256" or iterations <= 0:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), salt.encode("utf-8"), iterations
    )
    return hmac.compare_digest(digest.hex(), expected)


def validate_password(password: str) -> str | None:
    """Password policy (v1.3 P0-4); returns an error message or None when valid."""
    value = password or ""
    if len(value) < PASSWORD_MIN_LENGTH:
        return f"密码至少需要 {PASSWORD_MIN_LENGTH} 位"
    if len(value) > 128:
        return "密码过长（最多 128 位）"
    if not re.search(r"[A-Za-z]", value) or not re.search(r"\d", value):
        return "密码需要同时包含字母和数字"
    return None


def create_account(
    db_path,
    *,
    username: str,
    password: str,
    role: str = "member",
    department: str = "general",
    clearance: str = "internal",
    display_name: str = "",
) -> dict:
    """Validate and create a local account (raises ValueError on invalid input)."""
    username = str(username or "").strip().lower()
    if not _USERNAME_RE.match(username):
        raise ValueError("用户名只允许小写字母、数字、下划线、点和连字符（2-32 位）")
    if role not in ROLES:
        raise ValueError(f"角色只能是 {' / '.join(ROLES)}")
    if clearance not in CLASSIFICATIONS:
        raise ValueError(f"密级只能是 {' / '.join(CLASSIFICATIONS)}")
    if not _DEPARTMENT_RE.match(str(department or "")):
        raise ValueError("部门标识不合法")
    if store.get_user(db_path, username) is not None:
        raise ValueError("用户名已存在")
    problem = validate_password(password)
    if problem:
        raise ValueError(problem)
    return store.create_user(
        db_path,
        username=username,
        password_hash=hash_password(password),
        display_name=display_name or username,
        role=role,
        department=department,
        clearance=clearance,
    )


def bootstrap_admin(db_path, username: str, password: str) -> dict | None:
    """Create the first admin from env/CLI when the users table is empty."""
    if store.count_users(db_path) > 0:
        return None
    username = str(username or "").strip().lower()
    if not username or not password:
        return None
    problem = validate_password(password)
    if problem:
        raise ValueError(f"APP_ADMIN_PASSWORD 不符合密码策略: {problem}")
    return create_account(
        db_path,
        username=username,
        password=password,
        role="admin",
        department="platform",
        clearance="confidential",
        display_name="系统管理员",
    )


def seed_demo_users(db_path) -> int:
    """Insert demo accounts only when the users table is empty; returns count inserted."""
    if store.count_users(db_path) > 0:
        return 0
    for item in DEMO_USERS:
        store.create_user(
            db_path,
            username=item["username"],
            password_hash=hash_password(item["password"]),
            display_name=item["display_name"],
            role=item["role"],
            department=item["department"],
            clearance=item["clearance"],
        )
    return len(DEMO_USERS)


def is_locked(user: dict | None, now: datetime | None = None) -> bool:
    if not user or not user.get("locked_until"):
        return False
    try:
        return datetime.fromisoformat(str(user["locked_until"])) > (now or _now())
    except ValueError:
        return False


def lock_remaining_seconds(user: dict | None, now: datetime | None = None) -> int:
    if not is_locked(user, now):
        return 0
    try:
        return max(1, int((datetime.fromisoformat(str(user["locked_until"])) - (now or _now())).total_seconds()))
    except ValueError:
        return 0


def authenticate(db_path, username: str, password: str) -> dict | None:
    username = (username or "").strip().lower()
    if not username:
        return None
    user = store.get_user(db_path, username)
    if not user or not user.get("active"):
        return None
    if is_locked(user):
        return None
    if not verify_password(password or "", user.get("password_hash") or ""):
        return None
    return user


def record_login_failure(db_path, username: str, *, max_failures: int, lockout_seconds: int) -> dict:
    return store.record_login_failure(
        db_path, username, max_failures=max_failures, lockout_seconds=lockout_seconds
    )


def change_password(
    db_path, username: str, current_password: str, new_password: str
) -> tuple[bool, str]:
    """Self-service password change; revokes every existing session."""
    username = str(username or "").strip().lower()
    user = store.get_user(db_path, username)
    if not user or not user.get("active"):
        return False, "账号不存在或已禁用"
    if not verify_password(current_password or "", user.get("password_hash") or ""):
        return False, "当前密码不正确"
    if verify_password(new_password or "", user.get("password_hash") or ""):
        return False, "新密码不能与当前密码相同"
    problem = validate_password(new_password)
    if problem:
        return False, problem
    store.update_user_password(db_path, username, hash_password(new_password))
    store.delete_user_sessions(db_path, username)
    return True, ""


def verify_csrf(cookie_token: str | None, header_token: str | None) -> bool:
    """Double-submit CSRF check for cookie-authenticated state-changing calls."""
    if not cookie_token or not header_token:
        return False
    return hmac.compare_digest(str(cookie_token), str(header_token))


# -------------------------------------------------------------------- sessions
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(db_path, username: str, ttl_seconds: int = 28800) -> dict:
    token = secrets.token_urlsafe(32)
    expires_at = _now() + timedelta(seconds=max(60, int(ttl_seconds)))
    store.insert_session(db_path, _token_hash(token), username, expires_at.isoformat(timespec="seconds"))
    return {"token": token, "expires_at": expires_at.isoformat(timespec="seconds")}


def resolve_session(db_path, token: str) -> dict | None:
    token = (token or "").strip()
    if not token:
        return None
    token_hash = _token_hash(token)
    session = store.get_session(db_path, token_hash)
    if not session:
        return None
    try:
        expired = _now() > datetime.fromisoformat(session["expires_at"])
    except (ValueError, KeyError):
        expired = True
    if expired:
        store.delete_session(db_path, token_hash)
        return None
    user = store.get_user(db_path, session["username"])
    if not user or not user.get("active") or is_locked(user):
        return None
    return user


def revoke_session(db_path, token: str) -> None:
    if token:
        store.delete_session(db_path, _token_hash(token))


def public_user(user: dict | None) -> dict | None:
    if not user:
        return None
    return {
        "username": user.get("username"),
        "display_name": user.get("display_name") or user.get("username"),
        "role": user.get("role"),
        "department": user.get("department"),
        "clearance": user.get("clearance"),
        "active": bool(user.get("active", True)),
        "locked": is_locked(user),
        "password_changed_at": user.get("password_changed_at"),
    }


# ------------------------------------------------------------------------- ACL
def is_anonymous(user: dict | None) -> bool:
    return not user or bool(user.get("anonymous"))


def user_acl(user: dict | None) -> dict:
    """Return the retrieval filter for a user.

    ``departments=None`` means all departments; ``classifications`` is always an
    explicit allow-list so filters can be applied in both Qdrant and BM25.
    """
    if is_anonymous(user):
        return {
            "is_admin": True,
            "departments": None,
            "classifications": list(CLASSIFICATIONS),
        }
    clearance = user.get("clearance") if user.get("clearance") in CLASSIFICATION_RANK else "internal"
    max_rank = CLASSIFICATION_RANK[clearance]
    allowed_classifications = [c for c in CLASSIFICATIONS if CLASSIFICATION_RANK[c] <= max_rank]
    if user.get("role") in {"admin", "legal_reviewer"}:
        departments = None
    else:
        department = str(user.get("department") or "general")
        departments = ["general"] if department == "general" else ["general", department]
    return {
        "is_admin": user.get("role") == "admin",
        "departments": departments,
        "classifications": allowed_classifications,
    }


def can_upload(user: dict | None, department: str, classification: str) -> tuple[bool, str]:
    department = (department or "").strip().lower()
    classification = (classification or "").strip().lower()
    if not _DEPARTMENT_RE.match(department):
        return False, "部门标识不合法（只允许小写字母、数字、下划线和连字符，最长 32 位）"
    if classification not in CLASSIFICATION_RANK:
        return False, f"密级只能是 {' / '.join(CLASSIFICATIONS)}"
    if is_anonymous(user):
        return True, ""
    if user.get("role") == "admin":
        return True, ""
    if department != user.get("department"):
        return False, f"普通成员只能向本部门（{user.get('department')}）上传文档"
    if CLASSIFICATION_RANK[classification] > CLASSIFICATION_RANK.get(user.get("clearance") or "internal", 1):
        return False, "文档密级不能高于你的访问密级"
    return True, ""


def can_view_document(user: dict | None, document: dict) -> bool:
    acl = user_acl(user)
    if acl["departments"] is not None and document.get("department") not in acl["departments"]:
        return False
    return document.get("classification") in acl["classifications"]


def can_delete_document(user: dict | None, document: dict) -> bool:
    if is_anonymous(user) or user.get("role") == "admin":
        return True
    return document.get("uploaded_by") == user.get("username")


def can_view_ticket(user: dict | None, ticket: dict) -> bool:
    if is_anonymous(user) or user.get("role") in {"admin", "approver"}:
        return True
    return ticket.get("department") == user.get("department")


def can_confirm(user: dict | None) -> bool:
    if is_anonymous(user):
        return True
    return user.get("role") in {"approver", "admin"}


def can_view_ops(user: dict | None) -> bool:
    if is_anonymous(user):
        return True
    return user.get("role") in {"approver", "admin"}


def can_review_contract(user: dict | None) -> bool:
    """Only legal reviewers, approvers and admins may decide contract findings."""
    if is_anonymous(user):
        return True
    return user.get("role") in {"legal_reviewer", "approver", "admin"}


def can_view_contract_analytics(user: dict | None) -> bool:
    if is_anonymous(user):
        return True
    return user.get("role") in {"legal_reviewer", "approver", "admin"}
