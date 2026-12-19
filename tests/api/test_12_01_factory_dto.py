"""12-01：应用工厂、冻结路由和显式DTO。"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine

from app.api.schemas import AcceptedJobResponse, CaseDetail, ErrorResponse, UserPublic
from app.db.models import User
from app.db.session import create_db_engine
from app.domain.entities import Role, UserIdentity
from app.main import create_app
from tests.api.test_12_02_auth_cookie_csrf import _runtime

EXPECTED_ROUTES = {
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/auth/password"),
    ("POST", "/api/v1/guest/bootstrap"),
    ("GET", "/api/v1/guest/quota"),
    ("GET", "/api/v1/usage/me"),
    ("GET", "/api/v1/users"),
    ("PATCH", "/api/v1/users/{user_id}"),
    ("POST", "/api/v1/collections"),
    ("POST", "/api/v1/jobs/daily-collection"),
    ("POST", "/api/v1/jobs/weekly-lexicon"),
    ("GET", "/api/v1/jobs/{job_id}"),
    ("GET", "/api/v1/jobs/{job_id}/inputs"),
    ("GET", "/api/v1/lexicon/candidates"),
    ("POST", "/api/v1/lexicon/candidates/reviews"),
    ("GET", "/api/v1/cases"),
    ("GET", "/api/v1/cases/{case_id}"),
    ("PATCH", "/api/v1/cases/{case_id}"),
    ("POST", "/api/v1/cases/{case_id}/analyses"),
    ("PATCH", "/api/v1/cases/{case_id}/visibility"),
    ("DELETE", "/api/v1/cases/{case_id}"),
    ("POST", "/api/v1/cases/{case_id}/restore"),
    ("GET", "/api/v1/cases/{case_id}/duplicates"),
    ("POST", "/api/v1/sessions"),
    ("GET", "/api/v1/sessions"),
    ("GET", "/api/v1/sessions/{session_id}"),
    ("PATCH", "/api/v1/sessions/{session_id}"),
    ("DELETE", "/api/v1/sessions/{session_id}"),
    ("GET", "/api/v1/sessions/{session_id}/messages"),
    ("POST", "/api/v1/sessions/{session_id}/trends"),
    ("POST", "/api/v1/sessions/{session_id}/direction/confirm"),
    ("POST", "/api/v1/sessions/{session_id}/messages"),
    ("PUT", "/api/v1/scripts/{script_id}/draft"),
    ("GET", "/api/v1/scripts/{script_id}/versions"),
    ("GET", "/api/v1/scripts/{script_id}/proposals"),
    ("POST", "/api/v1/scripts/{script_id}/proposals/{proposal_id}/decision"),
}


def test_factory_routes_and_frozen_dto_fields(migrated_db: Engine) -> None:
    """两次工厂调用状态隔离且OpenAPI只暴露冻结业务路由。"""
    first = create_app(_runtime(migrated_db))
    second = create_app(_runtime(migrated_db))
    assert first is not second
    with TestClient(first, base_url="https://testserver") as client:
        schema = client.get("/openapi.json").json()
    actual = {
        (method.upper(), path)
        for path, item in schema["paths"].items()
        for method in item
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    assert actual == EXPECTED_ROUTES
    assert tuple(AcceptedJobResponse.model_fields) == (
        "job_id",
        "status",
        "replayed",
        "accepted_at",
    )
    assert tuple(ErrorResponse.model_fields) == ("error",)
    assert tuple(CaseDetail.model_fields) == (
        "id",
        "title",
        "platform",
        "tags",
        "visible",
        "revision",
        "current_analysis_id",
        "analysis_stale",
        "transcript_available",
        "transcript_source",
        "duplicate_of_id",
    )


# 期望来自裁决§8，不从router元数据生成，避免把实现的错误复制成期望。
EXPECTED_RESPONSES = [
    ("POST", "/auth/register", 201, "AuthResponse"),
    ("POST", "/auth/login", 200, "AuthResponse"),
    ("GET", "/auth/me", 200, "CurrentUserResponse"),
    ("POST", "/auth/logout", 204, None),
    ("POST", "/auth/password", 204, None),
    ("POST", "/guest/bootstrap", 201, "GuestBootstrapResponse"),
    ("GET", "/guest/quota", 200, "GuestQuotaResponse"),
    ("GET", "/usage/me", 200, "UsageResponse"),
    ("GET", "/users", 200, "UserPageResponse"),
    ("PATCH", "/users/{user_id}", 200, "ManagedUserResponse"),
    ("POST", "/collections", 202, "AcceptedJobResponse"),
    ("POST", "/jobs/daily-collection", 202, "AcceptedJobResponse"),
    ("POST", "/jobs/weekly-lexicon", 202, "AcceptedJobResponse"),
    ("GET", "/jobs/{job_id}", 200, "JobView"),
    ("GET", "/jobs/{job_id}/inputs", 200, "JobInputPage"),
    ("GET", "/lexicon/candidates", 200, "CandidatePage"),
    ("POST", "/lexicon/candidates/reviews", 200, "CandidateReviewsResponse"),
    ("GET", "/cases", 200, "CasePage"),
    ("GET", "/cases/{case_id}", 200, "CaseDetail"),
    ("PATCH", "/cases/{case_id}", 200, "CaseMutation"),
    ("POST", "/cases/{case_id}/analyses", 202, "AcceptedJobResponse"),
    ("PATCH", "/cases/{case_id}/visibility", 200, "CaseMutation"),
    ("DELETE", "/cases/{case_id}", 200, "CaseMutation"),
    ("POST", "/cases/{case_id}/restore", 200, "CaseMutation"),
    ("GET", "/cases/{case_id}/duplicates", 200, "DuplicatePage"),
    ("POST", "/sessions", 201, "SessionCreated"),
    ("GET", "/sessions", 200, "SessionPage"),
    ("GET", "/sessions/{session_id}", 200, "SessionDetail"),
    ("PATCH", "/sessions/{session_id}", 200, "SessionMutation"),
    ("DELETE", "/sessions/{session_id}", 204, None),
    ("GET", "/sessions/{session_id}/messages", 200, "MessagePage"),
    ("POST", "/sessions/{session_id}/trends", 200, "TrendRecommendationResponse"),
    ("POST", "/sessions/{session_id}/direction/confirm", 200, "ConfirmedDirectionResponse"),
    ("POST", "/sessions/{session_id}/messages", 200, "CreativeTurn"),
    ("PUT", "/scripts/{script_id}/draft", 200, "ScriptMutation"),
    ("GET", "/scripts/{script_id}/versions", 200, "ScriptVersionPage"),
    ("GET", "/scripts/{script_id}/proposals", 200, "ProposalPage"),
    (
        "POST",
        "/scripts/{script_id}/proposals/{proposal_id}/decision",
        200,
        "ProposalDecisionResponse",
    ),
]


def test_openapi_success_status_and_response_models_are_frozen(migrated_db: Engine) -> None:
    """38条路由的成功码和出网DTO逐项匹配裁决，恰好四个202。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        response = client.get("/openapi.json")
        assert response.status_code == 200
        paths = response.json()["paths"]
    assert {
        (method, f"/api/v1{path}") for method, path, _, _ in EXPECTED_RESPONSES
    } == EXPECTED_ROUTES
    accepted = set()
    for method, path, status, model in EXPECTED_RESPONSES:
        responses = paths[f"/api/v1{path}"][method.lower()]["responses"]
        assert {code for code in responses if code.startswith("2")} == {str(status)}
        if model is None:
            assert "content" not in responses[str(status)]
        else:
            schema = responses[str(status)]["content"]["application/json"]["schema"]
            assert schema == {"$ref": f"#/components/schemas/{model}"}
        if status == 202:
            accepted.add(path)
    assert accepted == {
        "/collections",
        "/jobs/daily-collection",
        "/jobs/weekly-lexicon",
        "/cases/{case_id}/analyses",
    }


@pytest.mark.parametrize("kind", ["orm", "domain", "secret"])
def test_response_dto_rejects_unmapped_internal_objects(kind: str) -> None:
    """响应DTO拒绝直接传入ORM、领域对象或秘密值，不自动读取内部属性。"""
    if kind == "orm":
        value = User(id="private-user", normalized_email="private@example.com", role="USER")
    elif kind == "domain":
        value = UserIdentity(
            id="private-user", normalized_email="private@example.com", role=Role.USER
        )
    else:
        value = {"id": SecretStr("private-token"), "email": "private@example.com", "role": "USER"}
    with pytest.raises(ValidationError):
        UserPublic.model_validate(value)


def test_two_apps_keep_database_and_cookie_identity_isolated(
    migrated_db: Engine, tmp_path: Path
) -> None:
    """两库分别经真实迁移与注册落库，相同签名配置也不能跨库认证。"""
    second_engine = create_db_engine(f"sqlite:///{(tmp_path / 'second.db').as_posix()}")
    try:
        config = Config("alembic.ini")
        with second_engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0001_init")
            connection.commit()
        first_app = create_app(_runtime(migrated_db))
        second_app = create_app(_runtime(second_engine))
        assert first_app.state.api_runtime is not second_app.state.api_runtime
        with (
            TestClient(first_app, base_url="https://testserver") as first,
            TestClient(second_app, base_url="https://testserver") as second,
        ):
            payload = {"email": "isolated@example.com", "password": "isolated-password"}
            first_user = first.post("/api/v1/auth/register", json=payload)
            assert first_user.status_code == 201
            second.cookies.set("access_token", first.cookies["access_token"])
            assert second.get("/api/v1/auth/me").status_code == 401
            second.cookies.clear()
            # 两个库允许注册同邮箱；若工厂共用库，此处应触发唯一性冲突。
            second_user = second.post("/api/v1/auth/register", json=payload)
            assert second_user.status_code == 201
            assert first_user.json()["user"]["id"] != second_user.json()["user"]["id"]
            assert first.get("/api/v1/auth/me").json()["id"] == first_user.json()["user"]["id"]
            assert second.get("/api/v1/auth/me").json()["id"] == second_user.json()["user"]["id"]
    finally:
        second_engine.dispose()
