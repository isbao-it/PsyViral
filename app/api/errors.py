"""卡12集中错误目录、请求校验与未知异常脱敏处理。"""

from __future__ import annotations

import logging
import secrets

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.domain.entities import DomainError

_LOGGER = logging.getLogger(__name__)

_STATUS_BY_CODE = {
    **dict.fromkeys(("invalid_credentials", "invalid_token", "invalid_device_credential"), 401),
    **dict.fromkeys(("permission_denied", "principal_mismatch"), 403),
    **dict.fromkeys(("not_found", "session_not_found", "content_category_not_found"), 404),
    **dict.fromkeys(
        (
            "revision_conflict",
            "session_revision_conflict",
            "script_version_conflict",
            "proposal_version_conflict",
            "scoring_run_conflict",
            "analysis_idempotency_conflict",
            "statistics_publish_conflict",
            "duplicate_case",
            "duplicate_review",
            "immutable_history",
            "lease_conflict",
            "candidate_not_reviewable",
            "invalid_case_state",
            "invalid_proposal_transition",
            "invalid_usage_transition",
            "deleted_case_must_be_hidden",
            "active_term_requires_approval",
            "script_already_exists",
            "published_statistics_not_found",
            "email_already_registered",
        ),
        409,
    ),
    **dict.fromkeys(
        (
            "invalid_email",
            "invalid_session_title",
            "invalid_case_patch",
            "invalid_analysis_payload",
            "invalid_analysis_evidence",
            "inactive_analysis_term",
            "inactive_content_category",
            "invalid_analysis_idempotency_key",
            "invalid_collection_config",
            "invalid_subtitle_payload",
            "invalid_external_content",
            "datetime_must_be_utc",
            "invalid_score_value",
            "invalid_scoring_config",
            "empty_scoring_content",
            "invalid_week_window",
            "invalid_usage_input",
            "invalid_review_request",
            "invalid_auth_request",
            "invalid_creation_request",
        ),
        422,
    ),
    "payload_too_large": 413,
    "quota_exceeded": 429,
    "too_many_requests": 429,
    "analysis_generation_failed": 502,
    "asr_unavailable": 502,
    "quota_policy_unavailable": 503,
    "auth_backend_unavailable": 503,
    "auth_configuration_invalid": 503,
    "invalid_config_value": 503,
    "analysis_persistence_failed": 503,
    "scoring_persistence_failed": 503,
    "asr_timeout": 504,
}

_MESSAGE_BY_CODE = {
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
    "invalid_creation_request": "创作请求参数不合法，请检查必填字段、字段类型及取值",
    "analysis_generation_failed": "内容生成服务暂时不可用",
    "asr_unavailable": "语音识别暂时不可用",
    "asr_timeout": "语音识别超时",
}


def error_payload(
    code: str, *, message: str | None = None, details: dict[str, object] | None = None
) -> dict[str, object]:
    """从固定目录构造统一错误外壳，绝不使用异常原文。"""
    return {
        "error": {
            "code": code,
            "message": message or _MESSAGE_BY_CODE.get(code, "请求无法完成"),
            "details": details or {},
        }
    }


def _validation_code(request: Request) -> str:
    """按端点选择请求校验码，避免把请求结构错误误报为领域状态。"""
    path = request.url.path
    if "/auth/" in path:
        return "invalid_auth_request"
    # 为什么：完整API前缀加路径段边界可覆盖sessions/scripts族，同时避免
    # sessions-extra、scripts-extra等相似路径误命中创作请求码。
    if path == "/api/v1/sessions" or path.startswith("/api/v1/sessions/"):
        return "invalid_creation_request"
    if path.startswith("/api/v1/scripts/"):
        return "invalid_creation_request"
    if "/cases/" in path and path.endswith("/analyses"):
        return "invalid_analysis_payload"
    if "/cases" in path:
        return "invalid_case_patch"
    if "/collections" in path:
        return "invalid_collection_config"
    if "/weekly-lexicon" in path:
        return "invalid_week_window"
    if "/candidates/reviews" in path:
        return "invalid_review_request"
    return "invalid_analysis_payload"


def install_error_handlers(app: FastAPI) -> None:
    """为应用注册领域、FastAPI校验和未知异常三个集中处理器。"""

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, error: DomainError) -> JSONResponse:
        del request
        status = _STATUS_BY_CODE.get(error.code)
        if status is None:
            request_id = secrets.token_hex(16)
            _LOGGER.error("unmapped_domain_error request_id=%s", request_id)
            return JSONResponse(
                status_code=500,
                content=error_payload(
                    "internal_error",
                    message="服务暂时不可用",
                    details={"request_id": request_id},
                ),
            )
        headers = None
        retry_after = getattr(error, "retry_after", None)
        if error.code == "too_many_requests" and isinstance(retry_after, int):
            headers = {"Retry-After": str(max(1, retry_after))}
        return JSONResponse(
            status_code=status,
            content=error_payload(error.code),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        del error
        code = _validation_code(request)
        return JSONResponse(status_code=_STATUS_BY_CODE[code], content=error_payload(code))

    @app.exception_handler(Exception)
    async def internal_error_handler(request: Request, error: Exception) -> JSONResponse:
        del request, error
        request_id = secrets.token_hex(16)
        _LOGGER.error("unhandled_api_error request_id=%s", request_id)
        return JSONResponse(
            status_code=500,
            content=error_payload(
                "internal_error",
                message="服务暂时不可用",
                details={"request_id": request_id},
            ),
        )
