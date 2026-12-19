"""卡12冻结路由：只做HTTP解析、Cookie处理和应用门面调用。"""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Body, Cookie, Depends, Header, Query, Request, Response, status
from pydantic import ValidationError

from app.api.dependencies import (
    current_principal,
    current_user,
    get_facade,
    require_admin,
    require_csrf,
)
from app.api.schemas import (
    AcceptedJobResponse,
    AnalysisRequest,
    AuthResponse,
    CandidatePage,
    CandidateReviewsRequest,
    CandidateReviewsResponse,
    CaseDeleteRequest,
    CaseDetail,
    CaseMutation,
    CasePage,
    CasePatchRequest,
    CaseRestoreRequest,
    CaseVisibilityRequest,
    CollectionRequest,
    ConfirmDirectionRequest,
    ConfirmedDirectionResponse,
    CreativeMessageRequest,
    CreativeTurn,
    CredentialsRequest,
    CurrentUserResponse,
    DailyCollectionRequest,
    DraftRequest,
    DuplicatePage,
    GuestBootstrapResponse,
    GuestQuotaResponse,
    JobInputPage,
    JobView,
    ManagedUserResponse,
    MessagePage,
    PasswordChangeRequest,
    ProposalDecisionRequest,
    ProposalDecisionResponse,
    ProposalPage,
    ScriptMutation,
    ScriptVersionPage,
    SessionCreated,
    SessionCreateRequest,
    SessionDeleteRequest,
    SessionDetail,
    SessionMutation,
    SessionPage,
    SessionRenameRequest,
    TrendRecommendationResponse,
    TrendRequest,
    UsageResponse,
    UserPageResponse,
    UserPatchRequest,
    WeeklyLexiconRequest,
)
from app.domain.entities import DomainError, Role, UsagePrincipal, UserListQuery, UserStatus
from app.services.auth import AuthRateLimiter

router = APIRouter(prefix="/api/v1")

Facade = Annotated[Any, Depends(get_facade)]
Principal = Annotated[UsagePrincipal, Depends(current_principal)]
UserPrincipal = Annotated[UsagePrincipal, Depends(current_user)]
AdminPrincipal = Annotated[UsagePrincipal, Depends(require_admin)]
Csrf = Annotated[None, Depends(require_csrf)]


def _client_ip(request: Request) -> str:
    """只读取ASGI已解析的直连地址，绝不信任原始X-Forwarded-For。"""
    return request.client.host if request.client is not None else ""


def _auth_rate_limiter(request: Request) -> AuthRateLimiter:
    """取得当前应用独享的认证限速器。"""
    return request.app.state.auth_rate_limiter


def _registration_rate_limit(request: Request) -> None:
    """在请求字段校验前记录注册IP窗口，使失败请求同样计数。"""
    _auth_rate_limiter(request).check_registration(_client_ip(request))


def _set_csrf_cookie(response: Response, secure: bool) -> None:
    """签发可由前端读取的host-only双提交会话Cookie。"""
    csrf_token = secrets.token_urlsafe(32)
    response.set_cookie(
        "csrf_token",
        csrf_token,
        secure=secure,
        httponly=False,
        samesite="lax",
        path="/",
    )


def _set_user_cookies(response: Response, token: str, *, secure: bool) -> None:
    """按运行时Secure策略签发访问Cookie与双提交Cookie。"""
    response.set_cookie(
        "access_token",
        token,
        secure=secure,
        httponly=True,
        samesite="lax",
        path="/",
    )
    _set_csrf_cookie(response, secure)


def _set_guest_cookies(
    response: Response,
    raw_device_id: str,
    guest_token: str,
    *,
    secure: bool,
) -> None:
    """按运行时Secure策略签发游客凭证与双提交Cookie。"""
    for name, value in (
        ("guest_device_id", raw_device_id),
        ("guest_token", guest_token),
    ):
        response.set_cookie(
            name,
            value,
            secure=secure,
            httponly=True,
            samesite="lax",
            path="/",
        )
    _set_csrf_cookie(response, secure)


def _cookie_secure(request: Request) -> bool:
    """读取当前应用实例的Cookie Secure策略，避免环境间隐式降级。"""
    return request.app.state.api_runtime.cookie_secure


@router.post(
    "/auth/register",
    status_code=201,
    response_model=AuthResponse,
    dependencies=[Depends(_registration_rate_limit)],
)
def register(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    facade: Facade,
) -> AuthResponse:
    """注册USER并用Secure Cookie签发访问凭证。"""
    user, token = facade.register(payload.email, payload.password)
    _set_user_cookies(response, token, secure=_cookie_secure(request))
    return AuthResponse(user=user)


@router.post("/auth/login", response_model=AuthResponse)
def login(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    facade: Facade,
) -> AuthResponse:
    """验证USER并用Secure Cookie签发访问凭证。"""
    limiter = _auth_rate_limiter(request)
    client_ip = _client_ip(request)
    limiter.begin_login(payload.email, client_ip)
    try:
        user, token = facade.login(payload.email, payload.password)
    except DomainError as error:
        limiter.login_failed(payload.email, client_ip, error.code)
        raise
    except Exception:
        limiter.login_aborted(payload.email, client_ip)
        raise
    limiter.login_succeeded(payload.email, client_ip)
    _set_user_cookies(response, token, secure=_cookie_secure(request))
    return AuthResponse(user=user)


@router.get("/auth/me", response_model=CurrentUserResponse)
def auth_me(
    request: Request,
    response: Response,
    facade: Facade,
    principal: Principal,
    access_token: str | None = Cookie(default=None),
) -> CurrentUserResponse:
    """返回实时认证USER；先认证Cookie主体，再由门面验证注册用户凭证。"""
    del principal
    current = CurrentUserResponse(**facade.current_user(access_token))
    if request.cookies.get("csrf_token") is None:
        _set_csrf_cookie(response, _cookie_secure(request))
    return current


@router.post("/auth/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    facade: Facade,
    principal: UserPrincipal,
    csrf: Csrf,
) -> Response:
    """撤销USER旧令牌并清除身份与CSRF Cookie。"""
    del csrf
    facade.logout(principal)
    for name in ("access_token", "csrf_token"):
        response.delete_cookie(
            name,
            path="/",
            secure=_cookie_secure(request),
            httponly=name == "access_token",
        )
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/auth/password", status_code=204)
def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    response: Response,
    facade: Facade,
    csrf: Csrf,
    principal: UserPrincipal,
) -> Response:
    """校验旧密码后原子换密，重签当前访问Cookie并轮换CSRF Cookie。"""
    # 为什么：csrf必须排在principal之前，使Origin/CSRF失败在任何身份解析、
    # Argon2id或数据库调用前固定返回403。
    del csrf
    token = facade.change_password(
        principal,
        payload.current_password,
        payload.new_password,
        _auth_rate_limiter(request),
    )
    _set_user_cookies(response, token, secure=_cookie_secure(request))
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.post("/guest/bootstrap", status_code=201, response_model=GuestBootstrapResponse)
def guest_bootstrap(request: Request, response: Response, facade: Facade) -> GuestBootstrapResponse:
    """建立游客设备，凭证只进入Secure Cookie。"""
    quota, raw_device_id, guest_token = facade.bootstrap_guest()
    _set_guest_cookies(
        response,
        raw_device_id,
        guest_token,
        secure=_cookie_secure(request),
    )
    return GuestBootstrapResponse(
        guest_id=quota["guest_id"],
        limit=quota["limit"],
        used=quota["used"],
        reserved=quota["reserved"],
        remaining=quota["remaining"],
    )


@router.get("/guest/quota", response_model=GuestQuotaResponse)
def guest_quota(
    request: Request,
    response: Response,
    facade: Facade,
    principal: Principal,
) -> GuestQuotaResponse:
    """读取可信游客服务端额度。"""
    quota = GuestQuotaResponse(**facade.guest_quota(principal))
    if request.cookies.get("csrf_token") is None:
        _set_csrf_cookie(response, _cookie_secure(request))
    return quota


@router.get("/usage/me", response_model=UsageResponse)
def usage_me(facade: Facade, principal: Principal) -> UsageResponse:
    """读取当前可信主体聚合用量。"""
    return UsageResponse(**facade.usage(principal))


def _user_list_query(
    cursor: str | None,
    limit: str,
    role: str | None,
    user_status: str | None,
) -> UserListQuery:
    """把宽松HTTP文本收紧为领域查询并统一映射请求错误。"""
    try:
        return UserListQuery(
            cursor=cursor,
            limit=int(limit),
            role=None if role is None else Role(role),
            status=None if user_status is None else UserStatus(user_status),
        )
    except (TypeError, ValueError, ValidationError):
        raise DomainError("invalid_auth_request") from None


@router.get("/users", response_model=UserPageResponse)
def users(
    facade: Facade,
    principal: AdminPrincipal,
    cursor: str | None = Query(default=None),
    limit: str = Query(default="20"),
    role: str | None = Query(default=None),
    user_status: str | None = Query(default=None, alias="status"),
) -> UserPageResponse:
    """仅ADMIN按稳定游标、角色和状态查看脱敏用户。"""
    query = _user_list_query(cursor, limit, role, user_status)
    return UserPageResponse(**facade.list_users(principal, query))


@router.patch("/users/{user_id}", response_model=ManagedUserResponse)
def patch_user(
    user_id: str,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
    payload: Annotated[dict[str, Any], Body()],
) -> ManagedUserResponse:
    """仅ADMIN在Origin/CSRF通过后以单字段CAS修改其他用户。"""
    del csrf
    try:
        command = UserPatchRequest.model_validate(payload)
    except ValidationError:
        raise DomainError("invalid_auth_request") from None
    expected_role = Role(command.expected_role)
    expected_status = UserStatus(command.expected_status)
    if command.role is not None:
        result = facade.set_user_role(
            principal,
            user_id,
            expected_role,
            expected_status,
            Role(command.role),
        )
    else:
        result = facade.set_user_status(
            principal,
            user_id,
            expected_role,
            expected_status,
            UserStatus(command.status),
        )
    return ManagedUserResponse(**result)


@router.post("/collections", status_code=202, response_model=AcceptedJobResponse)
def collections(
    payload: CollectionRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AcceptedJobResponse:
    """受理链接或关键词采集任务。"""
    del csrf
    return AcceptedJobResponse(
        **facade.accept_collection(principal, payload.model_dump(mode="json"), idempotency_key)
    )


@router.post("/jobs/daily-collection", status_code=202, response_model=AcceptedJobResponse)
def daily_collection(
    payload: DailyCollectionRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AcceptedJobResponse:
    """受理人工每日采集任务。"""
    del csrf
    return AcceptedJobResponse(
        **facade.accept_daily_collection(
            principal, payload.model_dump(mode="json"), idempotency_key
        )
    )


@router.post("/jobs/weekly-lexicon", status_code=202, response_model=AcceptedJobResponse)
def weekly_lexicon(
    payload: WeeklyLexiconRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AcceptedJobResponse:
    """受理整七天词库任务。"""
    del csrf
    return AcceptedJobResponse(
        **facade.accept_weekly_lexicon(principal, payload.model_dump(), idempotency_key)
    )


@router.get("/jobs/{job_id}", response_model=JobView)
def job_detail(job_id: str, facade: Facade, principal: AdminPrincipal) -> JobView:
    """读取任务权威持久态与脱敏步骤。"""
    return JobView(**facade.get_job(principal, job_id))


@router.get("/jobs/{job_id}/inputs", response_model=JobInputPage)
def job_inputs(
    job_id: str,
    facade: Facade,
    principal: AdminPrincipal,
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> JobInputPage:
    """ADMIN分页读取周任务安全输入。"""
    return JobInputPage(**facade.list_job_inputs(principal, job_id, cursor, limit))


@router.get("/lexicon/candidates", response_model=CandidatePage)
def candidates(
    facade: Facade,
    principal: AdminPrincipal,
    status_value: str = Query(default="PENDING", alias="status"),
    cursor: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> CandidatePage:
    """ADMIN分页读取候选审核清单。"""
    return CandidatePage(**facade.list_candidates(principal, status_value, cursor, limit))


@router.post("/lexicon/candidates/reviews", response_model=CandidateReviewsResponse)
def review_candidates(
    payload: CandidateReviewsRequest,
    request: Request,
    facade: Facade,
) -> CandidateReviewsResponse:
    """以可信ADMIN用户ID逐候选短事务终决。"""
    # 为什么：审核body中的身份注入必须先被Pydantic拒绝；若把认证/CSRF写成
    # Depends，FastAPI会先执行依赖并可能把非法body误报成401/403。
    origin = request.headers.get("origin")
    csrf_header = request.headers.get("x-csrf-token")
    csrf_cookie = request.cookies.get("csrf_token")
    runtime = request.app.state.api_runtime
    if origin is None or origin not in runtime.allowed_origins:
        raise DomainError("permission_denied")
    if (
        csrf_header is None
        or csrf_cookie is None
        or not secrets.compare_digest(csrf_header, csrf_cookie)
    ):
        raise DomainError("permission_denied")
    principal = facade.authenticate(
        request.cookies.get("access_token"),
        request.cookies.get("guest_device_id"),
        request.cookies.get("guest_token"),
    )
    facade.require_admin(principal)
    return CandidateReviewsResponse(
        **facade.review_candidates(principal, tuple(item.model_dump() for item in payload.reviews))
    )


@router.get("/cases", response_model=CasePage)
def cases(
    facade: Facade,
    principal: UserPrincipal,
    q: str | None = None,
    platform: str | None = None,
    visible: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> CasePage:
    """USER读取可见案例，ADMIN可查询隐藏案例。"""
    return CasePage(
        **facade.list_cases(
            principal,
            search_text=q,
            platform=platform,
            visible=visible,
            cursor=cursor,
            limit=limit,
        )
    )


@router.get("/cases/{case_id}", response_model=CaseDetail)
def case_detail(case_id: str, facade: Facade, principal: UserPrincipal) -> CaseDetail:
    """按角色返回无外部原文的案例详情。"""
    return CaseDetail(**facade.get_case(principal, case_id))


@router.patch("/cases/{case_id}", response_model=CaseMutation)
def patch_case(
    case_id: str,
    payload: CasePatchRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
) -> CaseMutation:
    """ADMIN按revision修订案例。"""
    del csrf
    return CaseMutation(
        **facade.revise_case(
            principal,
            case_id,
            payload.expected_revision,
            payload.fields.model_dump(exclude_unset=True),
            payload.reason,
        )
    )


@router.post("/cases/{case_id}/analyses", status_code=202, response_model=AcceptedJobResponse)
def analyze_case(
    case_id: str,
    payload: AnalysisRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> AcceptedJobResponse:
    """受理案例重新分析任务。"""
    del csrf
    return AcceptedJobResponse(
        **facade.accept_case_analysis(
            principal, case_id, payload.expected_revision, idempotency_key
        )
    )


@router.patch("/cases/{case_id}/visibility", response_model=CaseMutation)
def case_visibility(
    case_id: str,
    payload: CaseVisibilityRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
) -> CaseMutation:
    """ADMIN隐藏或恢复案例可见性。"""
    del csrf
    return CaseMutation(
        **facade.set_case_visibility(
            principal,
            case_id,
            payload.expected_revision,
            payload.visible,
            payload.reason,
        )
    )


@router.delete("/cases/{case_id}", response_model=CaseMutation)
def delete_case(
    case_id: str,
    payload: CaseDeleteRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
) -> CaseMutation:
    """ADMIN软删除案例。"""
    del csrf
    return CaseMutation(
        **facade.delete_case(principal, case_id, payload.expected_revision, payload.reason)
    )


@router.post("/cases/{case_id}/restore", response_model=CaseMutation)
def restore_case(
    case_id: str,
    payload: CaseRestoreRequest,
    facade: Facade,
    principal: AdminPrincipal,
    csrf: Csrf,
) -> CaseMutation:
    """ADMIN恢复软删案例。"""
    del csrf
    return CaseMutation(**facade.restore_case(principal, case_id, payload.expected_revision))


@router.get("/cases/{case_id}/duplicates", response_model=DuplicatePage)
def case_duplicates(case_id: str, facade: Facade, principal: AdminPrincipal) -> DuplicatePage:
    """ADMIN读取已记录重复关系。"""
    return DuplicatePage(**facade.case_duplicates(principal, case_id))


@router.post("/sessions", status_code=201, response_model=SessionCreated)
def create_session(
    payload: SessionCreateRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> SessionCreated:
    """USER或GUEST创建自有会话。"""
    del csrf
    return SessionCreated(**facade.create_session(principal, payload.title))


@router.get("/sessions", response_model=SessionPage)
def list_sessions(
    facade: Facade,
    principal: UserPrincipal,
    cursor: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
) -> SessionPage:
    """注册USER分页列出自有会话。"""
    return SessionPage(**facade.list_sessions(principal, cursor, limit))


@router.get("/sessions/{session_id}", response_model=SessionDetail)
def session_detail(session_id: str, facade: Facade, principal: Principal) -> SessionDetail:
    """USER或GUEST按所有权读取会话。"""
    return SessionDetail(**facade.get_session(principal, session_id))


@router.patch("/sessions/{session_id}", response_model=SessionMutation)
def rename_session(
    session_id: str,
    payload: SessionRenameRequest,
    facade: Facade,
    principal: UserPrincipal,
    csrf: Csrf,
) -> SessionMutation:
    """注册USER按revision重命名自有会话。"""
    del csrf
    return SessionMutation(
        **facade.rename_session(principal, session_id, payload.title, payload.expected_revision)
    )


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(
    session_id: str,
    payload: SessionDeleteRequest,
    facade: Facade,
    principal: UserPrincipal,
    csrf: Csrf,
) -> Response:
    """注册USER按revision软删自有会话。"""
    del csrf
    facade.delete_session(principal, session_id, payload.expected_revision)
    return Response(status_code=204)


@router.get("/sessions/{session_id}/messages", response_model=MessagePage)
def session_messages(
    session_id: str,
    facade: Facade,
    principal: Principal,
    before: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> MessagePage:
    """按会话所有权分页读取消息。"""
    return MessagePage(**facade.list_messages(principal, session_id, before, limit))


@router.post("/sessions/{session_id}/trends", response_model=TrendRecommendationResponse)
def session_trends(
    session_id: str,
    payload: TrendRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> TrendRecommendationResponse:
    """同步生成热点方向建议，不提供SSE。"""
    del csrf
    return TrendRecommendationResponse(
        **facade.recommend_trends(
            principal,
            session_id,
            payload.user_direction,
            payload.category_id,
            payload.editor_version_id,
        )
    )


@router.post("/sessions/{session_id}/direction/confirm", response_model=ConfirmedDirectionResponse)
def confirm_direction(
    session_id: str,
    payload: ConfirmDirectionRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> ConfirmedDirectionResponse:
    """确认自有会话方向。"""
    del csrf
    return ConfirmedDirectionResponse(
        **facade.confirm_direction(
            principal,
            session_id,
            payload.proposal_id,
            payload.expected_version_id,
            payload.category_id,
            payload.user_direction,
        )
    )


@router.post("/sessions/{session_id}/messages", response_model=CreativeTurn)
def creative_message(
    session_id: str,
    payload: CreativeMessageRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> CreativeTurn:
    """同步完成一轮共创JSON响应。"""
    del csrf
    return CreativeTurn(
        **facade.creative_turn(
            principal,
            session_id,
            payload.script_id,
            payload.message,
            payload.editor_version_id,
            payload.scoring_run_id,
        )
    )


@router.put("/scripts/{script_id}/draft", response_model=ScriptMutation)
def save_draft(
    script_id: str,
    payload: DraftRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> ScriptMutation:
    """保存用户完整草稿并返回服务端diff。"""
    del csrf
    return ScriptMutation(
        **facade.save_draft(principal, script_id, payload.expected_version_id, payload.content)
    )


@router.get("/scripts/{script_id}/versions", response_model=ScriptVersionPage)
def script_versions(script_id: str, facade: Facade, principal: Principal) -> ScriptVersionPage:
    """读取自有剧本版本元数据。"""
    return ScriptVersionPage(**facade.list_script_versions(principal, script_id))


@router.get("/scripts/{script_id}/proposals", response_model=ProposalPage)
def script_proposals(script_id: str, facade: Facade, principal: Principal) -> ProposalPage:
    """读取自有剧本提案。"""
    return ProposalPage(**facade.list_proposals(principal, script_id))


@router.post(
    "/scripts/{script_id}/proposals/{proposal_id}/decision",
    response_model=ProposalDecisionResponse,
)
def proposal_decision(
    script_id: str,
    proposal_id: str,
    payload: ProposalDecisionRequest,
    facade: Facade,
    principal: Principal,
    csrf: Csrf,
) -> ProposalDecisionResponse:
    """采纳或拒绝自有提案。"""
    del csrf
    return ProposalDecisionResponse(
        **facade.decide_proposal(
            principal,
            script_id,
            proposal_id,
            payload.decision,
            payload.expected_version_id,
        )
    )
