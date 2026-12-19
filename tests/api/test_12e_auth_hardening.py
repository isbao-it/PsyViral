"""卡12e认证限速、请求体入口与冻结联动行为。"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.application.api import ApiRuntime
from app.domain.entities import DomainError
from app.main import create_app
from app.services.auth import AuthRateLimiter
from tests.api._support import ApiHarness, job_request
from tests.api.test_12_02_auth_cookie_csrf import _runtime


class MonotonicClock:
    """提供可注入限速器的确定性单调时钟。"""

    def __init__(self) -> None:
        """从零秒开始。"""
        self.current = 0.0

    def __call__(self) -> float:
        """返回当前测试秒数。"""
        return self.current


class RejectingLoginFacade:
    """统计登录调用并固定返回凭据错误。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.login_calls = 0

    def login(self, email: str, password: str):
        """记录一次下游认证调用后返回固定领域错误。"""
        del email, password
        self.login_calls += 1
        raise DomainError("invalid_credentials")


def _limited_runtime(facade, limiter: AuthRateLimiter) -> ApiRuntime:
    """构造显式注入限速器的单应用运行时。"""
    return ApiRuntime(
        facade=facade,
        allowed_origins=("https://testserver",),
        auth_rate_limiter=limiter,
    )


def test_account_fifth_failure_returns_retry_after_and_locked_request_skips_facade(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """账户第5次失败429，后续锁定请求不再进入认证门面。"""
    facade = RejectingLoginFacade()
    limiter = AuthRateLimiter(clock=MonotonicClock(), key_secret=b"e" * 32)
    runtime = _limited_runtime(facade, limiter)
    email = "sensitive-account@example.test"
    forwarded = "198.51.100.77"

    with caplog.at_level(logging.WARNING), TestClient(
        create_app(runtime), base_url="https://testserver"
    ) as client:
        responses = [
            client.post(
                "/api/v1/auth/login",
                json={"email": email, "password": "wrong-pass"},
                headers={"X-Forwarded-For": forwarded},
            )
            for _ in range(5)
        ]
        locked = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "correct-pass"},
            headers={"X-Forwarded-For": "203.0.113.200"},
        )

    assert [response.status_code for response in responses] == [401, 401, 401, 401, 429]
    assert responses[-1].headers["Retry-After"] == "900"
    assert locked.status_code == 429
    assert facade.login_calls == 5
    combined = responses[-1].text + locked.text + caplog.text
    assert email not in combined
    assert forwarded not in combined
    assert "203.0.113.200" not in combined


def test_ip_twentieth_failure_returns_retry_after() -> None:
    """同直连IP对不同账户的第20次失败触发5分钟锁。"""
    facade = RejectingLoginFacade()
    limiter = AuthRateLimiter(clock=MonotonicClock(), key_secret=b"f" * 32)
    with TestClient(
        create_app(_limited_runtime(facade, limiter)), base_url="https://testserver"
    ) as client:
        responses = [
            client.post(
                "/api/v1/auth/login",
                json={"email": f"user{index}@example.test", "password": "wrong-pass"},
            )
            for index in range(20)
        ]

    assert [response.status_code for response in responses[:19]] == [401] * 19
    assert responses[19].status_code == 429
    assert responses[19].headers["Retry-After"] == "300"


def test_registration_validation_failures_count_ignore_xff_and_apps_are_isolated(
    migrated_db: Engine,
) -> None:
    """注册解析失败也计直连IP；伪造XFF无效且不同app互不污染。"""
    first_runtime = _limited_runtime(
        _runtime(migrated_db).facade,
        AuthRateLimiter(clock=MonotonicClock(), key_secret=b"i" * 32),
    )
    second_runtime = _limited_runtime(
        _runtime(migrated_db).facade,
        AuthRateLimiter(clock=MonotonicClock(), key_secret=b"j" * 32),
    )
    first = create_app(first_runtime)
    second = create_app(second_runtime)

    with TestClient(first, base_url="https://testserver") as client:
        responses = [
            client.post(
                "/api/v1/auth/register",
                json={},
                headers={"X-Forwarded-For": f"198.51.100.{index}"},
            )
            for index in range(11)
        ]
    assert [response.status_code for response in responses[:10]] == [422] * 10
    assert responses[10].status_code == 429
    assert responses[10].headers["Retry-After"] == "600"

    with TestClient(second, base_url="https://testserver") as client:
        isolated = client.post("/api/v1/auth/register", json={})
    assert isolated.status_code == 422


def test_registration_success_duplicate_and_validation_results_all_count(
    migrated_db: Engine,
) -> None:
    """201、409与422均占用同一注册IP窗口，第11次固定429。"""
    runtime = _limited_runtime(
        _runtime(migrated_db).facade,
        AuthRateLimiter(clock=MonotonicClock(), key_secret=b"k" * 32),
    )
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        created = client.post(
            "/api/v1/auth/register",
            json={"email": "counted@example.test", "password": "valid-pass"},
        )
        duplicate = client.post(
            "/api/v1/auth/register",
            json={"email": "COUNTED@example.test", "password": "valid-pass"},
        )
        invalid = [client.post("/api/v1/auth/register", json={}) for _ in range(8)]
        limited = client.post("/api/v1/auth/register", json={})

    assert created.status_code == 201
    assert duplicate.status_code == 409
    assert [response.status_code for response in invalid] == [422] * 8
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "600"


def test_payload_too_large_has_fixed_envelope_and_no_retry_after() -> None:
    """65,537字节在路由前固定413，且不混入限速响应头。"""
    facade = RejectingLoginFacade()
    runtime = _limited_runtime(
        facade,
        AuthRateLimiter(clock=MonotonicClock(), key_secret=b"g" * 32),
    )
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        response = client.request(
            "GET",
            "/api/v1/auth/me",
            content=b"x" * 65537,
            headers={"Content-Type": "application/octet-stream"},
        )

    assert response.status_code == 413
    assert response.json() == {
        "error": {"code": "payload_too_large", "message": "请求体过大", "details": {}}
    }
    assert "Retry-After" not in response.headers
    assert facade.login_calls == 0


def test_body_json_csrf_and_field_validation_order(
    migrated_db: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定413、JSON 422、CSRF 403、字段422顺序且不进入会话业务。"""
    runtime = _runtime(migrated_db)
    route_calls = 0
    original_create_session = runtime.facade.create_session

    def tracked_create_session(*args, **kwargs):
        """若错误请求误入业务则记录调用，返回值仅供意外路径继续。"""
        nonlocal route_calls
        route_calls += 1
        return original_create_session(*args, **kwargs)

    monkeypatch.setattr(runtime.facade, "create_session", tracked_create_session)
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "order@example.test", "password": "valid-password"},
        )
        assert registered.status_code == 201
        bad_csrf = {"Origin": "https://testserver", "X-CSRF-Token": "wrong-token"}
        valid_csrf = {
            "Origin": "https://testserver",
            "X-CSRF-Token": client.cookies["csrf_token"],
        }

        oversized = client.post(
            "/api/v1/sessions",
            content=b'{"title":"' + b"x" * 65_537,
            headers={**bad_csrf, "Content-Type": "application/json"},
        )
        malformed = client.post(
            "/api/v1/sessions",
            content=b'{"title":',
            headers={**bad_csrf, "Content-Type": "application/json"},
        )
        bad_field_and_csrf = client.post(
            "/api/v1/sessions",
            json={},
            headers=bad_csrf,
        )
        bad_field_after_csrf = client.post(
            "/api/v1/sessions",
            json={},
            headers=valid_csrf,
        )

    assert [
        oversized.status_code,
        malformed.status_code,
        bad_field_and_csrf.status_code,
        bad_field_after_csrf.status_code,
    ] == [413, 422, 403, 422]
    assert route_calls == 0


@pytest.mark.parametrize("kind", ["collection", "daily", "weekly", "analysis"])
def test_small_json_202_endpoints_keep_accepted_contract(api: ApiHarness, kind: str) -> None:
    """全局请求体中间件不改变四个小JSON异步受理入口。"""
    path, payload, key, _ = job_request(api, kind)
    response = api.client.post(
        path,
        json=payload,
        headers={**api.headers, "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    assert set(response.json()) == {"job_id", "status", "replayed", "accepted_at"}
