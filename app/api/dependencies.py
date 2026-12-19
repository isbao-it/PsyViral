"""卡12 Cookie可信主体、ADMIN与Origin/CSRF依赖。"""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import Cookie, Depends, Header, Request

from app.application.api import ApiRuntime
from app.domain.entities import DomainError, PrincipalType, UsagePrincipal


def get_runtime(request: Request) -> ApiRuntime:
    """返回当前应用工厂私有运行时，两个app不会共享覆盖状态。"""
    return request.app.state.api_runtime


def get_facade(request: Request) -> Any:
    """返回路由唯一可调用的应用门面。"""
    return get_runtime(request).facade


def current_principal(
    request: Request,
    access_token: str | None = Cookie(default=None),
    guest_device_id: str | None = Cookie(default=None),
    guest_token: str | None = Cookie(default=None),
) -> UsagePrincipal:
    """只把三类Cookie交给门面认证，永不读取body/query身份。"""
    return get_facade(request).authenticate(access_token, guest_device_id, guest_token)


def current_user(
    principal: Annotated[UsagePrincipal, Depends(current_principal)],
) -> UsagePrincipal:
    """要求当前主体为注册用户，游客不能读取用户接口。"""
    if principal.principal_type is not PrincipalType.USER:
        raise DomainError("permission_denied")
    return principal


def require_admin(
    request: Request,
    principal: Annotated[UsagePrincipal, Depends(current_principal)],
) -> UsagePrincipal:
    """调用门面实时回库复核ADMIN角色。"""
    get_facade(request).require_admin(principal)
    return principal


def require_csrf(
    request: Request,
    origin: str | None = Header(default=None),
    csrf_header: str | None = Header(default=None, alias="X-CSRF-Token"),
    csrf_cookie: str | None = Cookie(default=None, alias="csrf_token"),
) -> None:
    """写请求要求同源Origin及固定时间比较的double-submit token。"""
    runtime = get_runtime(request)
    if origin is None or origin not in runtime.allowed_origins:
        raise DomainError("permission_denied")
    if (
        csrf_header is None
        or csrf_cookie is None
        or not secrets.compare_digest(csrf_header, csrf_cookie)
    ):
        raise DomainError("permission_denied")
