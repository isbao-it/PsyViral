"""卡12真库夹具：业务对象经生产仓储创建，认证始终走Cookie。"""

from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, update

from app.application.api import ApiRuntime
from app.db import models
from app.db.session import create_session_factory
from app.domain.entities import (
    AppendCreativeTurnCommand,
    CaseCreateCommand,
    PrincipalType,
    SessionOwner,
    UsagePrincipal,
    UsageReservation,
)
from app.main import create_app
from app.repositories.cases import CaseManagementRepository
from app.repositories.reviews import LexiconReviewRepository
from app.repositories.usage import UsageRepository
from app.services.case_management import CaseManagementService
from app.services.review import ReviewService
from tests.api.test_12_02_auth_cookie_csrf import _runtime


@dataclass
class ApiHarness:
    """保存同一SQLite上的生产门面、HTTP客户端和可信夹具身份。"""

    engine: Engine
    runtime: ApiRuntime
    client: TestClient
    user_id: str

    @property
    def headers(self) -> dict[str, str]:
        """从当前真实Cookie产生合法写请求头。"""
        return {"Origin": "https://testserver", "X-CSRF-Token": self.client.cookies["csrf_token"]}

    def case(self, case_id: str = "case-r06") -> str:
        """经生产案例仓储创建带脱敏哨兵的采集记录，返回ID。"""
        factory = create_session_factory(self.engine)
        CaseManagementRepository(factory, self.runtime.facade._clock).add(
            CaseCreateCommand(
                id=case_id,
                platform="bilibili",
                external_id=case_id,
                canonical_url=f"https://example.invalid/{case_id}",
                title="案例标题",
                collected_at=self.runtime.facade._clock.now(),
                transcript="EXTERNAL_SENTINEL",
                raw_metadata_json='{"source":"RAW_SENTINEL"}',
            )
        )
        return case_id

    def session(self) -> dict[str, Any]:
        """通过HTTP创建会话和初稿，回读版本用于后续真实CAS。"""
        response = self.client.post(
            "/api/v1/sessions", json={"title": "R06会话"}, headers=self.headers
        )
        assert response.status_code == 201, response.text
        created = response.json()
        detail = self.client.get(f"/api/v1/sessions/{created['id']}")
        assert detail.status_code == 200
        return {**created, "version_id": detail.json()["script"]["current_version_id"]}

    def proposal(self, session: dict[str, Any], proposal_id: str = "proposal-r06") -> str:
        """生产预占和append_creative_turn生成提案；fake仅提供模型调用回执。"""
        factory = create_session_factory(self.engine)
        principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id=self.user_id)
        event = UsageRepository(factory).reserve(
            UsageReservation(
                principal=principal,
                request_id=proposal_id,
                policy_version="r06",
                session_id=session["id"],
            )
        )
        # 模型适配器是允许的外部fake；只有它的审计回执直接持久化。
        with factory.begin() as database:
            database.add(
                models.ModelCall(
                    id=f"model-{proposal_id}",
                    usage_event_id=event.id,
                    attempt_no=1,
                    task_type="SCRIPT_COAUTHOR",
                    provider="fake",
                    model="fake-r06",
                    prompt_version="r06",
                    input_hash="a" * 64,
                    input_tokens=1,
                    output_tokens=1,
                    cost_estimate=0,
                    latency_ms=0,
                    status="SUCCESS",
                    created_at=self.runtime.facade._clock.now(),
                )
            )
        self.runtime.facade._scripts.append_creative_turn(
            AppendCreativeTurnCommand(
                task_type="SCRIPT_COAUTHOR",
                input_hash="a" * 64,
                user_message_id=f"user-{proposal_id}",
                assistant_message_id=f"assistant-{proposal_id}",
                proposal_id=proposal_id,
                model_call_id=f"model-{proposal_id}",
                session_id=session["id"],
                script_id=session["script_id"],
                owner=SessionOwner(user_id=self.user_id),
                expected_current_version_id=session["version_id"],
                user_message="修改开头",
                assistant_text="建议稿",
                proposal_content="新的剧本正文",
                unified_diff="",
                created_at=self.runtime.facade._clock.now(),
            )
        )
        return proposal_id

    def counts(self) -> dict[str, int]:
        """独立连接统计任务、外部调用、计量和业务写入，供重放前后对照。"""
        with self.engine.connect() as connection:
            return {
                model.__tablename__: connection.scalar(select(func.count()).select_from(model))
                for model in (
                    models.JobRun,
                    models.JobStep,
                    models.ModelCall,
                    models.UsageEvent,
                    models.VideoCase,
                    models.CaseRevision,
                    models.CaseAnalysis,
                    models.AIProposal,
                    models.ChatMessage,
                    models.ScriptVersion,
                )
            }


def make_harness(engine: Engine, role: str = "ADMIN") -> ApiHarness:
    """装配生产服务并真实注册；ADMIN由可信部署角色配置建立。"""
    runtime = _runtime(engine)
    factory = create_session_factory(engine)
    runtime.facade._cases = CaseManagementService(
        CaseManagementRepository(factory, runtime.facade._clock)
    )
    runtime.facade._reviews = ReviewService(
        LexiconReviewRepository(factory, runtime.facade._clock), runtime.facade._auth
    )
    client = TestClient(
        create_app(runtime), base_url="https://testserver", raise_server_exceptions=False
    )
    client.__enter__()
    if role == "GUEST":
        response = client.post("/api/v1/guest/bootstrap")
        assert response.status_code == 201
        user_id = ""
    else:
        response = client.post(
            "/api/v1/auth/register",
            json={"email": f"{role.lower()}@r06.test", "password": "r06-password"},
        )
        assert response.status_code == 201, response.text
        user_id = response.json()["user"]["id"]
        if role == "ADMIN":
            # 无角色变更公开服务：只设置可信部署角色，权限判定仍实时走AuthService。
            with engine.begin() as connection:
                connection.execute(
                    update(models.User).where(models.User.id == user_id).values(role="ADMIN")
                )
    return ApiHarness(engine, runtime, client, user_id)


def job_request(api: ApiHarness, kind: str) -> tuple[str, dict[str, Any], str, str]:
    """返回四个冻结202入口的合法载荷、自然键和缺键错误码。"""
    if kind == "analysis":
        case_id = api.case()
        return (
            f"/api/v1/cases/{case_id}/analyses",
            {"expected_revision": 1},
            "analysis-r06",
            "invalid_analysis_idempotency_key",
        )
    if kind == "daily":
        return (
            "/api/v1/jobs/daily-collection",
            {"business_date": "2026-09-18", "keywords": ["故事"], "max_videos_per_keyword": 2},
            "daily-collection:2026-09-18",
            "invalid_collection_config",
        )
    if kind == "weekly":
        return (
            "/api/v1/jobs/weekly-lexicon",
            {
                "week_start": "2026-09-14T00:00:00Z",
                "week_end": "2026-09-21T00:00:00Z",
                "pipeline_version": "lexicon-v1",
            },
            "weekly-lexicon:2026-09-14:lexicon-v1",
            "invalid_week_window",
        )
    return (
        "/api/v1/collections",
        {"mode": "keyword", "value": "故事", "comment_limit": 0, "max_videos": 2},
        "collection:bilibili:keyword-r06",
        "invalid_collection_config",
    )
