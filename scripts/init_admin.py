"""初始化首个超级管理员并认领存量个人数据。

用法：
    python -m scripts.init_admin --username admin [--display-name 管理员]

无任何用户时创建超管；已有用户则拒绝（用用户管理页面新增即可）。
密码通过终端输入，不出现在命令行历史里。
"""

from __future__ import annotations

import argparse
import getpass
import sys

from quant.api.auth import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    USERNAME_RE,
    PgAuthStore,
    hash_password,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创建 quant-ant 初始超级管理员")
    parser.add_argument("--username", required=True, help="登录名（3~32 位字母/数字/下划线）")
    parser.add_argument("--display-name", default="", help="显示名，默认同用户名")
    args = parser.parse_args(argv)

    username = args.username.strip()
    if not USERNAME_RE.match(username):
        print("用户名需为 3~32 位字母/数字/下划线", file=sys.stderr)
        return 2
    store = PgAuthStore()
    if store.list_users():
        print("系统已有用户，拒绝重复初始化；请在第用户管理页面新增。", file=sys.stderr)
        return 1
    role = store.role_by_code("super_admin")
    if role is None:
        print(
            "app_role 缺少 super_admin，请先执行 scripts/migrate_user_auth_20261129.sql",
            file=sys.stderr,
        )
        return 1

    password = getpass.getpass("设置初始密码：")
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        print(f"密码长度需在 {MIN_PASSWORD_LENGTH}~{MAX_PASSWORD_LENGTH} 位之间", file=sys.stderr)
        return 2
    if getpass.getpass("再次输入确认：") != password:
        print("两次输入不一致", file=sys.stderr)
        return 2

    user = store.create_user(
        username,
        args.display_name.strip() or username,
        hash_password(password),
        int(role["role_id"]),
    )
    claimed = store.claim_legacy_data(int(user["user_id"]))
    store.audit(int(user["user_id"]), "auth.bootstrap", username, {"claimed": claimed, "cli": True})
    print(f"已创建超管 {username}（user_id={user['user_id']}）")
    print(f"存量数据认领：{claimed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
