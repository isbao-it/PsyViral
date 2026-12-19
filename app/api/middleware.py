"""HTTP入口纯ASGI请求体上限，不解析载荷或调用业务能力。"""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import error_payload

# 卡12e冻结全局64 KiB；改大将扩大Pydantic与认证哈希前的资源攻击面。
MAX_REQUEST_BODY_BYTES = 65_536


class RequestBodyLimitMiddleware:
    """以Content-Length预检和分块累计限制全部HTTP请求体。"""

    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        """保存下游ASGI应用和批准的原始字节上限。

        Args:
            app: 仅在请求体未超限时调用的下游应用。
            max_body_bytes: 最大原始请求体字节数，默认65,536。
        """
        self._app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """预读有限HTTP正文；合法时原样重放，首次超限立即413。

        Args:
            scope: 当前ASGI连接元数据。
            receive: 上游消息读取函数。
            send: 下游响应发送函数。
        """
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        content_length = self._content_length(scope)
        if content_length is not None and content_length > self._max_body_bytes:
            await self._reject(scope, receive, send)
            return

        messages: list[Message] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                messages.append(message)
                break
            total += len(message.get("body", b""))
            if total > self._max_body_bytes:
                await self._reject(scope, receive, send)
                return
            messages.append(message)
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            """按原顺序把已验证消息交给Starlette，不改变正文内容。"""
            if messages:
                return messages.pop(0)
            return {"type": "http.request", "body": b"", "more_body": False}

        await self._app(scope, replay, send)

    @staticmethod
    def _content_length(scope: Scope) -> int | None:
        """只接受非负十进制Content-Length；非法值退回流式累计。"""
        for name, value in scope.get("headers", []):
            if name.lower() != b"content-length":
                continue
            try:
                parsed = int(value.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                return None
            return parsed if parsed >= 0 else None
        return None

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        """返回固定413信封；不解析JSON、不访问DB且不带Retry-After。"""
        response = JSONResponse(
            status_code=413,
            content=error_payload("payload_too_large", message="请求体过大"),
        )
        await response(scope, receive, send)
