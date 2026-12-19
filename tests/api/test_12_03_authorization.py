"""12-03：可信主体与审核身份注入防护。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from app.application.api import ApiRuntime
from app.db import models
from app.domain.entities import PrincipalType, UsagePrincipal
from app.main import create_app
from tests.api._support import ApiHarness, job_request
from tests.api.test_12_02_auth_cookie_csrf import _assert_error, _runtime


class ReviewSpyFacade:
    """允许认证依赖执行，但记录审核动作不得被调用。"""

    def __init__(self) -> None:
        """初始化调用次数。"""
        self.review_calls = 0

    def authenticate(self, *args, **kwargs):
        """返回固定可信USER供依赖解析。"""
        del args, kwargs
        return UsagePrincipal(principal_type=PrincipalType.USER, user_id="admin")

    def require_admin(self, principal: UsagePrincipal) -> None:
        """接受测试中的可信USER为管理员。"""
        assert principal.user_id == "admin"

    def review_candidates(self, *args, **kwargs):
        """若非法body越过DTO校验则记录缺陷。"""
        del args, kwargs
        self.review_calls += 1
        raise AssertionError("review action must not be called")


@pytest.mark.parametrize("injected_field", ["reviewer_id", "role", "user_id"])
def test_reviewer_and_identity_injection_are_422_before_facade(injected_field: str) -> None:
    """body出现reviewer_id/role/user_id即422且应用门面零调用。"""
    facade = ReviewSpyFacade()
    runtime = ApiRuntime(facade=facade, allowed_origins=("https://testserver",))
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        response = client.post(
            "/api/v1/lexicon/candidates/reviews",
            json={
                injected_field: "attacker",
                "reviews": [
                    {
                        "candidate_id": "c1",
                        "decision": "REJECT",
                        "reason": "no",
                        "expected_statistics_set_id": "s1",
                    }
                ],
            },
        )
    assert response.status_code == 422
    assert set(response.json()) == {"error"}
    assert response.json()["error"]["code"] == "invalid_review_request"
    assert facade.review_calls == 0


@pytest.mark.parametrize("resource", ["session", "messages", "versions", "proposals"])
@pytest.mark.parametrize("access", ["owner", "other_owner", "deleted"])
def test_session_resource_authorization_uses_persisted_owner(
    migrated_db: Engine, resource: str, access: str
) -> None:
    """真实创建会话及初稿后，所属者可读，跨owner和已删资源统一404。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "owner@example.com", "password": "owner-password"},
        )
        assert registered.status_code == 201
        headers = {"Origin": "https://testserver", "X-CSRF-Token": client.cookies["csrf_token"]}
        created = client.post("/api/v1/sessions", json={"title": "所有权测试"}, headers=headers)
        assert created.status_code == 201
        session = created.json()
        paths = {
            "session": f"/api/v1/sessions/{session['id']}",
            "messages": f"/api/v1/sessions/{session['id']}/messages",
            "versions": f"/api/v1/scripts/{session['script_id']}/versions",
            "proposals": f"/api/v1/scripts/{session['script_id']}/proposals",
        }
        if access == "other_owner":
            client.cookies.clear()
            other = client.post(
                "/api/v1/auth/register",
                json={"email": "other@example.com", "password": "other-password"},
            )
            assert other.status_code == 201
            assert other.json()["user"]["id"] != registered.json()["user"]["id"]
        elif access == "deleted":
            deleted = client.request(
                "DELETE",
                paths["session"],
                json={"expected_revision": session["revision"]},
                headers=headers,
            )
            assert deleted.status_code == 204
        response = client.get(paths[resource])
        if access != "owner":
            _assert_error(response, 404, "not_found", "资源不存在")
        else:
            assert response.status_code == 200
            if resource == "session":
                assert response.json()["id"] == session["id"]
                assert response.json()["script"]["id"] == session["script_id"]
            elif resource == "versions":
                assert len(response.json()["items"]) == 1
                assert response.json()["items"][0]["origin"] == "INITIAL"
            else:
                assert response.json()["items"] == []


@pytest.mark.parametrize("action", ["list", "rename", "delete"])
def test_guest_cannot_list_rename_or_delete_own_session(migrated_db: Engine, action: str) -> None:
    """游客拥有真实会话仍不能列表或改删，被拒请求不改变已保存会话。"""
    with TestClient(create_app(_runtime(migrated_db)), base_url="https://testserver") as client:
        assert client.post("/api/v1/guest/bootstrap").status_code == 201
        headers = {"Origin": "https://testserver", "X-CSRF-Token": client.cookies["csrf_token"]}
        created = client.post("/api/v1/sessions", json={"title": "游客会话"}, headers=headers)
        assert created.status_code == 201
        session = created.json()
        path = f"/api/v1/sessions/{session['id']}"
        before = client.get(path)
        assert before.status_code == 200
        if action == "list":
            response = client.get("/api/v1/sessions")
        elif action == "rename":
            response = client.patch(
                path,
                json={"title": "不应保存", "expected_revision": session["revision"]},
                headers=headers,
            )
        else:
            response = client.request(
                "DELETE", path, json={"expected_revision": session["revision"]}, headers=headers
            )
        _assert_error(response, 403, "permission_denied", "没有执行该操作的权限")
        after = client.get(path)
        assert after.status_code == 200
        assert after.json() == before.json()


@pytest.mark.parametrize("role", ["ADMIN", "USER", "GUEST"])
@pytest.mark.parametrize(
    "resource",
    [
        "case",
        "review",
        "session",
        "script",
        "proposal",
        "job",
        "users_list",
        "users_patch",
        "password",
    ],
)
def test_complete_role_resource_matrix(api: ApiHarness, role: str, resource: str) -> None:
    """完整三角色九资源矩阵：用户管理仅ADMIN，改密ADMIN/USER可用、GUEST拒绝。"""
    case_id = api.case()
    session = api.session()
    proposal = api.proposal(session)
    path, payload, key, _ = job_request(api, "daily")
    job = api.client.post(path, json=payload, headers={**api.headers, "Idempotency-Key": key})
    assert job.status_code == 202
    managed = api.runtime.facade._auth.register(
        f"managed-{role}-{resource}@r06.test", "managed-password"
    )
    if role != "ADMIN":
        api.client.cookies.clear()
        if role == "USER":
            assert (
                api.client.post(
                    "/api/v1/auth/register",
                    json={"email": "other@r06.test", "password": "r06-password"},
                ).status_code
                == 201
            )
        else:
            assert api.client.post("/api/v1/guest/bootstrap").status_code == 201
    paths = {
        "case": f"/api/v1/cases/{case_id}",
        "review": "/api/v1/lexicon/candidates",
        "session": f"/api/v1/sessions/{session['id']}",
        "script": f"/api/v1/scripts/{session['script_id']}/versions",
        "proposal": f"/api/v1/scripts/{session['script_id']}/proposals/{proposal}/decision",
        "job": f"/api/v1/jobs/{job.json()['job_id']}",
        "users_list": "/api/v1/users",
        "users_patch": f"/api/v1/users/{managed.id}",
        "password": "/api/v1/auth/password",
    }
    if resource == "users_patch":
        response = api.client.patch(
            paths[resource],
            json={
                "expected_role": "USER",
                "expected_status": "enabled",
                "role": "ADMIN",
            },
            headers=api.headers,
        )
    elif resource == "password":
        response = api.client.post(
            paths[resource],
            json={"current_password": "r06-password", "new_password": "rotated-pass"},
            headers=api.headers,
        )
    elif resource == "proposal":
        response = api.client.post(
            paths[resource],
            json={"decision": "REJECT", "expected_version_id": session["version_id"]},
            headers=api.headers,
        )
    else:
        response = api.client.get(paths[resource])
    if resource == "password":
        expected = 204 if role in {"ADMIN", "USER"} else 403
    else:
        expected = (
            200
            if role == "ADMIN"
            else (
                200
                if resource == "case" and role == "USER"
                else (403 if resource in {"case", "review", "job"} else 404)
            )
        )
        if resource in {"users_list", "users_patch"}:
            expected = 200 if role == "ADMIN" else 403
    assert response.status_code == expected, response.text
    if expected not in {200, 204}:
        assert response.json()["error"]["code"] == (
            "not_found" if expected == 404 else "permission_denied"
        )


@pytest.mark.parametrize(
    "decision,access",
    [
        ("ACCEPT", "owner"),
        ("REJECT", "owner"),
        ("ACCEPT", "conflict"),
        ("ACCEPT", "other_owner"),
        ("REJECT", "other_owner"),
    ],
)
def test_proposal_terminal_decision_is_persisted_atomically(
    api: ApiHarness, decision: str, access: str
) -> None:
    """终决回读提案与版本；冲突/跨owner必须零写。"""
    session = api.session()
    proposal = api.proposal(session)
    expected_version = session["version_id"]
    if access == "conflict":
        expected_version = "nonexistent-version"
    elif access == "other_owner":
        api.client.cookies.clear()
        assert (
            api.client.post(
                "/api/v1/auth/register",
                json={"email": "other@r06.test", "password": "r06-password"},
            ).status_code
            == 201
        )
    before = api.counts()
    response = api.client.post(
        f"/api/v1/scripts/{session['script_id']}/proposals/{proposal}/decision",
        json={"decision": decision, "expected_version_id": expected_version},
        headers=api.headers,
    )
    if access != "owner":
        assert response.status_code == (404 if access == "other_owner" else 409), response.text
        assert response.json()["error"]["code"] == (
            "not_found" if access == "other_owner" else "proposal_version_conflict"
        )
        assert api.counts() == before
    else:
        assert response.status_code == 200, response.text
        assert response.json()["status"] == {"ACCEPT": "ACCEPTED", "REJECT": "REJECTED"}[decision]
        assert api.counts()["script_versions"] == before["script_versions"] + (decision == "ACCEPT")
    with api.engine.connect() as connection:
        state = connection.scalar(
            select(models.AIProposal.status).where(models.AIProposal.id == proposal)
        )
        assert state == (
            {"ACCEPT": "ACCEPTED", "REJECT": "REJECTED"}[decision]
            if access == "owner"
            else "PENDING"
        )


def test_proposal_path_mismatch_is_404_without_persistent_changes(api: ApiHarness) -> None:
    """同一主体用错误剧本路径终决提案时，必须在任何持久化写入前返回404。"""
    path_session = api.session()
    proposal_session = api.session()
    proposal = api.proposal(proposal_session, "proposal-path-mismatch")

    with api.engine.connect() as connection:
        before_versions = connection.scalar(
            select(func.count())
            .select_from(models.ScriptVersion)
            .where(models.ScriptVersion.script_id == proposal_session["script_id"])
        )
        before_decisions = connection.scalar(
            select(func.count()).select_from(models.ProposalDecision)
        )

    response = api.client.post(
        f"/api/v1/scripts/{path_session['script_id']}/proposals/{proposal}/decision",
        json={"decision": "ACCEPT", "expected_version_id": proposal_session["version_id"]},
        headers=api.headers,
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "not_found"
    with api.engine.connect() as connection:
        proposal_status = connection.scalar(
            select(models.AIProposal.status).where(models.AIProposal.id == proposal)
        )
        after_versions = connection.scalar(
            select(func.count())
            .select_from(models.ScriptVersion)
            .where(models.ScriptVersion.script_id == proposal_session["script_id"])
        )
        after_decisions = connection.scalar(
            select(func.count()).select_from(models.ProposalDecision)
        )
    assert proposal_status == "PENDING"
    assert after_versions == before_versions
    assert after_decisions == before_decisions
