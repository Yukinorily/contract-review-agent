"""Create (or reset) a local account: admin bootstrap without demo users (v1.3 P0-4).

Examples:
    python scripts/create_user.py --username admin --password "Str0ngPass1" --role admin
    python scripts/create_user.py --username alice --password "Alice2027x" --role member \
        --department engineering --clearance internal
    python scripts/create_user.py --username admin --password "NewPass2027" --reset-password
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from app import security, store  # noqa: E402
from app.config import Settings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创建/重置本地账号（不依赖演示账号）")
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--role", default="member", choices=list(security.ROLES))
    parser.add_argument("--department", default="general")
    parser.add_argument("--clearance", default="internal", choices=list(security.CLASSIFICATIONS))
    parser.add_argument("--display-name", default="")
    parser.add_argument("--reset-password", action="store_true", help="账号已存在时重置密码并解锁/恢复启用")
    parser.add_argument("--db", default="", help="SQLite 数据库路径（默认读取 APP_DB_PATH / data/app.db）")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    db_path = Path(args.db) if args.db else settings.db_path
    store.init_db(db_path)
    username = args.username.strip().lower()
    existing = store.get_user(db_path, username)
    if existing:
        if not args.reset_password:
            print(f"账号 {username} 已存在；如需重置密码请加 --reset-password")
            return 1
        problem = security.validate_password(args.password)
        if problem:
            print(f"密码不符合策略：{problem}")
            return 1
        store.update_user_password(db_path, username, security.hash_password(args.password))
        store.set_user_active(db_path, username, True)
        store.delete_user_sessions(db_path, username)
        print(f"已重置 {username} 的密码、解除锁定并吊销其所有会话（角色保持不变：{existing.get('role')}）")
        return 0
    try:
        created = security.create_account(
            db_path,
            username=username,
            password=args.password,
            role=args.role,
            department=args.department,
            clearance=args.clearance,
            display_name=args.display_name or username,
        )
    except ValueError as exc:
        print(f"创建失败：{exc}")
        return 1
    print(
        f"已创建账号 {created['username']}（角色={created['role']} 部门={created['department']} "
        f"密级={created['clearance']}）于 {db_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
