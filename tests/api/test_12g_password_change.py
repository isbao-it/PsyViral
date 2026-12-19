"""卡12g自助改密：真实Cookie/CSRF、真SQLite与真Argon2id的HTTP行为。"""

from __future__ import annotations

import ast
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.adapters.auth import Argon2PasswordHasher, JoseJwtAdapter
from app.application.api import ApiRuntime
from app.domain.entities import DomainError, PrincipalType, UsagePrincipal
from app.main import create_app
from app.services.auth import AuthRateLimiter
from tests.api._support import ApiHarness, make_harness
from tests.api.test_12_02_auth_cookie_csrf import _assert_error, _runtime

ROOT = Path(__file__).parents[2]
PASSWORD = "r06-password"
NEW_PASSWORD = "replacement-secret"


class MonotonicClock:
    """提供可注入限速器的确定性单调时钟。"""

    def __init__(self) -> None:
        """从零秒开始。"""
        self.current = 0.0

    def __call__(self) -> float:
        """返回当前测试秒数。"""
        return self.current


class CountingHasher:
    """在真实Argon2id外统计调用次数，方便证明零开销分支。"""

    def __init__(self) -> None:
        """保存真实哈希器与调用计数。"""
        self._real = Argon2PasswordHasher()
        self.hash_calls = 0
        self.verify_calls = 0

    def hash(self, password: str) -> str:
        """统计后委托真实Argon2id生成哈希。"""
        self.hash_calls += 1
        return self._real.hash(password)

    def verify(self, password: str, password_hash: str) -> bool:
        """统计后委托真实Argon2id验证。"""
        self.verify_calls += 1
        return self._real.verify(password, password_hash)


class PasswordSpyFacade:
    """只认证依赖可见，记录改密用例是否被错误调用。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.change_calls = 0
        self.authenticate_calls = 0

    def authenticate(self, *args: Any, **kwargs: Any) -> Any:
        """被调用即说明CSRF未先拦截。"""
        del args, kwargs
        self.authenticate_calls += 1
        raise AssertionError("authenticate must not run before CSRF origin check")

    def change_password(self, *args: Any, **kwargs: Any) -> Any:
        """被调用即说明错误请求进入了改密用例。"""
        del args, kwargs
        self.change_calls += 1
        raise AssertionError("change_password must not be called")


def _runtime_with_limiter(
    migrated_db: Engine, key_secret: bytes
) -> tuple[ApiRuntime, AuthRateLimiter]:
    """构造显式注入单调时钟限速器的运行时。"""
    limiter = AuthRateLimiter(clock=MonotonicClock(), key_secret=key_secret)
    return replace(_runtime(migrated_db), auth_rate_limiter=limiter), limiter


def _client(runtime: ApiRuntime) -> TestClient:
    """返回同一运行时上的真HTTP客户端。"""
    return TestClient(
        create_app(runtime), base_url="https://testserver", raise_server_exceptions=False
    )


def _register(
    client: TestClient, email: str = "owner@example.test", password: str = PASSWORD
) -> str:
    """经生产注册路径建用户并返回ID。"""
    response = client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    return response.json()["user"]["id"]


def _headers(client: TestClient) -> dict[str, str]:
    """从当前真实Cookie产生合法写请求头。"""
    return {"Origin": "https://testserver", "X-CSRF-Token": client.cookies["csrf_token"]}


def _password_state(engine: Engine, user_id: str) -> tuple[str, int]:
    """独立连接回读生产路径写入的哈希与撤销版本。"""
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT password_hash, token_version FROM users WHERE id=:uid"),
            {"uid": user_id},
        ).one()
    return row[0], row[1]


def _imports(tree: ast.AST) -> set[str]:
    """收集模块的全部导入根名。"""
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    return imports


@pytest.mark.parametrize("sample", ["8-codepoints", "128-codepoints", "unicode-spaces"])
def test_password_change_success_uses_real_argon2_and_production_readback(
    migrated_db: Engine, sample: str
) -> None:
    """8/128与Unicode新密成功204无body，真Argon2id回读且新旧登录结果互换。"""
    # 测试密码运行时按标签构造，标签与断言消息都不携带任何密码字符。
    new_password = {
        "8-codepoints": "密" * 8,
        "128-codepoints": "a" * 128,
        "unicode-spaces": " 空格 pässwörd 🔐 ",
    }[sample]
    runtime, _ = _runtime_with_limiter(migrated_db, b"g" * 32)
    hasher = Argon2PasswordHasher()
    with _client(runtime) as client:
        user_id = _register(client)
        before = _password_state(migrated_db, user_id)
        before_csrf = client.cookies["csrf_token"]
        response = client.post(
            "/api/v1/auth/password",
            json={"current_password": PASSWORD, "new_password": new_password},
            headers=_headers(client),
        )
        assert response.status_code == 204, response.text
        assert response.content == b""
        assert set(response.cookies) >= {"access_token", "csrf_token"}
        assert client.cookies["csrf_token"] != before_csrf
        assert client.get("/api/v1/auth/me").status_code == 200

        after = _password_state(migrated_db, user_id)
        assert after[1] == before[1] + 1
        assert after[0] != new_password
        assert after[0].startswith("$argon2id$")
        assert hasher.verify(new_password, after[0])
        assert not hasher.verify(PASSWORD, after[0])

        client.cookies.clear()
        old_login = client.post(
            "/api/v1/auth/login", json={"email": "owner@example.test", "password": PASSWORD}
        )
        assert old_login.status_code == 401
        new_login = client.post(
            "/api/v1/auth/login", json={"email": "owner@example.test", "password": new_password}
        )
        assert new_login.status_code == 200, new_login.text


def test_wrong_current_password_is_401_zero_write_and_counted(migrated_db: Engine) -> None:
    """旧密错401且hash/版本/Cookie零变化；超128旧密422不计数，第5次错误转429。"""
    runtime, _ = _runtime_with_limiter(migrated_db, b"h" * 32)
    with _client(runtime) as client:
        user_id = _register(client)
        before = _password_state(migrated_db, user_id)

        first = client.post(
            "/api/v1/auth/password",
            json={"current_password": "wrong-credential", "new_password": NEW_PASSWORD},
            headers=_headers(client),
        )
        _assert_error(first, 401, "invalid_credentials", "邮箱或密码错误")
        assert not ({"access_token", "csrf_token"} & set(first.cookies))

        oversize = client.post(
            "/api/v1/auth/password",
            json={"current_password": "x" * 129, "new_password": NEW_PASSWORD},
            headers=_headers(client),
        )
        assert oversize.status_code == 422
        assert oversize.json()["error"]["code"] == "invalid_auth_request"

        # 首次错误已计1；超限422不计数，故后3次仍为401。
        statuses = [
            client.post(
                "/api/v1/auth/password",
                json={"current_password": "wrong-credential", "new_password": NEW_PASSWORD},
                headers=_headers(client),
            ).status_code
            for _ in range(3)
        ]
        assert statuses == [401, 401, 401]
        limited = client.post(
            "/api/v1/auth/password",
            json={"current_password": "wrong-credential", "new_password": NEW_PASSWORD},
            headers=_headers(client),
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "too_many_requests"
        assert limited.headers["Retry-After"] == "900"
        assert _password_state(migrated_db, user_id) == before


def test_new_password_policy_and_same_password_are_422_zero_write(migrated_db: Engine) -> None:
    """7/129及与当前逐码点相同均422，零Argon2、零写、零版本、零计数。"""
    runtime, _ = _runtime_with_limiter(migrated_db, b"i" * 32)
    hasher = CountingHasher()
    runtime.facade._auth._password_hasher = hasher
    with _client(runtime) as client:
        user_id = _register(client)
        hasher.hash_calls = 0
        hasher.verify_calls = 0
        before = _password_state(migrated_db, user_id)

        for invalid in ("密" * 7, "x" * 129):
            response = client.post(
                "/api/v1/auth/password",
                json={"current_password": PASSWORD, "new_password": invalid},
                headers=_headers(client),
            )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "invalid_auth_request"
        assert hasher.verify_calls == 0
        assert hasher.hash_calls == 0

        same = client.post(
            "/api/v1/auth/password",
            json={"current_password": PASSWORD, "new_password": PASSWORD},
            headers=_headers(client),
        )
        assert same.status_code == 422
        assert same.json()["error"]["code"] == "invalid_auth_request"
        assert hasher.verify_calls == 1
        assert hasher.hash_calls == 0
        assert _password_state(migrated_db, user_id) == before

        # 三次422均未占用共享账户桶：四次旧密错仍401，第5次才429。
        statuses = [
            client.post(
                "/api/v1/auth/password",
                json={"current_password": "wrong-credential", "new_password": NEW_PASSWORD},
                headers=_headers(client),
            ).status_code
            for _ in range(4)
        ]
        assert statuses == [401, 401, 401, 401]
        limited = client.post(
            "/api/v1/auth/password",
            json={"current_password": "wrong-credential", "new_password": NEW_PASSWORD},
            headers=_headers(client),
        )
        assert limited.status_code == 429
        assert hasher.hash_calls == 0
        assert _password_state(migrated_db, user_id) == before


def test_noncurrent_historical_password_is_allowed(migrated_db: Engine) -> None:
    """不保存历史密码：A→B→A两次改密都可成功并用A重新登录。"""
    runtime, _ = _runtime_with_limiter(migrated_db, b"j" * 32)
    hasher = Argon2PasswordHasher()
    with _client(runtime) as client:
        user_id = _register(client, "cycle@example.test", "first-secret")
        first = client.post(
            "/api/v1/auth/password",
            json={"current_password": "first-secret", "new_password": "second-secret"},
            headers=_headers(client),
        )
        assert first.status_code == 204, first.text
        back = client.post(
            "/api/v1/auth/password",
            json={"current_password": "second-secret", "new_password": "first-secret"},
            headers=_headers(client),
        )
        assert back.status_code == 204, back.text

        state = _password_state(migrated_db, user_id)
        assert state[1] == 2
        assert hasher.verify("first-secret", state[0])
        assert not hasher.verify("second-secret", state[0])
        client.cookies.clear()
        login = client.post(
            "/api/v1/auth/login", json={"email": "cycle@example.test", "password": "first-secret"}
        )
        assert login.status_code == 200


def test_password_change_revokes_old_sessions_and_reissues_current_cookie(
    migrated_db: Engine,
) -> None:
    """同版本双客户端：改密客户端续用新Cookie，另一客户端与保存的旧token均401。"""
    runtime, _ = _runtime_with_limiter(migrated_db, b"k" * 32)
    with _client(runtime) as first, _client(runtime) as second:
        user_id = _register(first, "two-clients@example.test")
        logged_in = second.post(
            "/api/v1/auth/login",
            json={"email": "two-clients@example.test", "password": PASSWORD},
        )
        assert logged_in.status_code == 200
        old_first_access = first.cookies["access_token"]
        old_second_access = second.cookies["access_token"]
        before_version = _password_state(migrated_db, user_id)[1]

        changed = first.post(
            "/api/v1/auth/password",
            json={"current_password": PASSWORD, "new_password": "next-secret"},
            headers=_headers(first),
        )
        assert changed.status_code == 204, changed.text
        new_access = first.cookies["access_token"]
        assert new_access != old_first_access
        assert first.get("/api/v1/auth/me").status_code == 200

        second.cookies.set("access_token", old_second_access)
        assert second.get("/api/v1/auth/me").status_code == 401
        first.cookies.set("access_token", old_first_access)
        assert first.get("/api/v1/auth/me").status_code == 401

        claims = JoseJwtAdapter(runtime.facade._settings).decode(
            new_access, runtime.facade._clock.now()
        )
        assert set(claims.model_dump()) == {"sub", "token_version", "iss", "aud", "iat", "exp"}
        assert claims.sub == user_id
        assert claims.token_version == before_version + 1


def test_password_route_role_matrix_and_csrf_gate(api: ApiHarness) -> None:
    """CSRF/Origin失败403零服务调用；ADMIN/USER 204、GUEST 403。"""
    body = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    spy = PasswordSpyFacade()
    spy_runtime = ApiRuntime(facade=spy, allowed_origins=("https://testserver",))
    with TestClient(create_app(spy_runtime), base_url="https://testserver") as client:
        for headers in (
            {},
            {"Origin": "https://evil.invalid", "X-CSRF-Token": "stolen"},
            {"Origin": "https://testserver"},
            {"Origin": "https://testserver", "X-CSRF-Token": "wrong-token"},
        ):
            response = client.post("/api/v1/auth/password", json=body, headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "permission_denied"
    assert spy.change_calls == 0
    assert spy.authenticate_calls == 0

    admin_response = api.client.post("/api/v1/auth/password", json=body, headers=api.headers)
    assert admin_response.status_code == 204, admin_response.text

    user_harness = make_harness(api.engine, role="USER")
    try:
        user_response = user_harness.client.post(
            "/api/v1/auth/password", json=body, headers=user_harness.headers
        )
        assert user_response.status_code == 204, user_response.text
    finally:
        user_harness.client.__exit__(None, None, None)

    guest_harness = make_harness(api.engine, role="GUEST")
    try:
        guest_response = guest_harness.client.post(
            "/api/v1/auth/password", json=body, headers=guest_harness.headers
        )
        assert guest_response.status_code == 403
        assert guest_response.json()["error"]["code"] == "permission_denied"
    finally:
        guest_harness.client.__exit__(None, None, None)

    # 门面本身也拒绝非USER主体，任何调用方都绕不过路由依赖。
    guest_principal = UsagePrincipal(
        principal_type=PrincipalType.GUEST, guest_device_id="guest-device"
    )
    with pytest.raises(DomainError) as denied:
        api.runtime.facade.change_password(guest_principal, PASSWORD, NEW_PASSWORD)
    assert denied.value.code == "permission_denied"


def test_password_change_never_exposes_secrets_and_respects_layers(
    migrated_db: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    """成功与失败路径都不回显密码/hash/Cookie/JWT/邮箱，且分层冻结不被破坏。"""
    runtime, _ = _runtime_with_limiter(migrated_db, b"l" * 32)
    current_secret = "current-secret-value"
    new_secret = "brand-new-secret-value"
    with caplog.at_level(logging.WARNING), _client(runtime) as client:
        user_id = _register(client, "secret@example.test", current_secret)
        success = client.post(
            "/api/v1/auth/password",
            json={"current_password": current_secret, "new_password": new_secret},
            headers=_headers(client),
        )
        assert success.status_code == 204
        assert success.content == b""
        rotated_access = client.cookies["access_token"]
        rotated_csrf = client.cookies["csrf_token"]

        wrong = client.post(
            "/api/v1/auth/password",
            json={"current_password": "definitely-wrong", "new_password": NEW_PASSWORD},
            headers=_headers(client),
        )
        assert wrong.status_code == 401
        same = client.post(
            "/api/v1/auth/password",
            json={"current_password": new_secret, "new_password": new_secret},
            headers=_headers(client),
        )
        assert same.status_code == 422
        csrf_fail = client.post(
            "/api/v1/auth/password",
            json={"current_password": new_secret, "new_password": NEW_PASSWORD},
            headers={"Origin": "https://testserver", "X-CSRF-Token": "bad"},
        )
        assert csrf_fail.status_code == 403
        openapi = client.get("/openapi.json").json()

    joined = "\n".join((success.text, wrong.text, same.text, csrf_fail.text, caplog.text))
    for secret in (
        current_secret,
        new_secret,
        "definitely-wrong",
        "secret@example.test",
        rotated_access,
        rotated_csrf,
    ):
        assert secret not in joined
    for response in (wrong, same, csrf_fail):
        assert response.json()["error"]["details"] == {}
        assert not ({"access_token", "csrf_token"} & set(response.cookies))

    stored = _password_state(migrated_db, user_id)[0]
    assert stored.startswith("$argon2id$")
    assert stored not in (new_secret, current_secret)
    assert Argon2PasswordHasher().verify(new_secret, stored)

    operation = openapi["paths"]["/api/v1/auth/password"]["post"]
    assert "content" not in operation["responses"]["204"]
    reference = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    dto = openapi["components"]["schemas"][reference.rsplit("/", 1)[-1]]
    assert set(dto["properties"]) == {"current_password", "new_password"}
    assert dto.get("additionalProperties") is False

    for relative in ("app/api/routes.py", "app/api/schemas.py", "app/api/dependencies.py"):
        imported = _imports(ast.parse((ROOT / relative).read_text(encoding="utf-8")))
        assert not any(
            name == denied or name.startswith(f"{denied}.")
            for name in imported
            for denied in ("app.repositories", "app.db", "sqlalchemy")
        )
    service_source = (ROOT / "app/services/auth.py").read_text(encoding="utf-8")
    service_imports = _imports(ast.parse(service_source))
    assert not any(name == "fastapi" or name.startswith("fastapi.") for name in service_imports)
