"""GWT-05～07：JWT、即时撤销、角色与可信主体。"""

from __future__ import annotations

import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from queue import Empty
from threading import Barrier
from typing import Any

import pytest
from jose import jwt as jose_jwt
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from app.adapters.auth import JoseJwtAdapter
from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import (
    AccessTokenClaims,
    DomainError,
    PrincipalType,
    Role,
    UsagePrincipal,
)
from app.repositories.identity import IdentityRepository
from app.services.auth import AuthService

T0 = datetime(2026, 9, 16, tzinfo=UTC)


def _epoch(value) -> int:  # type: ignore[no-untyped-def]
    """把测试UTC时间转为JWT NumericDate。"""
    return int(value.timestamp())


def _revoke_in_process(database_url: str, user_id: str, barrier, queue) -> None:  # type: ignore[no-untyped-def]
    """在Windows spawn子进程中用独立Engine和SessionFactory执行一次撤销。"""
    engine = create_db_engine(database_url)
    try:
        repository = IdentityRepository(create_session_factory(engine))
        barrier.wait(timeout=30)
        try:
            queue.put(("success", repository.increment_token_version(user_id).token_version))
        except OperationalError:
            queue.put(("operational_error", None))
        except BaseException as error:  # pragma: no cover - 失败信息只供父进程断言
            queue.put((type(error).__name__, None))
    finally:
        engine.dispose()


def _signed_token(settings: Settings, **overrides: object) -> str:
    """用运行时密钥生成可控声明的负向JWT，不把秘密写入源码。"""
    assert settings.jwt_secret is not None
    claims: dict[str, object] = {
        "sub": "user-1",
        "token_version": 0,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": _epoch(T0),
        "exp": _epoch(T0 + timedelta(seconds=60)),
    }
    claims.update(overrides)
    return jose_jwt.encode(
        claims,
        settings.jwt_secret.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )


def test_jwt_claims_signature_and_exact_expiry(
    auth_settings: Settings,
    auth_clock: Any,
) -> None:
    """JWT只含六声明，按显式now实现59秒通过、60秒零宽限拒绝。"""
    adapter = JoseJwtAdapter(auth_settings)
    claims = AccessTokenClaims(
        sub="user-1",
        token_version=0,
        iss=auth_settings.jwt_issuer,
        aud=auth_settings.jwt_audience,
        iat=T0,
        exp=T0 + timedelta(seconds=60),
    )
    token = adapter.encode(claims)
    assert set(jose_jwt.get_unverified_claims(token)) == {
        "sub",
        "token_version",
        "iss",
        "aud",
        "iat",
        "exp",
    }
    assert jose_jwt.get_unverified_header(token)["alg"] == "HS256"
    assert adapter.decode(token, T0 + timedelta(seconds=59)) == claims
    with pytest.raises(DomainError) as exc_info:
        adapter.decode(token, T0 + timedelta(seconds=60))
    assert exc_info.value.code == "invalid_token"

    assert auth_settings.jwt_secret is not None
    wrong_key = auth_settings.jwt_secret.get_secret_value() + "x"
    bad_signature = jose_jwt.encode(
        jose_jwt.get_unverified_claims(token), wrong_key, algorithm="HS256"
    )
    invalid_tokens = [
        bad_signature,
        _signed_token(auth_settings, iss="wrong-issuer"),
        _signed_token(auth_settings, aud="wrong-audience"),
        _signed_token(auth_settings, sub=""),
        jose_jwt.encode(
            jose_jwt.get_unverified_claims(token),
            auth_settings.jwt_secret.get_secret_value(),
            algorithm="HS512",
        ),
    ]
    for required in ("sub", "token_version", "iss", "aud", "iat", "exp"):
        payload = jose_jwt.get_unverified_claims(token)
        del payload[required]
        invalid_tokens.append(
            jose_jwt.encode(
                payload,
                auth_settings.jwt_secret.get_secret_value(),
                algorithm="HS256",
            )
        )
    for invalid in invalid_tokens:
        with pytest.raises(DomainError) as exc_info:
            adapter.decode(invalid, T0 + timedelta(seconds=1))
        assert exc_info.value.code == "invalid_token"
    auth_clock.current = T0 + timedelta(seconds=30)
    assert adapter.decode(token, auth_clock.now()).sub == "user-1"


def test_token_version_revocation_is_immediate_and_atomic(
    auth_db: Engine,
    auth_service: AuthService,
    identity_repository: IdentityRepository,
    password: str,
) -> None:
    """单次、双线程和Windows双进程撤销都应原子递增且提交后立即失效。"""
    user = auth_service.register("revoke@example.com", password)
    _, token_v0 = auth_service.login("revoke@example.com", password)
    assert auth_service.revoke_user_tokens(user.id) == 1
    with pytest.raises(DomainError) as exc_info:
        auth_service.authenticate_user(token_v0)
    assert exc_info.value.code == "invalid_token"

    threaded = auth_service.register("threaded@example.com", password)
    barrier = Barrier(2)

    def revoke_thread() -> int:
        barrier.wait(timeout=30)
        return identity_repository.increment_token_version(threaded.id).token_version

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(revoke_thread) for _ in range(2)]
        thread_versions = {future.result(timeout=30) for future in futures}
    assert thread_versions == {1, 2}
    assert identity_repository.get_user_by_id(threaded.id).token_version == 2  # type: ignore[union-attr]

    process_user = auth_service.register("process@example.com", password)
    context = multiprocessing.get_context("spawn")
    process_barrier = context.Barrier(2)
    queue = context.Queue()
    processes = [
        context.Process(
            target=_revoke_in_process,
            args=(
                auth_db.url.render_as_string(hide_password=False),
                process_user.id,
                process_barrier,
                queue,
            ),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(30)
    assert all(not process.is_alive() for process in processes)
    assert all(process.exitcode == 0 for process in processes)
    process_results = []
    for _ in range(2):
        try:
            process_results.append(queue.get(timeout=5))
        except Empty:
            process_results.append(("missing", None))
    assert [kind for kind, _ in process_results].count("operational_error") == 0
    assert [kind for kind, _ in process_results].count("success") == 2
    assert {version for _, version in process_results} == {1, 2}
    assert identity_repository.get_user_by_id(process_user.id).token_version == 2  # type: ignore[union-attr]

    staged = auth_service.register("staged@example.com", password)
    _, staged_v0 = auth_service.login("staged@example.com", password)
    assert auth_service.revoke_user_tokens(staged.id) == 1
    _, staged_v1 = auth_service.login("staged@example.com", password)
    assert auth_service.revoke_user_tokens(staged.id) == 2
    _, staged_v2 = auth_service.login("staged@example.com", password)
    for stale in (staged_v0, staged_v1):
        with pytest.raises(DomainError) as exc_info:
            auth_service.authenticate_user(stale)
        assert exc_info.value.code == "invalid_token"
    assert auth_service.authenticate_user(staged_v2).id == staged.id
    with auth_db.begin() as connection:
        connection.execute(
            text("UPDATE users SET status='disabled' WHERE id=:user_id"),
            {"user_id": staged.id},
        )
    with pytest.raises(DomainError) as exc_info:
        auth_service.authenticate_user(staged_v2)
    assert exc_info.value.code == "invalid_token"
    with pytest.raises(DomainError) as exc_info:
        identity_repository.increment_token_version("missing-user")
    assert exc_info.value.code == "invalid_token"


def test_roles_and_trusted_principals_cannot_be_forged(
    auth_db: Engine,
    auth_service: AuthService,
    password: str,
) -> None:
    """角色实时读库；仅ADMIN通过，三类主体组合保持精确且伪SYSTEM被拒。"""
    regular = auth_service.register("user@example.com", password)
    admin = auth_service.register("admin@example.com", password)
    with auth_db.begin() as connection:
        connection.execute(
            text("UPDATE users SET role='ADMIN' WHERE id=:user_id"),
            {"user_id": admin.id},
        )
    _, user_token = auth_service.login("user@example.com", password)
    _, admin_token = auth_service.login("admin@example.com", password)
    raw_device_id, guest_token = auth_service.issue_guest_credential()
    user_principal = auth_service.user_principal(user_token)
    admin_principal = auth_service.user_principal(admin_token)
    guest_principal = auth_service.guest_principal(raw_device_id, guest_token)
    system_principal = auth_service.trusted_system_principal()

    auth_service.require_role(admin_principal, Role.ADMIN)
    for denied in (user_principal, guest_principal, system_principal):
        with pytest.raises(DomainError) as exc_info:
            auth_service.require_role(denied, Role.ADMIN)
        assert exc_info.value.code == "permission_denied"
    with pytest.raises(DomainError) as exc_info:
        auth_service.principal_from_untrusted(PrincipalType.SYSTEM)
    assert exc_info.value.code == "permission_denied"

    assert user_principal == UsagePrincipal(principal_type=PrincipalType.USER, user_id=regular.id)
    assert guest_principal.principal_type is PrincipalType.GUEST
    assert system_principal == UsagePrincipal(principal_type=PrincipalType.SYSTEM)
    assert [item.value for item in Role] == ["USER", "ADMIN"]
    for values in (
        {"principal_type": PrincipalType.USER},
        {"principal_type": PrincipalType.GUEST, "user_id": regular.id},
        {"principal_type": PrincipalType.SYSTEM, "guest_device_id": "forged"},
    ):
        with pytest.raises(ValidationError) as validation:
            UsagePrincipal(**values)
        assert validation.value.errors()[0]["ctx"]["error"].code == "principal_mismatch"
