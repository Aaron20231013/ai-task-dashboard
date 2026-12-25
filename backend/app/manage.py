"""
账号管理命令，在服务端（容器内）执行：
  python -m app.manage create-user admin --claim  建账号，并把没有归属的历史数据划给它
  python -m app.manage claim admin                把没有归属的历史数据划给已有账号
  python -m app.manage passwd admin               改密码，同时作废该账号所有登录令牌
密码交互输入；非终端时从标准输入读一行
"""
import argparse
import getpass
import sys

from app.auth import hash_password
from app.database import SessionLocal, init_db
from app.models import AITask, AuthToken, User
from app.schemas import AuthRequest


def read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    pw = getpass.getpass("密码: ")
    if pw != getpass.getpass("再输一次: "):
        sys.exit("两次输入不一致")
    return pw


def validated(username: str, password: str) -> AuthRequest:
    try:
        return AuthRequest(username=username, password=password)
    except ValueError as e:
        sys.exit(f"账号或密码不合规：{e}")


def claim(db, user: User) -> int:
    n = db.query(AITask).filter(AITask.user_id.is_(None)).update({AITask.user_id: user.id})
    db.commit()
    return n


def main():
    parser = argparse.ArgumentParser(description="AI 任务看板账号管理")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create-user", help="新建账号")
    p.add_argument("username")
    p.add_argument("--claim", action="store_true", help="同时把没有归属的历史数据划给该账号")
    sub.add_parser("claim", help="把没有归属的历史数据划给已有账号").add_argument("username")
    sub.add_parser("passwd", help="修改密码").add_argument("username")
    args = parser.parse_args()

    init_db()
    db = SessionLocal()
    try:
        username = args.username.lower()
        user = db.query(User).filter(User.username == username).first()

        if args.cmd == "create-user":
            if user:
                sys.exit(f"账号 {username} 已存在")
            body = validated(username, read_password())
            user = User(username=body.username, password_hash=hash_password(body.password))
            db.add(user)
            db.commit()
            print(f"已创建账号 {user.username}")
            if args.claim:
                print(f"历史数据划入 {user.username}：{claim(db, user)} 条")
            return

        if not user:
            sys.exit(f"账号 {username} 不存在")
        if args.cmd == "claim":
            print(f"历史数据划入 {user.username}：{claim(db, user)} 条")
        elif args.cmd == "passwd":
            user.password_hash = hash_password(validated(username, read_password()).password)
            n = db.query(AuthToken).filter(AuthToken.user_id == user.id).delete()
            db.commit()
            print(f"已修改 {user.username} 的密码，作废登录令牌 {n} 个")
    finally:
        db.close()


if __name__ == "__main__":
    main()
