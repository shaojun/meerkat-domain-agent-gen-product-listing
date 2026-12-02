"""Run the server or provision its first administrator."""

import argparse
import getpass
import logging

import uvicorn

from .app import CreateUser, create_app
from .config import Settings
from .storage import Problem, Storage


def main():
    parser = argparse.ArgumentParser(prog="product-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="启动 Web、A2A 和已配置的飞书连接")
    admin = commands.add_parser("create-admin", help="交互创建管理员账号")
    admin.add_argument("username")
    args = parser.parse_args()
    settings = Settings()
    if args.command == "create-admin":
        password = getpass.getpass("管理员密码（至少 12 个字符）：")
        if password != getpass.getpass("确认密码："):
            parser.error("两次密码不一致")
        try:
            account = CreateUser(username=args.username, password=password)
            Storage(settings.data_dir).put_user(account.username, account.password, "admin")
        except (Problem, ValueError):
            parser.error("账号已存在，或用户名与密码格式无效")
        print("管理员账号已创建")
        return
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(settings), host=settings.api_host, port=settings.api_port)


if __name__ == "__main__":
    main()
