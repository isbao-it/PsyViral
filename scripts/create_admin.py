"""用本机安全输入在已迁移生产SQLite中幂等创建管理员。"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence
from pathlib import Path

from app.adapters.auth import Argon2PasswordHasher
from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import AdminBootstrapResult, DomainError
from app.repositories.identity import IdentityRepository
from app.services.auth import AdminUserService, validate_new_password


def build_parser() -> argparse.ArgumentParser:
    """构造不接受明文密码argv或环境变量的命令行解析器。"""
    parser = argparse.ArgumentParser(description="创建或修复本机管理员")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password-stdin", action="store_true")
    parser.add_argument("--reset-password", action="store_true")
    return parser


def read_password(*, password_stdin: bool) -> str:
    """从stdin单行或无回显双次交互读取密码。

    Args:
        password_stdin: 为True时读取一行并只移除行尾CR/LF。

    Returns:
        未做空白修剪的明文密码，仅供当前调用栈继续校验和哈希。

    Raises:
        ValueError: 交互输入两次不一致。
    """
    if password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if first != confirmation:
        raise ValueError("invalid_admin_request")
    return first


def validate_password(password: str) -> str:
    """复用卡12e新设密码8至128个Unicode code point护栏。

    Args:
        password: 从getpass或stdin取得、尚未哈希的明文。

    Returns:
        边界合法的原密码。

    Raises:
        ValueError: 字符数不在批准范围内。
    """
    try:
        return validate_new_password(password)
    except DomainError:
        # CLI继续只暴露既有固定输入错误码，不泄露策略或明文。
        raise ValueError("invalid_admin_request") from None


def create_admin(
    *,
    email: str,
    password: str,
    reset_password: bool = False,
    settings: Settings | None = None,
) -> AdminBootstrapResult:
    """沿生产引擎、仓储和Argon2id路径写入已迁移SQLite。

    Args:
        email: 待规范化的管理员邮箱。
        password: 只在本调用栈内交给Argon2id的明文。
        reset_password: 已有账号是否显式替换密码哈希。
        settings: 可选显式配置；命令行默认从生产环境加载。

    Returns:
        脱敏管理员投影与实际变化标志。

    Side Effects:
        写入Settings.data_path/cases.sqlite3；不建表、不执行迁移。
    """
    resolved = settings or Settings()
    database_path = Path(resolved.data_path) / "cases.sqlite3"
    engine = create_db_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        factory = create_session_factory(engine)
        repository = IdentityRepository(factory)
        password_hasher = Argon2PasswordHasher()
        service = AdminUserService(repository, password_hasher, None, resolved)
        return service.bootstrap_admin(
            email,
            password,
            reset_password=reset_password,
        )
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    """解析安全输入并只输出固定布尔结果或固定错误码。

    Args:
        argv: 测试可注入的参数序列；None时读取真实命令行。

    Returns:
        0表示就绪，2表示输入错误，1表示领域或运行失败。
    """
    args = build_parser().parse_args(argv)
    try:
        password = validate_password(read_password(password_stdin=args.password_stdin))
    except (EOFError, ValueError):
        print("invalid_admin_request", file=sys.stderr)
        return 2
    try:
        result = create_admin(
            email=args.email,
            password=password,
            reset_password=args.reset_password,
        )
    except DomainError as error:
        code = "invalid_admin_request" if error.code == "invalid_email" else "admin_setup_failed"
        print(code, file=sys.stderr)
        return 2 if error.code == "invalid_email" else 1
    except Exception:
        # 捕获边界只返回固定码；底层异常文本可能携带SQL、邮箱或哈希。
        print("admin_setup_failed", file=sys.stderr)
        return 1
    print(
        "admin_ready "
        f"created={str(result.created).lower()} "
        f"role_changed={str(result.role_changed).lower()} "
        f"status_changed={str(result.status_changed).lower()} "
        f"password_reset={str(result.password_reset).lower()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
