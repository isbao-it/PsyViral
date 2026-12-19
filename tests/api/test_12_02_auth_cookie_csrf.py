"""12-02：真实认证路径、Secure Cookie与CSRF/Origin。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine

from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.application.api import ApiFacade, ApiRuntime
from app.core.config import Settings
from app.db.session import create_session_factory
from app.main import create_app
from app.repositories.api import ApiReadRepository
from app.repositories.identity import IdentityRepository
from app.repositories.scripts import ScriptRepository
from app.repositories.sessions import SessionRepository
from app.services.auth import AdminUserService, AuthService
from app.services.sessions import SessionService


class FixedClock:
    """为JWT和Cookie集成测试返回固定UTC时刻。"""

    def __init__(self) -> None:
        """保存可推进的测试时间，用于真实JWT过期校验。"""
        self.current = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)

    def now(self) -> datetime:
        """返回固定UTC时刻。"""
        return self.current


def _runtime(migrated_db: Engine, *, clock: FixedClock | None = None) -> ApiRuntime:
    clock = clock or FixedClock()
    factory = create_session_factory(migrated_db)
    settings = Settings(
        jwt_secret="j" * 32,
        guest_device_hmac_secret="g" * 32,
    )
    identities = IdentityRepository(factory)
    auth = AuthService(
        identities,
        Argon2PasswordHasher(),
        JoseJwtAdapter(settings),
        HmacGuestCredentialAdapter(settings),
        clock,
        settings,
    )
    facade = ApiFacade(
        auth=auth,
        admin_users=AdminUserService(identities, Argon2PasswordHasher(), auth, settings),
        reads=ApiReadRepository(factory),
        clock=clock,
        settings=settings,
        sessions=SessionService(SessionRepository(factory, clock), ScriptRepository(factory)),
        scripts=ScriptRepository(factory),
    )
    return ApiRuntime(facade=facade, allowed_origins=("https://testserver",))


def test_register_login_guest_and_csrf_use_secure_cookies(migrated_db: Engine) -> None:
    """身份只来自Cookie，写请求同时要求可信Origin和双提交令牌。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "Creator@Example.com", "password": "safe-password"},
        )
        assert registered.status_code == 201
        assert registered.json()["user"]["email"] == "creator@example.com"
        assert "Secure" in registered.headers["set-cookie"]
        assert "HttpOnly" in registered.headers["set-cookie"]
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200

        denied = client.post("/api/v1/auth/logout")
        assert denied.status_code == 403
        csrf = client.cookies["csrf_token"]
        logged_out = client.post(
            "/api/v1/auth/logout",
            headers={"Origin": "https://testserver", "X-CSRF-Token": csrf},
        )
        assert logged_out.status_code == 204
        assert client.get("/api/v1/auth/me").status_code == 401

        guest = client.post("/api/v1/guest/bootstrap")
        assert guest.status_code == 201
        assert set(guest.json()) == {"guest_id", "limit", "used", "reserved", "remaining"}
        assert client.get("/api/v1/guest/quota").status_code == 200


def _assert_error(response: Response, status: int, code: str, message: str) -> None:
    assert response.status_code == status
    assert response.json() == {"error": {"code": code, "message": message, "details": {}}}


def test_duplicate_email_cannot_create_or_replace_identity(migrated_db: Engine) -> None:
    """重复规范邮箱固定409且不得插入或替换已有用户。"""
    from sqlalchemy import func, select

    from app.db.models import User

    with TestClient(
        create_app(_runtime(migrated_db)),
        base_url="https://testserver",
        raise_server_exceptions=False,
    ) as client:
        first = client.post(
            "/api/v1/auth/register",
            json={"email": "duplicate@r06.test", "password": "original-password"},
        )
        assert first.status_code == 201
        duplicate = client.post(
            "/api/v1/auth/register",
            json={"email": "Duplicate@r06.test", "password": "replacement-password"},
        )
        _assert_error(duplicate, 409, "email_already_registered", "请求无法完成")
        assert "set-cookie" not in duplicate.headers
        with migrated_db.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(User)) == 1
        login = client.post(
            "/api/v1/auth/login",
            json={"email": "duplicate@r06.test", "password": "original-password"},
        )
        assert login.status_code == 200
        assert login.json()["user"] == first.json()["user"]


@pytest.mark.parametrize(
    "path,password",
    [
        ("/api/v1/auth/register", "密" * 7),
        ("/api/v1/auth/register", "密" * 129),
        ("/api/v1/auth/login", "密" * 129),
    ],
)
def test_password_policy_errors_use_fixed_auth_envelope(
    migrated_db: Engine, path: str, password: str
) -> None:
    """注册短长密码与登录超长密码均固定422且不发Cookie。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        response = client.post(
            path,
            json={"email": "policy@example.test", "password": password},
        )
    _assert_error(response, 422, "invalid_auth_request", "请求无法完成")
    assert "set-cookie" not in response.headers
    assert password not in response.text


@pytest.mark.parametrize("identity", ["user", "guest"])
def test_cookie_attributes_and_logs_hide_credentials(
    migrated_db: Engine, caplog: pytest.LogCaptureFixture, identity: str
) -> None:
    """真实签发的每个Cookie属性精确，响应与日志不泄露凭证及密码。"""
    password = "card12-private-password"
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        if identity == "user":
            response = client.post(
                "/api/v1/auth/register",
                json={"email": "cookie@example.com", "password": password},
            )
            expected = {"access_token": True, "csrf_token": False}
        else:
            response = client.post("/api/v1/guest/bootstrap")
            expected = {"guest_device_id": True, "guest_token": True, "csrf_token": False}
        assert response.status_code == 201
        cookies = SimpleCookie()
        for header in response.headers.get_list("set-cookie"):
            cookies.load(header)
        assert set(cookies) == set(expected)
        for name, httponly in expected.items():
            cookie = cookies[name]
            assert cookie["secure"] is True
            assert bool(cookie["httponly"]) is httponly
            assert cookie["samesite"].lower() == "lax"
            assert cookie["path"] == "/"
            assert not cookie["domain"]
            assert not cookie["expires"]
            assert not cookie["max-age"]
            assert cookie.value not in response.text
            assert cookie.value not in caplog.text
        assert password not in response.text + caplog.text


def test_cookie_secure_setting_can_be_disabled_only_by_explicit_runtime(
    migrated_db: Engine,
) -> None:
    """本地HTTP联调显式关闭Secure时，三类身份Cookie与CSRF保持一致。"""
    runtime = replace(_runtime(migrated_db), cookie_secure=False)
    with TestClient(create_app(runtime), base_url="http://localhost:5173") as client:
        user = client.post(
            "/api/v1/auth/register",
            json={"email": "http-dev@example.test", "password": "valid-password"},
        )
        client.cookies.clear()
        guest = client.post("/api/v1/guest/bootstrap")

    assert user.status_code == 201
    assert guest.status_code == 201
    for response in (user, guest):
        assert all("Secure" not in header for header in response.headers.get_list("set-cookie"))


def test_auth_me_and_guest_quota_restore_only_missing_csrf_cookie(
    migrated_db: Engine,
) -> None:
    """刷新恢复接口只补缺失token，已有token时不得轮换。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "restore@example.test", "password": "valid-password"},
        )
        assert registered.status_code == 201
        client.cookies.delete("csrf_token")
        restored_user = client.get("/api/v1/auth/me")
        assert restored_user.status_code == 200
        user_csrf = client.cookies["csrf_token"]
        unchanged_user = client.get("/api/v1/auth/me")
        assert unchanged_user.status_code == 200
        assert client.cookies["csrf_token"] == user_csrf
        assert "set-cookie" not in unchanged_user.headers

        client.cookies.clear()
        bootstrapped = client.post("/api/v1/guest/bootstrap")
        assert bootstrapped.status_code == 201
        client.cookies.delete("csrf_token")
        restored_guest = client.get("/api/v1/guest/quota")
        assert restored_guest.status_code == 200
        guest_csrf = client.cookies["csrf_token"]
        unchanged_guest = client.get("/api/v1/guest/quota")
        assert unchanged_guest.status_code == 200
        assert client.cookies["csrf_token"] == guest_csrf
        assert "set-cookie" not in unchanged_guest.headers


def test_auth_me_rejects_valid_guest_as_missing_user_credential(migrated_db: Engine) -> None:
    """有效游客可恢复额度，但 /auth/me 仍要求注册用户凭证。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        bootstrapped = client.post("/api/v1/guest/bootstrap")
        assert bootstrapped.status_code == 201

        me = client.get("/api/v1/auth/me")

        _assert_error(me, 401, "invalid_token", "登录凭证无效")
        quota = client.get("/api/v1/guest/quota")
        assert quota.status_code == 200
        assert quota.json()["remaining"] == bootstrapped.json()["remaining"]


def test_guest_remains_forbidden_from_user_principal_endpoints(migrated_db: Engine) -> None:
    """有效游客仍被其余用户主体端点及 usage/me 拒绝。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        guest = client.post("/api/v1/guest/bootstrap")
        assert guest.status_code == 201
        headers = {
            "Origin": "https://testserver",
            "X-CSRF-Token": client.cookies["csrf_token"],
        }
        session_id = "00000000-0000-0000-0000-000000000001"
        responses = [
            ("logout", client.post("/api/v1/auth/logout", headers=headers)),
            (
                "change_password",
                client.post(
                    "/api/v1/auth/password",
                    headers=headers,
                    json={"current_password": "valid-password", "new_password": "new-password"},
                ),
            ),
            ("cases", client.get("/api/v1/cases")),
            ("case_detail", client.get(f"/api/v1/cases/{session_id}")),
            ("list_sessions", client.get("/api/v1/sessions")),
            (
                "rename_session",
                client.patch(
                    f"/api/v1/sessions/{session_id}",
                    headers=headers,
                    json={"title": "标题", "expected_revision": 1},
                ),
            ),
            (
                "delete_session",
                client.request(
                    "DELETE",
                    f"/api/v1/sessions/{session_id}",
                    headers=headers,
                    json={"expected_revision": 1},
                ),
            ),
        ]

        for endpoint, response in responses:
            assert response.status_code == 403, endpoint
            assert response.json()["error"]["code"] == "permission_denied"


def test_guest_usage_me_returns_200(migrated_db: Engine) -> None:
    """有效游客可读取聚合用量及固定响应字段。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        guest = client.post("/api/v1/guest/bootstrap")
        assert guest.status_code == 201

        usage = client.get("/api/v1/usage/me")

        assert usage.status_code == 200
        assert set(usage.json()) == {
            "request_count",
            "input_tokens",
            "output_tokens",
            "estimated_cost",
            "quota_enabled",
        }


def test_authentication_entry_points_always_rotate_csrf_cookie(migrated_db: Engine) -> None:
    """注册、登录与每次游客bootstrap成功后都签发新的CSRF token。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "rotate@example.test", "password": "valid-password"},
        )
        assert registered.status_code == 201
        registered_csrf = client.cookies["csrf_token"]
        logged_in = client.post(
            "/api/v1/auth/login",
            json={"email": "rotate@example.test", "password": "valid-password"},
        )
        assert logged_in.status_code == 200
        assert client.cookies["csrf_token"] != registered_csrf

        client.cookies.clear()
        first_guest = client.post("/api/v1/guest/bootstrap")
        assert first_guest.status_code == 201
        first_guest_csrf = client.cookies["csrf_token"]
        second_guest = client.post("/api/v1/guest/bootstrap")
        assert second_guest.status_code == 201
        assert client.cookies["csrf_token"] != first_guest_csrf


def test_login_checks_password_and_uses_persisted_identity(migrated_db: Engine) -> None:
    """注册落库后错密被拒，正确登录回读同一身份。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "login@example.com", "password": "correct-password"},
        )
        assert registered.status_code == 201
        client.cookies.clear()
        rejected = client.post(
            "/api/v1/auth/login",
            json={"email": "login@example.com", "password": "wrong-password"},
        )
        _assert_error(rejected, 401, "invalid_credentials", "邮箱或密码错误")
        assert "access_token" not in client.cookies
        logged_in = client.post(
            "/api/v1/auth/login",
            json={"email": "LOGIN@example.com", "password": "correct-password"},
        )
        assert logged_in.status_code == 200
        assert logged_in.json() == registered.json()
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["id"] == registered.json()["user"]["id"]


@pytest.mark.parametrize("mode", ["expired", "tampered", "revoked"])
def test_invalid_tokens_are_rejected_by_real_auth(migrated_db: Engine, mode: str) -> None:
    """过期、签名篡改和已撤销旧令牌均经真实认证返回401。"""
    clock = FixedClock()
    with TestClient(
        create_app(_runtime(migrated_db, clock=clock)), base_url="https://testserver"
    ) as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "token@example.com", "password": "correct-password"},
        )
        assert registered.status_code == 201
        token = client.cookies["access_token"]
        if mode == "expired":
            # 架构§9.6固定默认有效期3600秒，恰好到期即应拒绝。
            clock.current += timedelta(seconds=3600)
        elif mode == "tampered":
            header, payload, signature = token.split(".")
            changed = "A" if signature[0] != "A" else "B"
            token = f"{header}.{payload}.{changed}{signature[1:]}"
        else:
            logout = client.post(
                "/api/v1/auth/logout",
                headers={
                    "Origin": "https://testserver",
                    "X-CSRF-Token": client.cookies["csrf_token"],
                },
            )
            assert logout.status_code == 204
            assert "access_token" not in client.cookies
        # 撤销测试必须重新送出旧令牌；仅验证清Cookie不能证明服务端撤销。
        client.cookies.clear()
        client.cookies.set("access_token", token)
        _assert_error(client.get("/api/v1/auth/me"), 401, "invalid_token", "登录凭证无效")


@pytest.mark.parametrize("mode", ["mismatched", "missing_device", "missing_token"])
def test_guest_cookie_pair_must_match(migrated_db: Engine, mode: str) -> None:
    """游客两项凭证必须同设备且完整，不能拼接两个真实签发身份。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        first = client.post("/api/v1/guest/bootstrap")
        assert first.status_code == 201
        first_device = client.cookies["guest_device_id"]
        client.cookies.clear()
        second = client.post("/api/v1/guest/bootstrap")
        assert second.status_code == 201
        second_token = client.cookies["guest_token"]
        assert first.json()["guest_id"] != second.json()["guest_id"]
        client.cookies.clear()
        if mode != "missing_device":
            client.cookies.set("guest_device_id", first_device)
        if mode != "missing_token":
            client.cookies.set("guest_token", second_token)
        _assert_error(
            client.get("/api/v1/guest/quota"), 401, "invalid_device_credential", "游客凭证无效"
        )


@pytest.mark.parametrize(
    "mode", ["missing_origin", "foreign_origin", "missing_header", "missing_cookie", "mismatch"]
)
def test_csrf_rejection_does_not_revoke_identity(migrated_db: Engine, mode: str) -> None:
    """缺Origin或双提交任一部分时返回403，并证明拒绝前没有撤销写入。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "csrf@example.com", "password": "correct-password"},
        )
        assert registered.status_code == 201
        headers = {"Origin": "https://testserver", "X-CSRF-Token": client.cookies["csrf_token"]}
        if mode == "missing_origin":
            del headers["Origin"]
        elif mode == "foreign_origin":
            headers["Origin"] = "https://untrusted.invalid"
        elif mode == "missing_header":
            del headers["X-CSRF-Token"]
        elif mode == "missing_cookie":
            client.cookies.delete("csrf_token")
        else:
            headers["X-CSRF-Token"] = "not-the-issued-token"
        _assert_error(
            client.post("/api/v1/auth/logout", headers=headers),
            403,
            "permission_denied",
            "没有执行该操作的权限",
        )
        me = client.get("/api/v1/auth/me")
        assert me.status_code == 200
        assert me.json()["id"] == registered.json()["user"]["id"]
