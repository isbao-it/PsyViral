"""12-07：统一错误映射和未知异常脱敏。"""

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient

from app.api.dependencies import current_principal
from app.api.errors import _validation_code
from app.application.api import ApiRuntime
from app.domain.entities import DomainError
from app.main import create_app
from tests.api._support import ApiHarness

CURRENT_PRINCIPAL_DEPENDENCY = Depends(current_principal)


class ErrorFacade:
    """按Cookie令牌触发领域错误或未预期异常。"""

    def authenticate(self, user_token, raw_device_id, guest_token):
        """触发稳定领域错误或含敏感原文的未知异常。"""
        del raw_device_id, guest_token
        if user_token == "domain":
            raise DomainError("invalid_token")
        raise RuntimeError("SELECT password_hash FROM users WHERE token='secret'")


def test_domain_and_internal_errors_use_fixed_envelope_without_secrets() -> None:
    """响应无FastAPI detail，500仅含request_id且不泄露异常。"""
    runtime = ApiRuntime(facade=ErrorFacade(), allowed_origins=("https://testserver",))
    with TestClient(
        create_app(runtime), base_url="https://testserver", raise_server_exceptions=False
    ) as client:
        client.cookies.set("access_token", "domain")
        domain = client.get("/api/v1/auth/me")
        client.cookies.set("access_token", "boom")
        internal = client.get("/api/v1/auth/me")
    assert domain.status_code == 401
    assert domain.json()["error"]["code"] == "invalid_token"
    assert internal.status_code == 500
    body = internal.json()
    assert body["error"]["code"] == "internal_error"
    assert set(body["error"]["details"]) == {"request_id"}
    serialized = internal.text.lower()
    assert "password_hash" not in serialized
    assert "secret" not in serialized
    assert "traceback" not in serialized
    assert "detail" not in body


# 直接冻结裁决§3全集，禁止从待测映射表反推期望。
ERROR_GROUPS = {
    401: "invalid_credentials invalid_token invalid_device_credential",
    403: "permission_denied principal_mismatch",
    404: "not_found session_not_found content_category_not_found",
    409: (
        "revision_conflict session_revision_conflict script_version_conflict "
        "proposal_version_conflict scoring_run_conflict analysis_idempotency_conflict "
        "statistics_publish_conflict duplicate_case duplicate_review immutable_history "
        "lease_conflict candidate_not_reviewable invalid_case_state "
        "invalid_proposal_transition invalid_usage_transition deleted_case_must_be_hidden "
        "active_term_requires_approval script_already_exists published_statistics_not_found"
        " email_already_registered"
    ),
    422: (
        "invalid_email invalid_session_title invalid_case_patch invalid_analysis_payload "
        "invalid_analysis_evidence inactive_analysis_term inactive_content_category "
        "invalid_analysis_idempotency_key invalid_collection_config invalid_subtitle_payload "
        "invalid_external_content datetime_must_be_utc invalid_score_value "
        "invalid_scoring_config empty_scoring_content invalid_week_window "
        "invalid_creation_request "
        "invalid_usage_input invalid_review_request invalid_auth_request"
    ),
    413: "payload_too_large",
    429: "quota_exceeded too_many_requests",
    502: "analysis_generation_failed asr_unavailable",
    503: (
        "quota_policy_unavailable auth_backend_unavailable auth_configuration_invalid "
        "invalid_config_value analysis_persistence_failed scoring_persistence_failed"
    ),
    504: "asr_timeout",
}
MESSAGES = {
    "invalid_credentials": "邮箱或密码错误",
    "invalid_token": "登录凭证无效",
    "invalid_device_credential": "游客凭证无效",
    "permission_denied": "没有执行该操作的权限",
    "principal_mismatch": "身份信息不一致",
    "not_found": "资源不存在",
    "session_not_found": "会话不存在",
    "content_category_not_found": "内容分类不存在",
    "quota_exceeded": "可用额度不足",
    "too_many_requests": "请求过于频繁，请稍后再试",
    "payload_too_large": "请求体过大",
    "analysis_generation_failed": "内容生成服务暂时不可用",
    "asr_unavailable": "语音识别暂时不可用",
    "asr_timeout": "语音识别超时",
    "invalid_creation_request": "创作请求参数不合法，请检查必填字段、字段类型及取值",
}
SENTINELS = (
    "EXTERNAL_SENTINEL",
    "PROMPT_SENTINEL",
    "TOKEN_SENTINEL",
    "KEY_SENTINEL",
    "SELECT password_hash",
    "C:/private/file",
    "Traceback",
    "RAW_MODEL_SENTINEL",
)

CREATION_BODY_BASES = (
    ("POST", "/sessions", {"title": "有效标题"}, {"title": "str"}),
    (
        "PATCH",
        "/sessions/session-id",
        {"title": "有效标题", "expected_revision": 1},
        {"title": "str", "expected_revision": "int"},
    ),
    (
        "DELETE",
        "/sessions/session-id",
        {"expected_revision": 1},
        {"expected_revision": "int"},
    ),
    (
        "POST",
        "/sessions/session-id/trends",
        {"user_direction": "有效方向"},
        {"user_direction": "str"},
    ),
    (
        "POST",
        "/sessions/session-id/direction/confirm",
        {
            "proposal_id": "proposal-id",
            "expected_version_id": "version-id",
            "category_id": "category-id",
            "user_direction": "有效方向",
        },
        {
            "proposal_id": "str",
            "expected_version_id": "str",
            "category_id": "str",
            "user_direction": "str",
        },
    ),
    (
        "POST",
        "/sessions/session-id/messages",
        {
            "message": "有效消息",
            "script_id": "script-id",
            "editor_version_id": "version-id",
            "scoring_run_id": "run-id",
        },
        {
            "message": "str",
            "script_id": "str",
            "editor_version_id": "str",
            "scoring_run_id": "str",
        },
    ),
    (
        "PUT",
        "/scripts/script-id/draft",
        {"expected_version_id": "version-id", "content": "有效草稿"},
        {"expected_version_id": "str", "content": "str"},
    ),
    (
        "POST",
        "/scripts/script-id/proposals/proposal-id/decision",
        {"decision": "ACCEPT", "expected_version_id": "version-id"},
        {"decision": "literal", "expected_version_id": "str"},
    ),
)


def _creation_body_validation_cases() -> list[
    tuple[str, str, dict[str, object], str, str | None, object]
]:
    """生成8个创作请求DTO的必填字段与通用body拒绝样本。"""
    cases: list[tuple[str, str, dict[str, object], str, str | None, object]] = []
    string_types = (("number", 7), ("bool", True), ("list", ["x"]), ("object", {"x": 1}))
    integer_types = (
        ("text", "not-an-int"),
        ("list", []),
        ("object", {}),
        ("zero", 0),
        ("negative", -1),
    )
    literal_types = (
        ("lowercase", "accept"),
        ("unknown", "MAYBE"),
        ("number", 7),
        ("list", []),
        ("object", {}),
    )

    for method, path, base, fields in CREATION_BODY_BASES:
        for field, kind in fields.items():
            cases.append((method, path, base, "missing", field, None))
            cases.append((method, path, base, "null", field, None))
            invalid_values = {
                "str": string_types,
                "int": integer_types,
                "literal": literal_types,
            }[kind]
            cases.extend(
                (method, path, base, variant, field, value) for variant, value in invalid_values
            )

        cases.extend(
            (method, path, base, variant, None, value)
            for variant, value in (
                ("extra", {"reviewer_id": "EXTERNAL_SENTINEL"}),
                ("body_missing", None),
                ("array", []),
                ("scalar", "scalar"),
                ("bad_json", None),
            )
        )
    return cases


@pytest.mark.parametrize(
    "status,code",
    [(status, code) for status, codes in ERROR_GROUPS.items() for code in codes.split()]
    + [(500, "unexpected"), (500, "unmapped")],
)
def test_every_frozen_error_code_and_sensitive_payload(
    api: ApiHarness, caplog: pytest.LogCaptureFixture, status: int, code: str
) -> None:
    """测试专用故障入口保留真实认证，只注入异常来验证集中HTTP处理器。"""

    def fault(principal=CURRENT_PRINCIPAL_DEPENDENCY):
        assert principal.user_id == api.user_id
        if code == "unexpected":
            raise RuntimeError(" ".join(SENTINELS))
        error = DomainError(code)
        error.args = (" ".join(SENTINELS),)
        raise error

    api.client.app.get("/r06/error")(fault)
    response = api.client.get("/r06/error")
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    if status == 500:
        assert body["error"]["code"] == "internal_error"
        assert body["error"]["message"] == "服务暂时不可用"
        assert set(body["error"]["details"]) == {"request_id"}
        assert len(body["error"]["details"]["request_id"]) == 32
    else:
        assert body["error"] == {
            "code": code,
            "message": MESSAGES.get(code, "请求无法完成"),
            "details": {},
        }
    for sentinel in (*SENTINELS, api.client.cookies["access_token"]):
        assert sentinel not in response.text + caplog.text


@pytest.mark.parametrize(
    "path,payload,code",
    [
        ("/auth/register", {}, "invalid_auth_request"),
        ("/auth/login", {}, "invalid_auth_request"),
        ("/sessions", {}, "invalid_creation_request"),
        ("/collections", {}, "invalid_collection_config"),
        ("/jobs/weekly-lexicon", {}, "invalid_week_window"),
        (
            "/lexicon/candidates/reviews",
            {"reviews": [], "reviewer_id": "TOKEN_SENTINEL"},
            "invalid_review_request",
        ),
        ("/cases/missing/analyses", {}, "invalid_analysis_payload"),
    ],
)
@pytest.mark.parametrize("bad_json", [False, True])
def test_pydantic_missing_fields_and_bad_json(
    api: ApiHarness, path: str, payload: dict, code: str, bad_json: bool
) -> None:
    """坏JSON和字段缺失不得泄露输入，固定端点码与公开message。"""
    kwargs = {"content": '{"EXTERNAL_SENTINEL":'} if bad_json else {"json": payload}
    response = api.client.post(
        "/api/v1" + path, headers={**api.headers, "Content-Type": "application/json"}, **kwargs
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": {"code": code, "message": MESSAGES.get(code, "请求无法完成"), "details": {}}
    }


@pytest.mark.parametrize("path", ["/auth/register", "/auth/login"])
def test_auth_wrong_field_types_are_invalid_auth_request(api: ApiHarness, path: str) -> None:
    """auth字段类型错误属于请求解析失败，不得伪装成凭据错误。"""
    response = api.client.post(
        "/api/v1" + path,
        json={"email": ["user@example.test"], "password": {"value": "password"}},
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": {
            "code": "invalid_auth_request",
            "message": "请求无法完成",
            "details": {},
        }
    }


@pytest.mark.parametrize(
    "path",
    ["/sessions/missing/messages?limit=bad", "/jobs/missing/inputs?limit=101", "/cases?limit=0"],
)
def test_path_resources_and_query_validation(api: ApiHarness, path: str) -> None:
    """真实资源路径携带非法分页时仍是统一422而非默认detail。"""
    response = api.client.get("/api/v1" + path)
    assert response.status_code == 422
    assert set(response.json()) == {"error"}
    assert response.json()["error"]["details"] == {}


def test_creation_validation_uses_honest_presentation_code(api: ApiHarness) -> None:
    """确认请求缺版本字段时返回固定创作校验信封。"""
    response = api.client.post(
        "/api/v1/sessions/session-id/direction/confirm",
        json={
            "proposal_id": "proposal-id",
            "category_id": "category-id",
            "user_direction": "TOKEN_SENTINEL",
        },
        headers=api.headers,
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
    }
    assert "TOKEN_SENTINEL" not in response.text


@pytest.mark.parametrize(
    "method,path,base,variant,field,value",
    _creation_body_validation_cases(),
)
def test_creation_family_body_validation_is_consistent(
    api: ApiHarness,
    method: str,
    path: str,
    base: dict[str, object],
    variant: str,
    field: str | None,
    value: object,
) -> None:
    """8个创作请求体的必填字段和通用拒绝形状使用固定422信封。"""
    payload = dict(base)
    kwargs: dict[str, object]
    headers = {**api.headers, "Content-Type": "application/json"}
    if variant == "missing":
        payload.pop(field)
        kwargs = {"json": payload}
    elif variant == "null":
        payload[field] = None
        kwargs = {"json": payload}
    elif variant == "extra":
        payload.update(value)
        kwargs = {"json": payload}
    elif variant == "body_missing":
        kwargs = {"content": b""}
    elif variant == "array":
        kwargs = {"content": "[]"}
    elif variant == "scalar":
        kwargs = {"content": '"scalar"'}
    elif variant == "bad_json":
        kwargs = {"content": '{"TOKEN_SENTINEL":'}
    else:
        payload[field] = value
        kwargs = {"json": payload}

    response = api.client.request(
        method,
        "/api/v1" + path,
        headers=headers,
        **kwargs,
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
    }


@pytest.mark.parametrize(
    "path",
    [
        "/sessions?limit=0",
        "/sessions?limit=101",
        "/sessions?limit=bad",
        "/sessions/session-id/messages?limit=0",
        "/sessions/session-id/messages?limit=101",
        "/sessions/session-id/messages?limit=bad",
    ],
)
def test_creation_query_validation_uses_same_code(api: ApiHarness, path: str) -> None:
    """会话分页参数在现有校验拒绝时使用创作族表现码。"""
    response = api.client.get("/api/v1" + path, headers=api.headers)
    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "invalid_creation_request",
        "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
        "details": {},
    }


@pytest.mark.parametrize(
    "field,variant,value",
    [
        ("category_id", "omitted", None),
        ("category_id", "null", None),
        ("category_id", "value", "category-id"),
        ("editor_version_id", "omitted", None),
        ("editor_version_id", "null", None),
        ("editor_version_id", "value", "version-id"),
    ],
)
def test_trend_optional_fields_keep_existing_contract(
    api: ApiHarness, field: str, variant: str, value: object
) -> None:
    """Trend两个可选字段省略、null或str时不触发请求结构错误。"""
    payload: dict[str, object] = {"user_direction": "有效方向"}
    if variant != "omitted":
        payload[field] = value
    response = api.client.post(
        "/api/v1/sessions/missing-session/trends",
        json=payload,
        headers=api.headers,
    )
    assert response.status_code != 422 or response.json()["error"]["code"] != (
        "invalid_creation_request"
    )


@pytest.mark.parametrize("field", ["category_id", "editor_version_id"])
@pytest.mark.parametrize("value", [[], {}, 17, True])
def test_trend_optional_fields_reject_non_string_values(
    api: ApiHarness, field: str, value: object
) -> None:
    """Trend可选字段存在时只接受str或null。"""
    response = api.client.post(
        "/api/v1/sessions/missing-session/trends",
        json={"user_direction": "有效方向", field: value},
        headers=api.headers,
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
    }


@pytest.mark.parametrize("decision", ["accept", "REVIEW", 17, [], {}])
def test_creation_literal_and_extra_fields_are_validation_errors(
    api: ApiHarness, decision: object
) -> None:
    """提案决策Literal错误和未知字段都返回固定创作校验信封。"""
    response = api.client.post(
        "/api/v1/scripts/script-id/proposals/proposal-id/decision",
        json={"decision": decision, "expected_version_id": "version-id"},
        headers=api.headers,
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
    }

    for field in ("reviewer_id", "owner_id"):
        response = api.client.post(
            "/api/v1/scripts/script-id/proposals/proposal-id/decision",
            json={
                "decision": "ACCEPT",
                "expected_version_id": "version-id",
                field: "EXTERNAL_SENTINEL",
            },
            headers=api.headers,
        )
        assert response.status_code == 422
        assert response.json()["error"] == {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
        assert "EXTERNAL_SENTINEL" not in response.text


def test_valid_creation_payload_keeps_domain_semantics(api: ApiHarness) -> None:
    """合法会话与草稿请求保留成功、领域拒绝和版本冲突语义。"""
    created = api.client.post(
        "/api/v1/sessions",
        json={"title": "21c contract session"},
        headers=api.headers,
    )
    assert created.status_code == 201
    created_body = created.json()
    assert set(created_body) == {"id", "title", "script_id", "revision"}
    assert created_body["title"] == "21c contract session"
    assert created_body["revision"] == 1

    blank_title = api.client.post("/api/v1/sessions", json={"title": "   "}, headers=api.headers)
    assert blank_title.status_code == 422
    assert blank_title.json()["error"]["code"] == "invalid_session_title"

    detail = api.client.get(f"/api/v1/sessions/{created_body['id']}", headers=api.headers)
    assert detail.status_code == 200
    initial_version_id = detail.json()["script"]["current_version_id"]
    assert isinstance(initial_version_id, str)

    draft = api.client.put(
        f"/api/v1/scripts/{created_body['script_id']}/draft",
        json={"expected_version_id": initial_version_id, "content": "用户草稿正文"},
        headers=api.headers,
    )
    assert draft.status_code == 200
    assert isinstance(draft.json()["version_id"], str)
    assert draft.json()["origin"] == "USER_EDIT"

    stale_draft = api.client.put(
        f"/api/v1/scripts/{created_body['script_id']}/draft",
        json={"expected_version_id": initial_version_id, "content": "过期草稿正文"},
        headers=api.headers,
    )
    assert stale_draft.status_code == 409
    assert stale_draft.json()["error"]["code"] == "script_version_conflict"

    deleted = api.client.request(
        "DELETE",
        f"/api/v1/sessions/{created_body['id']}",
        json={"expected_revision": 1},
        headers=api.headers,
    )
    assert deleted.status_code == 204


def test_body_limit_and_rate_errors_keep_original_codes(api: ApiHarness) -> None:
    """真实超限请求仍返回413；429领域表现由冻结全集独立覆盖。"""
    too_large = api.client.post(
        "/api/v1/sessions",
        content=b"x" * 65537,
        headers={**api.headers, "Content-Type": "application/json"},
    )
    assert too_large.status_code == 413
    assert too_large.json() == {
        "error": {"code": "payload_too_large", "message": "请求体过大", "details": {}}
    }
    assert "too_many_requests" in ERROR_GROUPS[429].split()
    assert "quota_exceeded" in ERROR_GROUPS[429].split()


@pytest.mark.parametrize(
    "mode",
    ["bad_json", "extra", "wrong_type"],
)
def test_creation_validation_never_echoes_sensitive_input(
    api: ApiHarness,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """创作请求解析失败时脱敏输入，且不改变会话、剧本版本或消息。"""
    created = api.client.post(
        "/api/v1/sessions", json={"title": "redaction baseline"}, headers=api.headers
    )
    assert created.status_code == 201
    session_id = created.json()["id"]
    script_id = created.json()["script_id"]
    detail_before = api.client.get(f"/api/v1/sessions/{session_id}", headers=api.headers).json()
    versions_before = api.client.get(
        f"/api/v1/scripts/{script_id}/versions", headers=api.headers
    ).json()["items"]
    messages_before = api.client.get(
        f"/api/v1/sessions/{session_id}/messages", headers=api.headers
    ).json()["items"]

    # 只计创作业务入口；认证依赖的只读调用不属于本断言范围。
    facade = api.client.app.state.api_runtime.facade
    original_confirm_direction = facade.confirm_direction
    business_calls = 0

    def count_confirm_direction(*args: object, **kwargs: object) -> object:
        """记录确认方向业务方法调用次数，并保留原方法行为。"""
        nonlocal business_calls
        business_calls += 1
        return original_confirm_direction(*args, **kwargs)

    monkeypatch.setattr(facade, "confirm_direction", count_confirm_direction)

    def read_scoring_and_usage_counts() -> dict[str, int]:
        """读取临时测试库评分与用量相关表的当前行数。"""
        with api.engine.connect() as connection:
            table_names = (
                connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")
                .scalars()
                .all()
            )
            required_tables = {"scoring_runs", "scoring_items"}
            assert required_tables <= set(table_names)
            usage_tables = {name for name in table_names if "usage" in name.lower()}
            assert usage_tables
            tracked_tables = sorted(required_tables | usage_tables)
            return {
                table_name: connection.exec_driver_sql(
                    f'SELECT COUNT(*) FROM "{table_name.replace(chr(34), chr(34) * 2)}"'
                ).scalar_one()
                for table_name in tracked_tables
            }

    scoring_and_usage_before = read_scoring_and_usage_counts()

    if mode == "bad_json":
        kwargs: dict[str, object] = {
            "content": '{"proposal_id":"PROMPT_SENTINEL","expected_version_id":'
        }
    elif mode == "extra":
        kwargs = {
            "json": {
                "proposal_id": "proposal-id",
                "expected_version_id": "version-id",
                "category_id": "category-id",
                "user_direction": "safe",
                "EXTERNAL_SENTINEL": "KEY_SENTINEL",
            }
        }
    else:
        kwargs = {
            "json": {
                "proposal_id": "proposal-id",
                "expected_version_id": {"content": "RAW_MODEL_SENTINEL"},
                "category_id": "category-id",
                "user_direction": "safe",
            }
        }
    response = api.client.post(
        f"/api/v1/sessions/{session_id}/direction/confirm",
        headers={**api.headers, "Content-Type": "application/json"},
        **kwargs,
    )
    assert response.status_code == 422
    assert business_calls == 0
    assert response.json() == {
        "error": {
            "code": "invalid_creation_request",
            "message": "创作请求参数不合法，请检查必填字段、字段类型及取值",
            "details": {},
        }
    }
    assert "detail" not in response.json()
    for sentinel in SENTINELS:
        assert sentinel not in response.text + caplog.text
    detail_after = api.client.get(f"/api/v1/sessions/{session_id}", headers=api.headers).json()
    versions_after = api.client.get(
        f"/api/v1/scripts/{script_id}/versions", headers=api.headers
    ).json()["items"]
    messages_after = api.client.get(
        f"/api/v1/sessions/{session_id}/messages", headers=api.headers
    ).json()["items"]
    assert detail_after == detail_before
    assert versions_after == versions_before
    assert messages_after == messages_before
    assert read_scoring_and_usage_counts() == scoring_and_usage_before


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/api/v1/sessions-extra", "invalid_analysis_payload"),
        ("/api/v1/scripts-extra", "invalid_analysis_payload"),
        ("/other/sessions", "invalid_analysis_payload"),
        ("/api/v1/sessions", "invalid_creation_request"),
        ("/api/v1/scripts/script-id/draft", "invalid_creation_request"),
    ],
)
def test_creation_mapping_respects_path_boundaries(path: str, expected: str) -> None:
    """创作族识别使用完整API路径段边界，不误命中相似路径。"""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": [],
            "scheme": "https",
            "server": ("testserver", 443),
            "client": ("testclient", 123),
            "query_string": b"",
        }
    )
    assert _validation_code(request) == expected
