"""卡12应用门面：把可信HTTP输入编排为04至11公开服务调用。"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from app.core.config import Settings
from app.domain.entities import (
    ApprovedAlias,
    CandidateApproval,
    CandidateRejection,
    CaseRevisionPatch,
    ConfirmDirectionCommand,
    CreativeTurnCommand,
    DomainError,
    ManagedUser,
    PrincipalType,
    ProposalTerminalDecision,
    Role,
    SessionOwner,
    TrendRecommendationCommand,
    UsagePrincipal,
    UserListQuery,
    UserStatus,
)
from app.domain.ports import ApiReadRepositoryPort, ClockPort, ScriptRepositoryPort
from app.services.auth import AdminUserService, AuthRateLimiter, AuthService
from app.services.case_management import CaseManagementService
from app.services.creative import CreativeService
from app.services.review import ReviewService
from app.services.sessions import SessionService

_IDEMPOTENCY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True, slots=True)
class ApiRuntime:
    """保存单个应用实例的门面、可信来源与Cookie策略。"""

    facade: Any
    allowed_origins: tuple[str, ...]
    auth_rate_limiter: AuthRateLimiter | None = None
    cookie_secure: bool = True


def validate_idempotency_key(value: str | None, error_code: str) -> str:
    """原样校验1至128位冻结ASCII字符集，不做任何规范化。"""
    if value is None or _IDEMPOTENCY_PATTERN.fullmatch(value) is None:
        raise DomainError(error_code)
    return value


def _canonical_hash(value: Mapping[str, object]) -> str:
    """对HTTP已解析载荷生成稳定hash，避免持久化任何正文。"""
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _owner(principal: UsagePrincipal) -> SessionOwner:
    """把可信USER/GUEST主体转换为恰一所有者。"""
    if principal.principal_type is PrincipalType.SYSTEM:
        raise DomainError("permission_denied")
    return SessionOwner(
        user_id=principal.user_id,
        guest_device_id=principal.guest_device_id,
    )


class ApiFacade:
    """提供路由唯一可调用的薄应用用例集合。"""

    def __init__(
        self,
        *,
        auth: AuthService,
        reads: ApiReadRepositoryPort,
        clock: ClockPort,
        settings: Settings,
        admin_users: AdminUserService | None = None,
        sessions: SessionService | None = None,
        cases: CaseManagementService | None = None,
        reviews: ReviewService | None = None,
        scripts: ScriptRepositoryPort | None = None,
        creative: CreativeService | None = None,
    ) -> None:
        """注入公开服务和端口；缺少可选服务时相应端点固定503。"""
        self._auth = auth
        self._admin_users = admin_users
        self._reads = reads
        self._clock = clock
        self._settings = settings
        self._sessions = sessions
        self._cases = cases
        self._reviews = reviews
        self._scripts = scripts
        self._creative = creative

    def register(self, email: str, password: str) -> tuple[Mapping[str, object], str]:
        """调用真实AuthService注册后再登录签发Cookie凭证。"""
        identity = self._auth.register(email, password)
        _, token = self._auth.login(email, password)
        return self._user(identity), token

    def login(self, email: str, password: str) -> tuple[Mapping[str, object], str]:
        """调用真实AuthService登录并返回脱敏用户与令牌。"""
        identity, token = self._auth.login(email, password)
        return self._user(identity), token

    def change_password(
        self,
        principal: UsagePrincipal,
        current_password: str,
        new_password: str,
        rate_limiter: AuthRateLimiter | None = None,
    ) -> str:
        """校验当前密码并原子换密，返回当前浏览器的新访问令牌。"""
        if principal.principal_type is not PrincipalType.USER or principal.user_id is None:
            raise DomainError("permission_denied")
        return self._auth.change_password(
            principal.user_id,
            current_password,
            new_password,
            rate_limiter=rate_limiter,
        )

    def authenticate(
        self,
        user_token: str | None,
        raw_device_id: str | None,
        guest_token: str | None,
    ) -> UsagePrincipal:
        """只从Cookie材料选择USER或双Cookie GUEST可信主体。"""
        if user_token is not None:
            return self._auth.user_principal(user_token)
        if raw_device_id is not None or guest_token is not None:
            if raw_device_id is None or guest_token is None:
                raise DomainError("invalid_device_credential")
            return self._auth.guest_principal(raw_device_id, guest_token)
        raise DomainError("invalid_token")

    def current_user(self, user_token: str | None) -> Mapping[str, object]:
        """实时认证USER并投影当前配置中的封闭测试配额接缝。"""
        if user_token is None:
            raise DomainError("invalid_token")
        identity = self._auth.authenticate_user(user_token)
        return {
            **self._user(identity),
            "quota_enabled": self._settings.quota_enabled,
            "quota_policy_key": self._settings.quota_policy_key,
        }

    def logout(self, principal: UsagePrincipal) -> None:
        """撤销当前USER全部旧令牌版本。"""
        if principal.user_id is None:
            raise DomainError("permission_denied")
        self._auth.revoke_user_tokens(principal.user_id)

    def bootstrap_guest(self) -> tuple[Mapping[str, object], str, str]:
        """建立真实游客设备并返回只供Cookie保存的两项凭证。"""
        raw_device_id, token = self._auth.issue_guest_credential()
        principal = self._auth.guest_principal(raw_device_id, token)
        quota = self._reads.get_guest_quota(principal.guest_device_id or "")
        if quota is None:
            raise DomainError("invalid_device_credential")
        return quota, raw_device_id, token

    def guest_quota(self, principal: UsagePrincipal) -> Mapping[str, object]:
        """返回可信GUEST服务端次数，拒绝USER冒用。"""
        if principal.principal_type is not PrincipalType.GUEST:
            raise DomainError("permission_denied")
        quota = self._reads.get_guest_quota(principal.guest_device_id or "")
        if quota is None:
            raise DomainError("not_found")
        return {
            field: quota[field]
            for field in ("limit", "used", "reserved", "remaining", "registration_required")
        }

    def usage(self, principal: UsagePrincipal) -> Mapping[str, object]:
        """返回可信主体用量并附公开配额开关。"""
        return {
            **self._reads.get_usage(principal),
            "quota_enabled": self._settings.quota_enabled,
        }

    def require_admin(self, principal: UsagePrincipal) -> None:
        """每次管理员入口都实时回库复核角色。"""
        self._auth.require_role(principal, Role.ADMIN)

    def is_admin(self, principal: UsagePrincipal) -> bool:
        """返回实时ADMIN判断，普通USER不被当作异常。"""
        try:
            self.require_admin(principal)
        except DomainError as error:
            if error.code == "permission_denied":
                return False
            raise
        return True

    def list_users(
        self, principal: UsagePrincipal, query: UserListQuery
    ) -> Mapping[str, object]:
        """调用管理员服务并逐字段映射脱敏用户页。"""
        service = self._admin_user_service()
        page = service.list_users(principal, query)
        return {
            "items": [self._managed_user(item) for item in page.items],
            "next_cursor": page.next_cursor,
        }

    def set_user_role(
        self,
        principal: UsagePrincipal,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        role: Role,
    ) -> Mapping[str, object]:
        """调用管理员服务以CAS修改角色并返回显式公开字段。"""
        result = self._admin_user_service().set_role(
            principal, user_id, expected_role, expected_status, role
        )
        return self._managed_user(result)

    def set_user_status(
        self,
        principal: UsagePrincipal,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        status: UserStatus,
    ) -> Mapping[str, object]:
        """调用管理员服务以CAS修改状态并返回显式公开字段。"""
        result = self._admin_user_service().set_status(
            principal, user_id, expected_role, expected_status, status
        )
        return self._managed_user(result)

    def accept_collection(
        self,
        principal: UsagePrincipal,
        payload: Mapping[str, object],
        idempotency_key: str | None,
    ) -> Mapping[str, object]:
        """只受理采集任务，绝不在HTTP请求内调用爬虫。"""
        self.require_admin(principal)
        key = validate_idempotency_key(idempotency_key, "invalid_collection_config")
        return self._accept_job("COLLECTION", "COLLECT", key, payload)

    def accept_daily_collection(
        self,
        principal: UsagePrincipal,
        payload: Mapping[str, object],
        idempotency_key: str | None,
    ) -> Mapping[str, object]:
        """校验每日自然键后受理任务。"""
        self.require_admin(principal)
        key = validate_idempotency_key(idempotency_key, "invalid_collection_config")
        expected = f"daily-collection:{payload['business_date']}"
        if key != expected:
            raise DomainError("invalid_collection_config")
        return self._accept_job("DAILY_COLLECTION", "COLLECT", key, payload)

    def accept_weekly_lexicon(
        self,
        principal: UsagePrincipal,
        payload: Mapping[str, object],
        idempotency_key: str | None,
    ) -> Mapping[str, object]:
        """校验整七天窗口和自然键后受理周任务。"""
        self.require_admin(principal)
        key = validate_idempotency_key(idempotency_key, "invalid_week_window")
        week_start = payload["week_start"]
        week_end = payload["week_end"]
        if not hasattr(week_start, "tzinfo") or not hasattr(week_end, "tzinfo"):
            raise DomainError("invalid_week_window")
        if week_start.tzinfo is None or week_end - week_start != timedelta(days=7):
            raise DomainError("invalid_week_window")
        expected = f"weekly-lexicon:{week_start.date().isoformat()}:{payload['pipeline_version']}"
        if key != expected:
            raise DomainError("invalid_week_window")
        return self._accept_job("WEEKLY_LEXICON", "EXTRACT", key, payload)

    def accept_case_analysis(
        self,
        principal: UsagePrincipal,
        case_id: str,
        expected_revision: int,
        idempotency_key: str | None,
    ) -> Mapping[str, object]:
        """验证案例当前修订后，以作用域键受理重新分析。"""
        self.require_admin(principal)
        key = validate_idempotency_key(idempotency_key, "invalid_analysis_idempotency_key")
        current = self._reads.get_case(case_id, include_hidden=True)
        if current is None:
            raise DomainError("not_found")
        if current["revision"] != expected_revision:
            raise DomainError("revision_conflict")
        effective_key = f"case-analysis:{case_id}:r{expected_revision}:{key}"
        return self._accept_job(
            "CASE_ANALYSIS",
            "ANALYZE",
            effective_key,
            {"case_id": case_id, "expected_revision": expected_revision},
            conflict_code="analysis_idempotency_conflict",
        )

    def get_job(self, principal: UsagePrincipal, job_id: str) -> Mapping[str, object]:
        """ADMIN读取任务安全投影并把内部错误码映射为公开壳。"""
        self.require_admin(principal)
        result = self._reads.get_job(job_id)
        if result is None:
            raise DomainError("not_found")
        error = result.get("error")
        if isinstance(error, Mapping):
            code = str(error.get("code") or "internal_error")
            result = {
                **result,
                "error": {"code": code, "message": "任务执行失败", "details": {}},
            }
        return result

    def list_job_inputs(
        self, principal: UsagePrincipal, job_id: str, cursor: str | None, limit: int
    ) -> Mapping[str, object]:
        """ADMIN分页读取周任务安全输入字段。"""
        self.require_admin(principal)
        items, next_cursor = self._reads.list_job_inputs(job_id, cursor, limit)
        return {"items": items, "next_cursor": next_cursor}

    def list_candidates(
        self, principal: UsagePrincipal, status: str, cursor: str | None, limit: int
    ) -> Mapping[str, object]:
        """ADMIN分页读取候选。"""
        self.require_admin(principal)
        items, next_cursor = self._reads.list_candidates(status, cursor, limit)
        return {"items": items, "next_cursor": next_cursor}

    def review_candidates(
        self, principal: UsagePrincipal, reviews: Sequence[Mapping[str, object]]
    ) -> Mapping[str, object]:
        """用可信ADMIN用户ID逐项构造审核命令并保留部分成功。"""
        self.require_admin(principal)
        if principal.user_id is None or self._reviews is None:
            raise DomainError("permission_denied")
        results: list[Mapping[str, object]] = []
        for item in reviews:
            candidate_id = str(item["candidate_id"])
            statistics_set_id = str(item["expected_statistics_set_id"])
            try:
                candidate = self._reads.get_candidate(candidate_id)
                if candidate is None:
                    raise DomainError("candidate_not_reviewable")
                if item["decision"] == "APPROVE":
                    proposed_name = str(candidate["proposed_name"])
                    aliases = tuple(
                        ApprovedAlias(alias=str(alias), normalized_alias=str(alias).casefold())
                        for alias in candidate["aliases"]
                        if str(alias).casefold() != proposed_name.casefold()
                    )
                    term = self._reviews.approve(
                        principal,
                        CandidateApproval(
                            candidate_id=candidate_id,
                            reviewer_id=principal.user_id,
                            canonical_name=proposed_name,
                            expected_statistics_set_id=statistics_set_id,
                            normalized_name=proposed_name.casefold(),
                            definition=str(item["reason"]),
                            reason=str(item["reason"]),
                            aliases=aliases,
                        ),
                    )
                    status, term_id = "APPROVED", term.id
                else:
                    rejected = self._reviews.reject(
                        principal,
                        CandidateRejection(
                            candidate_id=candidate_id,
                            reviewer_id=principal.user_id,
                            reason=str(item["reason"]),
                            expected_statistics_set_id=statistics_set_id,
                        ),
                    )
                    status, term_id = rejected.status.value, None
                results.append(
                    {
                        "candidate_id": candidate_id,
                        "status": status,
                        "statistics_set_id": statistics_set_id,
                        "term_id": term_id,
                        "error": None,
                    }
                )
            except DomainError as error:
                results.append(
                    {
                        "candidate_id": candidate_id,
                        "status": None,
                        "statistics_set_id": statistics_set_id,
                        "term_id": None,
                        "error": {
                            "code": error.code,
                            "message": "候选审核失败",
                            "details": {},
                        },
                    }
                )
        return {"results": results}

    def list_cases(
        self,
        principal: UsagePrincipal,
        *,
        search_text: str | None,
        platform: str | None,
        visible: bool | None,
        cursor: str | None,
        limit: int,
    ) -> Mapping[str, object]:
        """USER可读可见案例，ADMIN可按visible筛选。"""
        if principal.principal_type is not PrincipalType.USER:
            raise DomainError("permission_denied")
        admin = self.is_admin(principal)
        items, next_cursor, total = self._reads.list_cases(
            search_text=search_text,
            platform=platform,
            visible=visible,
            cursor=cursor,
            limit=limit,
            include_hidden=admin,
        )
        return {"items": items, "next_cursor": next_cursor, "total": total}

    def get_case(self, principal: UsagePrincipal, case_id: str) -> Mapping[str, object]:
        """按角色控制隐藏案例读取，跨边界统一not_found。"""
        if principal.principal_type is not PrincipalType.USER:
            raise DomainError("permission_denied")
        result = self._reads.get_case(case_id, include_hidden=self.is_admin(principal))
        if result is None:
            raise DomainError("not_found")
        return result

    def revise_case(
        self,
        principal: UsagePrincipal,
        case_id: str,
        expected_revision: int,
        fields: Mapping[str, object],
        reason: str,
    ) -> Mapping[str, object]:
        """以可信ADMIN用户ID构造案例修订命令。"""
        self.require_admin(principal)
        if principal.user_id is None or self._cases is None:
            raise DomainError("permission_denied")
        patch = CaseRevisionPatch(
            **fields,
            reason=reason,
            actor_user_id=principal.user_id,
        )
        result = self._cases.revise(case_id, expected_revision, patch)
        return self._case_mutation(result)

    def set_case_visibility(
        self,
        principal: UsagePrincipal,
        case_id: str,
        expected_revision: int,
        visible: bool,
        reason: str,
    ) -> Mapping[str, object]:
        """隐藏或恢复案例，身份只取可信ADMIN。"""
        self.require_admin(principal)
        if principal.user_id is None or self._cases is None:
            raise DomainError("permission_denied")
        if visible:
            result = self._cases.restore(case_id, expected_revision, reason, principal.user_id)
        else:
            result = self._cases.hide(case_id, expected_revision, reason, principal.user_id)
        return self._case_mutation(result)

    def delete_case(
        self,
        principal: UsagePrincipal,
        case_id: str,
        expected_revision: int,
        reason: str,
    ) -> Mapping[str, object]:
        """执行案例软删除。"""
        self.require_admin(principal)
        if principal.user_id is None or self._cases is None:
            raise DomainError("permission_denied")
        result = self._cases.soft_delete(case_id, expected_revision, reason, principal.user_id)
        return self._case_mutation(result)

    def restore_case(
        self, principal: UsagePrincipal, case_id: str, expected_revision: int
    ) -> Mapping[str, object]:
        """以固定可审计原因恢复软删案例。"""
        self.require_admin(principal)
        if principal.user_id is None or self._cases is None:
            raise DomainError("permission_denied")
        result = self._cases.restore(case_id, expected_revision, "API_RESTORE", principal.user_id)
        return self._case_mutation(result)

    def case_duplicates(self, principal: UsagePrincipal, case_id: str) -> Mapping[str, object]:
        """ADMIN读取已记录重复关系。"""
        self.require_admin(principal)
        return {"items": self._reads.list_case_duplicates(case_id)}

    def create_session(self, principal: UsagePrincipal, title: str) -> Mapping[str, object]:
        """创建会话并用生产剧本仓储建立空INITIAL版本。"""
        sessions = self._session_service()
        owner = _owner(principal)
        session_id = secrets.token_hex(16)
        script_id = secrets.token_hex(16)
        version_id = secrets.token_hex(16)
        session = sessions.create(session_id, owner, title)
        sessions.create_initial_script(
            script_id,
            session_id,
            owner,
            session.title,
            version_id,
            "",
            self._clock.now(),
        )
        return {
            "id": session.id,
            "title": session.title,
            "script_id": script_id,
            "revision": session.revision,
        }

    def list_sessions(
        self, principal: UsagePrincipal, cursor: str | None, limit: int
    ) -> Mapping[str, object]:
        """仅注册USER可分页列出自有会话。"""
        if principal.principal_type is not PrincipalType.USER:
            raise DomainError("permission_denied")
        items, next_cursor = self._reads.list_sessions(_owner(principal), cursor, limit)
        return {"items": items, "next_cursor": next_cursor}

    def get_session(self, principal: UsagePrincipal, session_id: str) -> Mapping[str, object]:
        """按可信所有者读取会话详情。"""
        result = self._reads.get_session_detail(session_id, _owner(principal))
        if result is None:
            raise DomainError("not_found")
        return result

    def rename_session(
        self,
        principal: UsagePrincipal,
        session_id: str,
        title: str,
        expected_revision: int,
    ) -> Mapping[str, object]:
        """注册USER按revision重命名自有会话。"""
        result = self._session_service().rename(
            session_id, _owner(principal), title, expected_revision
        )
        return {"id": result.id, "title": result.title, "revision": result.revision}

    def delete_session(
        self, principal: UsagePrincipal, session_id: str, expected_revision: int
    ) -> None:
        """注册USER按revision软删自有会话。"""
        self._session_service().soft_delete(session_id, _owner(principal), expected_revision)

    def list_messages(
        self,
        principal: UsagePrincipal,
        session_id: str,
        before: str | None,
        limit: int,
    ) -> Mapping[str, object]:
        """按会话根所有权分页读取消息。"""
        items, next_cursor = self._reads.list_messages(session_id, _owner(principal), before, limit)
        return {"items": items, "next_cursor": next_cursor}

    def recommend_trends(
        self,
        principal: UsagePrincipal,
        session_id: str,
        user_direction: str,
        category_id: str | None,
        editor_version_id: str | None,
    ) -> Mapping[str, object]:
        """调用卡11同步热点服务并逐字段投影。"""
        creative = self._creative_service()
        # 为什么补script_id：卡12建会话时用随机ID建INITIAL文档，而卡11的
        # recommend_trends在缺省script_id时按会话派生ID查找；不传真实ID会让
        # 服务层找不到文档并最终抛 analysis_persistence_failed（trends恒不可用）。
        detail = self.get_session(principal, session_id)
        script = detail.get("script")
        if not isinstance(script, Mapping):
            raise DomainError("not_found")
        result = creative.recommend_trends(
            TrendRecommendationCommand(
                session_id=session_id,
                script_id=str(script["id"]),
                owner=_owner(principal),
                principal=principal,
                user_direction=user_direction,
                editor_version_id=editor_version_id,
                category_ids=() if category_id is None else (category_id,),
                now=self._clock.now(),
            )
        )
        return {
            "session_id": result.session_id,
            "window_start": result.window_start,
            "window_end": result.window_end,
            "candidates": tuple(item.model_dump(mode="json") for item in result.candidates),
            "assistant_text": result.assistant_text,
            "proposal": self._proposal(result.proposal),
            "replayed": result.replayed,
        }

    def confirm_direction(
        self,
        principal: UsagePrincipal,
        session_id: str,
        proposal_id: str,
        expected_version_id: str,
        category_id: str,
        user_direction: str,
    ) -> Mapping[str, object]:
        """用服务端会话revision构造卡11方向确认命令。"""
        detail = self.get_session(principal, session_id)
        script = detail.get("script")
        if not isinstance(script, Mapping):
            raise DomainError("not_found")
        result = self._creative_service().confirm_direction(
            ConfirmDirectionCommand(
                session_id=session_id,
                script_id=str(script["id"]),
                owner=_owner(principal),
                proposal_id=proposal_id,
                expected_version_id=expected_version_id,
                category_id=category_id,
                category_name=category_id,
                user_direction=user_direction,
                evidence_case_ids=(),
                trend_input_hash=proposal_id,
                confirmed_at=self._clock.now(),
                expected_revision=int(detail["revision"]),
            )
        )
        return result.model_dump(mode="json")

    def creative_turn(
        self,
        principal: UsagePrincipal,
        session_id: str,
        script_id: str,
        message: str,
        editor_version_id: str,
        scoring_run_id: str,
    ) -> Mapping[str, object]:
        """调用卡11同步共创并投影冻结字段。"""
        result = self._creative_service().coauthor(
            CreativeTurnCommand(
                session_id=session_id,
                script_id=script_id,
                owner=_owner(principal),
                principal=principal,
                message=message,
                editor_version_id=editor_version_id,
                scoring_run_id=scoring_run_id,
            )
        )
        return {
            "message_id": result.assistant_message_id,
            "assistant_text": result.assistant_text,
            "detected_user_edits": result.detected_user_edits.model_dump(mode="json"),
            "selected_psychology": tuple(
                item.model_dump(mode="json") for item in result.selected_psychology
            ),
            "proposal": self._proposal(result.proposal),
            "evidence_case_ids": result.evidence_case_ids,
            "replayed": result.replayed,
        }

    def save_draft(
        self,
        principal: UsagePrincipal,
        script_id: str,
        expected_version_id: str,
        content: str,
    ) -> Mapping[str, object]:
        """调用卡05追加USER_EDIT版本并投影两个diff。"""
        result = self._session_service().append_user_edit(
            script_id,
            _owner(principal),
            expected_version_id,
            secrets.token_hex(16),
            content,
            self._clock.now(),
        )
        return {
            "version_id": result.version.id,
            "origin": result.version.origin.value,
            "diff_from_previous": result.version.unified_diff,
            "diff_from_last_ai": result.version.unified_diff,
            "last_ai_version_id": result.document.last_ai_version_id,
        }

    def list_script_versions(
        self, principal: UsagePrincipal, script_id: str
    ) -> Mapping[str, object]:
        """读取自有剧本版本的hash与时间，不回显正文。"""
        items = self._session_service().list_versions(script_id, _owner(principal))
        return {
            "items": tuple(
                {
                    "version_id": item.id,
                    "origin": item.origin.value,
                    "content_hash": item.content_hash,
                    "created_at": item.created_at,
                }
                for item in items
            )
        }

    def list_proposals(self, principal: UsagePrincipal, script_id: str) -> Mapping[str, object]:
        """读取自有剧本提案的完整允许正文。"""
        items = self._session_service().list_proposals(script_id, _owner(principal))
        return {"items": tuple(self._proposal(item) for item in items)}

    def decide_proposal(
        self,
        principal: UsagePrincipal,
        script_id: str,
        proposal_id: str,
        decision: str,
        expected_version_id: str,
    ) -> Mapping[str, object]:
        """调用卡05终决并确保路径script_id与提案归属一致。"""
        owner = _owner(principal)
        session_service = self._session_service()
        # 终决服务会写提案、版本和审计，路径归属必须在调用前确认，避免404请求留下副作用。
        if proposal_id not in {
            item.id for item in session_service.list_proposals(script_id, owner)
        }:
            raise DomainError("not_found")
        target = (
            ProposalTerminalDecision.ACCEPTED
            if decision == "ACCEPT"
            else ProposalTerminalDecision.REJECTED
        )
        new_version_id = (
            secrets.token_hex(16) if target is ProposalTerminalDecision.ACCEPTED else None
        )
        result = session_service.decide_proposal(
            proposal_id,
            owner,
            target,
            expected_version_id,
            new_version_id,
            self._clock.now(),
        )
        return {
            "proposal_id": result.proposal.id,
            "status": result.proposal.decision.value,
            "current_version_id": result.document.current_version_id,
            "last_ai_version_id": result.document.last_ai_version_id,
        }

    def _accept_job(
        self,
        job_type: str,
        step_name: str,
        idempotency_key: str,
        payload: Mapping[str, object],
        *,
        conflict_code: str = "immutable_history",
    ) -> Mapping[str, object]:
        """统一构造四类202响应，QUEUED只在此处成为字面量。"""
        persisted, replayed = self._reads.accept_job(
            job_type=job_type,
            idempotency_key=idempotency_key,
            payload_hash=_canonical_hash(payload),
            payload=payload if job_type in {"COLLECTION", "DAILY_COLLECTION"} else None,
            scheduled_for=self._clock.now(),
            step_name=step_name,
            conflict_code=conflict_code,
        )
        return {
            "job_id": persisted["job_id"],
            "status": "QUEUED",
            "replayed": replayed,
            "accepted_at": persisted["accepted_at"],
        }

    def _session_service(self) -> SessionService:
        """返回已装配会话服务，缺失时用既有配置错误拒绝。"""
        if self._sessions is None:
            raise DomainError("invalid_config_value")
        return self._sessions

    def _creative_service(self) -> CreativeService:
        """返回已装配共创服务，缺失时禁止伪造成功。"""
        if self._creative is None:
            raise DomainError("analysis_generation_failed")
        return self._creative

    def _admin_user_service(self) -> AdminUserService:
        """返回已装配管理员服务，缺失时拒绝伪造成功。"""
        if self._admin_users is None:
            raise DomainError("auth_configuration_invalid")
        return self._admin_users

    @staticmethod
    def _user(identity: Any) -> Mapping[str, object]:
        """逐字段投影UserIdentity。"""
        return {
            "id": identity.id,
            "email": identity.normalized_email,
            "role": identity.role.value,
        }

    @staticmethod
    def _managed_user(user: ManagedUser) -> Mapping[str, object]:
        """把领域用户逐字段映射为HTTP允许的五个公开字段。"""
        return {
            "id": user.id,
            "email": user.normalized_email,
            "role": user.role.value,
            "status": user.status.value,
            "created_at": user.created_at,
        }

    @staticmethod
    def _case_mutation(result: Any) -> Mapping[str, object]:
        """逐字段投影案例状态；真实变更按卡08语义使分析过期。"""
        return {
            "id": result.id,
            "revision": result.revision,
            "visible": result.visible,
            "deleted_at": result.deleted_at,
            "analysis_stale": True,
        }

    @staticmethod
    def _proposal(result: Any) -> Mapping[str, object]:
        """逐字段投影自有提案，路径授权由服务/仓储先完成。"""
        return {
            "proposal_id": result.id,
            "based_on_version_id": result.based_on_version_id,
            "status": result.decision.value,
            "content": result.content,
            "diff": result.unified_diff,
            "created_at": result.created_at,
        }
