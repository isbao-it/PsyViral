"""12-06：35条业务路由的薄编排、版本字段与配额错误。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.application.api import ApiRuntime
from app.domain.entities import DomainError, PrincipalType, UsagePrincipal
from app.main import create_app

NOW = datetime(2026, 9, 18, tzinfo=UTC)
PROPOSAL = {
    "proposal_id": "proposal-1",
    "based_on_version_id": "version-1",
    "status": "PENDING",
    "content": "建议稿",
    "diff": "@@ -1 +1 @@",
    "created_at": NOW,
}


class RouteFacade:
    """记录HTTP层交给门面的参数，并返回满足冻结DTO的最小投影。"""

    def __init__(self, quota_error: str | None = None) -> None:
        """保存可选故障方法名；命中时抛出冻结配额错误。"""
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.quota_error = quota_error

    def authenticate(
        self,
        user_token: str | None,
        raw_device_id: str | None,
        guest_token: str | None,
    ) -> UsagePrincipal:
        """从Cookie材料返回固定可信ADMIN用户。"""
        del raw_device_id, guest_token
        assert user_token == "token"
        return UsagePrincipal(principal_type=PrincipalType.USER, user_id="user-1")

    def require_admin(self, principal: UsagePrincipal) -> None:
        """记录ADMIN门收到的是可信主体。"""
        assert principal.user_id == "user-1"
        self.calls.append(("require_admin", (principal,), {}))

    def register(self, email: str, password: str) -> tuple[dict[str, object], str]:
        """返回注册投影与只进Cookie的令牌。"""
        self.calls.append(("register", (email, password), {}))
        return self._user(), "new-token"

    def login(self, email: str, password: str) -> tuple[dict[str, object], str]:
        """返回登录投影与只进Cookie的令牌。"""
        self.calls.append(("login", (email, password), {}))
        return self._user(), "new-token"

    def bootstrap_guest(self) -> tuple[dict[str, object], str, str]:
        """返回游客公开配额与两份Cookie材料。"""
        self.calls.append(("bootstrap_guest", (), {}))
        quota = {"guest_id": "guest-1", "limit": 10, "used": 1, "reserved": 0, "remaining": 9}
        return quota, "device", "guest-token"

    def __getattr__(self, name: str):
        """为每个门面方法提供记录参数的轻量替身。"""

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            if name == self.quota_error:
                raise DomainError("quota_exceeded")
            return self._responses()[name]

        return call

    @staticmethod
    def _user() -> dict[str, object]:
        """返回公开用户投影。"""
        return {"id": "user-1", "email": "user@example.test", "role": "ADMIN"}

    @classmethod
    def _responses(cls) -> dict[str, object]:
        """返回各路由DTO所需的最小合法投影。"""
        mutation = {
            "id": "case-1",
            "revision": 2,
            "visible": True,
            "deleted_at": None,
            "analysis_stale": True,
        }
        script_mutation = {
            "version_id": "version-2",
            "origin": "USER",
            "diff_from_previous": "diff-current",
            "diff_from_last_ai": "diff-ai",
            "last_ai_version_id": "version-1",
        }
        return {
            "current_user": {**cls._user(), "quota_enabled": True, "quota_policy_key": "default"},
            "logout": None,
            "guest_quota": {
                "limit": 10,
                "used": 1,
                "reserved": 0,
                "remaining": 9,
                "registration_required": False,
            },
            "usage": {
                "request_count": 2,
                "input_tokens": 3,
                "output_tokens": 4,
                "estimated_cost": 0.5,
                "quota_enabled": True,
            },
            "accept_collection": cls._job(),
            "accept_daily_collection": cls._job(),
            "accept_weekly_lexicon": cls._job(),
            "accept_case_analysis": cls._job(),
            "get_job": {
                "job_id": "job-1",
                "job_type": "DAILY_COLLECTION",
                "state": "RUNNING",
                "attempt": 1,
                "scheduled_for": NOW,
                "started_at": None,
                "finished_at": None,
                "steps": (),
                "error": None,
            },
            "list_job_inputs": {"items": (), "next_cursor": None},
            "list_candidates": {"items": (), "next_cursor": None},
            "review_candidates": {
                "results": (
                    {
                        "candidate_id": "candidate-ok",
                        "status": "APPROVED",
                        "statistics_set_id": "stats-1",
                        "term_id": "term-1",
                        "error": None,
                    },
                    {
                        "candidate_id": "candidate-bad",
                        "status": None,
                        "statistics_set_id": "stats-1",
                        "term_id": None,
                        "error": {
                            "code": "candidate_not_reviewable",
                            "message": "请求无法完成",
                            "details": {},
                        },
                    },
                )
            },
            "list_cases": {"items": (), "next_cursor": None, "total": 0},
            "get_case": {
                "id": "case-1",
                "title": "案例",
                "platform": "bilibili",
                "tags": (),
                "visible": True,
                "revision": 1,
                "current_analysis_id": None,
                "analysis_stale": False,
                "transcript_available": True,
                "transcript_source": "subtitle",
                "duplicate_of_id": None,
            },
            "revise_case": mutation,
            "set_case_visibility": mutation,
            "delete_case": mutation,
            "restore_case": mutation,
            "case_duplicates": {"items": ()},
            "create_session": {
                "id": "session-1",
                "title": "会话",
                "script_id": "script-1",
                "revision": 1,
            },
            "list_sessions": {"items": (), "next_cursor": None},
            "get_session": {
                "id": "session-1",
                "title": "会话",
                "revision": 1,
                "script": {
                    "id": "script-1",
                    "current_version_id": "version-1",
                    "last_ai_version_id": "version-1",
                    "content": "正文",
                },
                "pending_proposals": ("proposal-1",),
            },
            "rename_session": {"id": "session-1", "title": "新标题", "revision": 2},
            "delete_session": None,
            "list_messages": {"items": (), "next_cursor": None},
            "recommend_trends": {
                "session_id": "session-1",
                "window_start": NOW,
                "window_end": NOW,
                "candidates": ({"rank": 1}, {"rank": 2}, {"rank": 3}),
                "assistant_text": "三个热点方向",
                "proposal": PROPOSAL,
                "replayed": False,
            },
            "confirm_direction": {
                "schema_version": "1.0",
                "category_id": "category-1",
                "category_name": "故事",
                "user_direction": "反转",
                "evidence_case_ids": ("case-1",),
                "trend_input_hash": "a" * 64,
                "confirmed_at": NOW,
                "selected_scoring_run_id": "score-1",
            },
            "creative_turn": {
                "message_id": "message-1",
                "assistant_text": "共创建议",
                "detected_user_edits": {},
                "selected_psychology": (
                    {"rank": 1, "term": "A"},
                    {"rank": 2, "term": "B"},
                    {"rank": 3, "term": "C"},
                ),
                "proposal": PROPOSAL,
                "evidence_case_ids": ("case-1",),
                "replayed": False,
            },
            "save_draft": script_mutation,
            "list_script_versions": {
                "items": (
                    {
                        "version_id": "version-1",
                        "origin": "AI",
                        "content_hash": "b" * 64,
                        "created_at": NOW,
                    },
                )
            },
            "list_proposals": {"items": (PROPOSAL,)},
            "decide_proposal": {
                "proposal_id": "proposal-1",
                "status": "ACCEPTED",
                "current_version_id": "version-2",
                "last_ai_version_id": "version-2",
            },
        }

    @staticmethod
    def _job() -> dict[str, object]:
        """返回固定202投影。"""
        return {"job_id": "job-1", "status": "QUEUED", "replayed": False, "accepted_at": NOW}


ROUTES = (
    (
        "POST",
        "/auth/register",
        {"email": "user@example.test", "password": "password"},
        201,
        "register",
    ),
    ("POST", "/auth/login", {"email": "user@example.test", "password": "password"}, 200, "login"),
    ("GET", "/auth/me", None, 200, "current_user"),
    ("POST", "/auth/logout", None, 204, "logout"),
    ("POST", "/guest/bootstrap", None, 201, "bootstrap_guest"),
    ("GET", "/guest/quota", None, 200, "guest_quota"),
    ("GET", "/usage/me", None, 200, "usage"),
    (
        "POST",
        "/collections",
        {"mode": "keyword", "value": "故事", "comment_limit": 0, "max_videos": 2},
        202,
        "accept_collection",
    ),
    (
        "POST",
        "/jobs/daily-collection",
        {"business_date": "2026-09-18", "keywords": ["故事"], "max_videos_per_keyword": 2},
        202,
        "accept_daily_collection",
    ),
    (
        "POST",
        "/jobs/weekly-lexicon",
        {"week_start": "2026-09-14T00:00:00Z", "week_end": "2026-09-21T00:00:00Z"},
        202,
        "accept_weekly_lexicon",
    ),
    ("GET", "/jobs/job-1", None, 200, "get_job"),
    ("GET", "/jobs/job-1/inputs?cursor=i1&limit=10", None, 200, "list_job_inputs"),
    ("GET", "/lexicon/candidates?status=PENDING&cursor=c1&limit=10", None, 200, "list_candidates"),
    (
        "POST",
        "/lexicon/candidates/reviews",
        {
            "reviews": [
                {
                    "candidate_id": "candidate-ok",
                    "decision": "APPROVE",
                    "reason": "证据充分",
                    "expected_statistics_set_id": "stats-1",
                },
                {
                    "candidate_id": "candidate-bad",
                    "decision": "REJECT",
                    "reason": "状态已变",
                    "expected_statistics_set_id": "stats-1",
                },
            ]
        },
        200,
        "review_candidates",
    ),
    (
        "GET",
        "/cases?q=故事&platform=bilibili&visible=true&cursor=k1&limit=10",
        None,
        200,
        "list_cases",
    ),
    ("GET", "/cases/case-1", None, 200, "get_case"),
    (
        "PATCH",
        "/cases/case-1",
        {"expected_revision": 7, "fields": {"title": "新标题"}, "reason": "纠错"},
        200,
        "revise_case",
    ),
    ("POST", "/cases/case-1/analyses", {"expected_revision": 7}, 202, "accept_case_analysis"),
    (
        "PATCH",
        "/cases/case-1/visibility",
        {"expected_revision": 7, "visible": False, "reason": "隐藏"},
        200,
        "set_case_visibility",
    ),
    ("DELETE", "/cases/case-1", {"expected_revision": 7, "reason": "删除"}, 200, "delete_case"),
    ("POST", "/cases/case-1/restore", {"expected_revision": 8}, 200, "restore_case"),
    ("GET", "/cases/case-1/duplicates", None, 200, "case_duplicates"),
    ("POST", "/sessions", {"title": "会话"}, 201, "create_session"),
    ("GET", "/sessions?cursor=s1&limit=10", None, 200, "list_sessions"),
    ("GET", "/sessions/session-1", None, 200, "get_session"),
    (
        "PATCH",
        "/sessions/session-1",
        {"title": "新标题", "expected_revision": 4},
        200,
        "rename_session",
    ),
    ("DELETE", "/sessions/session-1", {"expected_revision": 4}, 204, "delete_session"),
    ("GET", "/sessions/session-1/messages?before=m2&limit=10", None, 200, "list_messages"),
    (
        "POST",
        "/sessions/session-1/trends",
        {"user_direction": "反转", "category_id": "category-1", "editor_version_id": "version-1"},
        200,
        "recommend_trends",
    ),
    (
        "POST",
        "/sessions/session-1/direction/confirm",
        {
            "proposal_id": "proposal-1",
            "expected_version_id": "version-1",
            "category_id": "category-1",
            "user_direction": "反转",
        },
        200,
        "confirm_direction",
    ),
    (
        "POST",
        "/sessions/session-1/messages",
        {
            "message": "修改开头",
            "script_id": "script-1",
            "editor_version_id": "version-1",
            "scoring_run_id": "score-1",
        },
        200,
        "creative_turn",
    ),
    (
        "PUT",
        "/scripts/script-1/draft",
        {"expected_version_id": "version-1", "content": "新正文"},
        200,
        "save_draft",
    ),
    ("GET", "/scripts/script-1/versions", None, 200, "list_script_versions"),
    ("GET", "/scripts/script-1/proposals", None, 200, "list_proposals"),
    (
        "POST",
        "/scripts/script-1/proposals/proposal-1/decision",
        {"decision": "ACCEPT", "expected_version_id": "version-1"},
        200,
        "decide_proposal",
    ),
)


def _client(facade: RouteFacade) -> TestClient:
    """建立携带可信USER与合法CSRF材料的TestClient。"""
    client = TestClient(
        create_app(ApiRuntime(facade=facade, allowed_origins=("https://testserver",))),
        base_url="https://testserver",
        raise_server_exceptions=False,
    )
    client.cookies.set("access_token", "token")
    client.cookies.set("csrf_token", "csrf")
    return client


@pytest.mark.parametrize("method,path,payload,status,target", ROUTES)
def test_every_frozen_route_smoke(
    method: str, path: str, payload: dict[str, object] | None, status: int, target: str
) -> None:
    """裁决§8的35条路由均只把已解析命令交给应用门面。"""
    facade = RouteFacade()
    with _client(facade) as client:
        response = client.request(
            method,
            "/api/v1" + path,
            headers={
                "Origin": "https://testserver",
                "X-CSRF-Token": "csrf",
                "Idempotency-Key": "route-smoke",
            },
            json=payload,
        )
    assert response.status_code == status, response.text
    assert any(name == target for name, _, _ in facade.calls)
    if target == "review_candidates":
        assert [item["status"] for item in response.json()["results"]] == ["APPROVED", None]
    if target == "recommend_trends":
        assert [item["rank"] for item in response.json()["candidates"]] == [1, 2, 3]
        assert response.json()["proposal"]["proposal_id"] == "proposal-1"
    if target == "creative_turn":
        assert len(response.json()["selected_psychology"]) == 3
        assert response.json()["proposal"]["status"] == "PENDING"


@pytest.mark.parametrize(
    "target,expected_tail",
    [
        ("revise_case", ("case-1", 7, {"title": "新标题"}, "纠错")),
        ("rename_session", ("session-1", "新标题", 4)),
        ("delete_session", ("session-1", 4)),
        ("save_draft", ("script-1", "version-1", "新正文")),
        ("decide_proposal", ("script-1", "proposal-1", "ACCEPT", "version-1")),
    ],
)
def test_revision_and_version_fields_reach_facade(
    target: str, expected_tail: tuple[object, ...]
) -> None:
    """案例revision与会话/剧本version保持原值，不在route重算。"""
    method, path, payload, _, _ = next(item for item in ROUTES if item[4] == target)
    facade = RouteFacade()
    with _client(facade) as client:
        response = client.request(
            method,
            "/api/v1" + path,
            headers={"Origin": "https://testserver", "X-CSRF-Token": "csrf"},
            json=payload,
        )
    assert response.status_code < 300, response.text
    _, args, _ = next(call for call in facade.calls if call[0] == target)
    assert args[1:] == expected_tail


@pytest.mark.parametrize("target", ["recommend_trends", "creative_turn"])
def test_creative_routes_map_quota_exceeded_to_429(target: str) -> None:
    """两个计量创作入口的配额不足均稳定映射429。"""
    method, path, payload, _, _ = next(item for item in ROUTES if item[4] == target)
    facade = RouteFacade(quota_error=target)
    with _client(facade) as client:
        response = client.request(
            method,
            "/api/v1" + path,
            headers={"Origin": "https://testserver", "X-CSRF-Token": "csrf"},
            json=payload,
        )
    assert response.status_code == 429
    assert response.json() == {
        "error": {"code": "quota_exceeded", "message": "可用额度不足", "details": {}}
    }
