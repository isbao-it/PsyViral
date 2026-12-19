"""卡12e纯ASGI请求体字节上限。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.api.middleware import MAX_REQUEST_BODY_BYTES, RequestBodyLimitMiddleware


async def _invoke(
    chunks: list[bytes], *, content_length: int | None, method: str = "POST"
) -> tuple[int, dict[str, object], list[bytes], int]:
    """直接调用ASGI中间件，返回状态、JSON、下游正文与调用数。"""
    received: list[bytes] = []
    calls = 0

    async def downstream(scope, receive, send) -> None:
        nonlocal calls
        del scope
        calls += 1
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            received.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    messages = [
        {
            "type": "http.request",
            "body": chunk,
            "more_body": index < len(chunks) - 1,
        }
        for index, chunk in enumerate(chunks)
    ]

    async def receive():
        return messages.pop(0)

    sent: list[dict[str, object]] = []

    async def send(message) -> None:
        sent.append(message)

    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("ascii")))
    scope = {
        "type": "http",
        "method": method,
        "path": "/probe",
        "headers": headers,
    }
    await RequestBodyLimitMiddleware(downstream)(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message["type"] == "http.response.body"
    )
    payload = json.loads(body) if body else {}
    return int(start["status"]), payload, received, calls


@pytest.mark.parametrize("method", ["POST", "GET"])
def test_exact_limit_is_replayed_for_every_http_method(method: str) -> None:
    """恰好65,536字节完整重放，GET带body同样受控。"""
    body = b"x" * MAX_REQUEST_BODY_BYTES
    status, payload, received, calls = asyncio.run(
        _invoke([body[:100], body[100:]], content_length=MAX_REQUEST_BODY_BYTES, method=method)
    )
    assert (status, payload, calls) == (204, {}, 1)
    assert b"".join(received) == body


@pytest.mark.parametrize("content_length", [None, 1])
def test_missing_or_false_small_length_cannot_bypass_stream_limit(
    content_length: int | None,
) -> None:
    """无头或虚假偏小头在分块累计首次超限时阻断下游。"""
    status, payload, received, calls = asyncio.run(
        _invoke(
            [b"x" * 32768, b"y" * 32769],
            content_length=content_length,
        )
    )
    assert status == 413
    assert payload == {
        "error": {"code": "payload_too_large", "message": "请求体过大", "details": {}}
    }
    assert received == []
    assert calls == 0


def test_large_content_length_is_rejected_without_reading_or_downstream() -> None:
    """合法Content-Length超过上限时立即413且不消费正文。"""
    status, payload, received, calls = asyncio.run(
        _invoke([b"not-read"], content_length=MAX_REQUEST_BODY_BYTES + 1)
    )
    assert status == 413
    assert payload["error"]["code"] == "payload_too_large"
    assert received == []
    assert calls == 0
