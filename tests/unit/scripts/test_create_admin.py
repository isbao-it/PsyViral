"""卡12c本机管理员引导脚本的输入与输出护栏。"""

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from app.adapters.auth import Argon2PasswordHasher
from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import DomainError, Role, UserStatus
from app.repositories.identity import IdentityRepository
from scripts import create_admin


@pytest.mark.parametrize("length", [8, 128])
def test_password_boundaries_are_accepted(length: int) -> None:
    """8与128个Unicode code point是允许边界。"""
    assert create_admin.validate_password("密" * length) == "密" * length


@pytest.mark.parametrize("value", ["", "x" * 7, "x" * 129])
def test_password_outside_boundaries_is_rejected(value: str) -> None:
    """空、7与129字符都由脚本护栏拒绝。"""
    with pytest.raises(ValueError, match="invalid_admin_request"):
        create_admin.validate_password(value)


@pytest.mark.parametrize("password_stdin", [True, False])
@pytest.mark.parametrize("length,expected", [(7, 2), (8, 0), (128, 0), (129, 2)])
def test_main_applies_same_policy_to_stdin_and_getpass(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    password_stdin: bool,
    length: int,
    expected: int,
) -> None:
    """stdin与getpass入口及reset路径共用8至128字符护栏。"""
    password = "密" * length
    if password_stdin:
        monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO(password + "\n"))
    else:
        answers = iter((password, password))
        monkeypatch.setattr(create_admin.getpass, "getpass", lambda prompt: next(answers))
    calls = []
    monkeypatch.setattr(
        create_admin,
        "create_admin",
        lambda **kwargs: calls.append(kwargs)
        or SimpleNamespace(
            created=True,
            role_changed=False,
            status_changed=False,
            password_reset=True,
        ),
    )
    args = ["--email", "admin@example.test", "--reset-password"]
    if password_stdin:
        args.append("--password-stdin")

    assert create_admin.main(args) == expected
    capsys.readouterr()
    assert len(calls) == (1 if expected == 0 else 0)


def test_stdin_only_removes_trailing_crlf(monkeypatch: pytest.MonkeyPatch) -> None:
    """管道模式保留空格，只移除行尾CR/LF。"""
    monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO("  private value  \r\n"))
    assert create_admin.read_password(password_stdin=True) == "  private value  "


def test_getpass_requires_matching_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """交互模式不回显且两次输入必须一致。"""
    answers = iter(("matching-password", "matching-password"))
    monkeypatch.setattr(create_admin.getpass, "getpass", lambda prompt: next(answers))
    assert create_admin.read_password(password_stdin=False) == "matching-password"
    answers = iter(("first-password", "different-password"))
    monkeypatch.setattr(create_admin.getpass, "getpass", lambda prompt: next(answers))
    with pytest.raises(ValueError, match="invalid_admin_request"):
        create_admin.read_password(password_stdin=False)


def test_parser_has_no_plaintext_password_option_or_env_contract() -> None:
    """解析器只允许getpass/stdin，绝不提供明文argv入口。"""
    options = {
        option
        for action in create_admin.build_parser()._actions
        for option in action.option_strings
    }
    assert "--password" not in options
    assert options >= {"--email", "--password-stdin", "--reset-password"}


def test_main_prints_only_fixed_boolean_result(monkeypatch, capsys) -> None:
    """成功输出不含邮箱、密码、哈希、token或traceback。"""
    secret = "private-password"
    email = "admin@example.com"
    monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO(secret + "\n"))
    monkeypatch.setattr(
        create_admin,
        "create_admin",
        lambda **kwargs: SimpleNamespace(
            created=True,
            role_changed=False,
            status_changed=True,
            password_reset=False,
        ),
    )
    assert create_admin.main(["--email", email, "--password-stdin"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "admin_ready created=true role_changed=false "
        "status_changed=true password_reset=false\n"
    )
    combined = captured.out + captured.err
    for forbidden in (secret, email, "hash", "token", "traceback"):
        assert forbidden not in combined.lower()


def test_main_uses_fixed_error_codes_without_traceback(monkeypatch, capsys) -> None:
    """输入、领域和未知失败只返回固定码。"""
    monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO("short\n"))
    assert create_admin.main(["--email", "a@example.com", "--password-stdin"]) == 2
    assert capsys.readouterr().err == "invalid_admin_request\n"

    monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO("long-enough-password\n"))
    monkeypatch.setattr(
        create_admin,
        "create_admin",
        lambda **kwargs: (_ for _ in ()).throw(DomainError("not_found")),
    )
    assert create_admin.main(["--email", "a@example.com", "--password-stdin"]) == 1
    assert capsys.readouterr().err == "admin_setup_failed\n"

    monkeypatch.setattr(create_admin.sys, "stdin", io.StringIO("long-enough-password\n"))
    monkeypatch.setattr(
        create_admin,
        "create_admin",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("private detail")),
    )
    assert create_admin.main(["--email", "a@example.com", "--password-stdin"]) == 1
    captured = capsys.readouterr()
    assert captured.err == "admin_setup_failed\n"
    assert "private detail" not in captured.err


def test_create_admin_uses_migrated_sqlite_repository_and_real_argon2(tmp_path: Path) -> None:
    """持久化入口只走迁移真库、生产仓储、真Argon2id和生产回读。"""
    database_path = tmp_path / "cases.sqlite3"
    engine = create_db_engine(f"sqlite:///{database_path.as_posix()}")
    config = Config("alembic.ini")
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0003_usage_event_idempotency_scope")
            connection.commit()
    finally:
        engine.dispose()

    settings = Settings(
        data_path=str(tmp_path),
        jwt_secret="j" * 32,
        guest_device_hmac_secret="g" * 32,
    )
    password = "real-argon-password"
    result = create_admin.create_admin(
        email="Real.Admin@Example.com",
        password=password,
        settings=settings,
    )
    assert result.created is True
    assert result.user.role is Role.ADMIN
    assert result.user.status is UserStatus.ENABLED

    read_engine = create_db_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        record = IdentityRepository(
            create_session_factory(read_engine)
        ).get_user_by_normalized_email("real.admin@example.com")
        assert record is not None
        assert Argon2PasswordHasher().verify(password, record.password_hash)
        assert record.token_version == 0
    finally:
        read_engine.dispose()
