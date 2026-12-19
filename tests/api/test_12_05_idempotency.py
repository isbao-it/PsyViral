"""12-05：Idempotency-Key边界与异载荷冲突。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.application.api import validate_idempotency_key
from app.domain.entities import DomainError
from app.main import create_app
from tests.api._support import ApiHarness, job_request


@pytest.mark.parametrize("value", ["a", "A" * 128, "one.two:three-four_five"])
def test_valid_idempotency_keys_are_preserved(value: str) -> None:
    """合法ASCII键保持大小写和原文。"""
    assert validate_idempotency_key(value, "invalid_collection_config") == value


@pytest.mark.parametrize("value", [None, "", "a" * 129, "has space", "中文", "line\nbreak"])
def test_invalid_idempotency_keys_use_endpoint_code(value: str | None) -> None:
    """缺失或非法键使用端点既有码且不产生别名。"""
    with pytest.raises(DomainError, match="invalid_week_window"):
        validate_idempotency_key(value, "invalid_week_window")


@pytest.mark.parametrize(
    "value",
    [
        "a",
        "A" * 128,
        "one.two:three-four_five",
        "",
        "a" * 129,
        "has space",
        "中文",
        "line\nbreak",
        " leading",
        "trailing ",
        "a\x00b",
    ],
)
def test_keys_cross_http_and_sqlite(api: ApiHarness, value: str) -> None:
    """通过原始HTTP头字节测试Unicode与控制字符，拒绝时数据库零写。"""
    path, payload, _, code = job_request(api, "collection")
    before = api.counts()
    headers = [(k.encode(), v.encode()) for k, v in api.headers.items()]
    headers.append((b"Idempotency-Key", value.encode("utf-8")))
    response = api.client.post(path, json=payload, headers=headers)
    if value in ("a", "A" * 128, "one.two:three-four_five"):
        assert response.status_code == 202, response.text
        assert api.counts()["job_runs"] == before["job_runs"] + 1
    else:
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == code
        assert api.counts() == before


@pytest.mark.parametrize("kind", ["collection", "daily", "weekly", "analysis"])
def test_missing_keys_are_exact_endpoint_errors(api: ApiHarness, kind: str) -> None:
    """四入口缺键命中冻结码且零新增任务、计量与业务记录。"""
    path, payload, _, code = job_request(api, kind)
    before = api.counts()
    response = api.client.post(path, json=payload, headers=api.headers)
    assert response.status_code == 422, response.text
    assert response.json() == {"error": {"code": code, "message": "请求无法完成", "details": {}}}
    assert api.counts() == before


@pytest.mark.parametrize("kind", ["collection", "daily", "weekly"])
def test_conflicting_payload_is_409_and_zero_write(api: ApiHarness, kind: str) -> None:
    """同自然键异载荷必须immutable_history，不覆盖原checkpoint。"""
    path, payload, key, _ = job_request(api, kind)
    headers = {**api.headers, "Idempotency-Key": key}
    first = api.client.post(path, json=payload, headers=headers)
    assert first.status_code == 202
    before = api.counts()
    changed = {
        **payload,
        {
            "collection": "comment_limit",
            "daily": "max_videos_per_keyword",
            "weekly": "force_retry_failed",
        }[kind]: {"collection": 1, "daily": 3, "weekly": True}[kind],
    }
    conflict = api.client.post(path, json=changed, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "immutable_history"
    assert api.counts() == before


def test_barrier_two_clients_use_independent_database_connections(api: ApiHarness) -> None:
    """两个ASGI请求同时进入真实仓储，只产生一份job/step且业务计量零写。"""
    from sqlalchemy import event

    path, payload, key, _ = job_request(api, "collection")
    barrier = Barrier(2)
    connections: set[int] = set()

    def synchronize(connection, cursor, statement, parameters, context, executemany):
        del cursor, parameters, context, executemany
        if statement.lstrip().upper().startswith("INSERT INTO JOB_RUNS"):
            connections.add(id(connection.connection.driver_connection))
            barrier.wait(timeout=10)

    event.listen(api.engine, "before_cursor_execute", synchronize)
    before = api.counts()

    def submit(_: int):
        with TestClient(create_app(api.runtime), base_url="https://testserver") as client:
            client.cookies.update(api.client.cookies)
            return client.post(path, json=payload, headers={**api.headers, "Idempotency-Key": key})

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(submit, range(2)))
    finally:
        event.remove(api.engine, "before_cursor_execute", synchronize)
    assert len(connections) == 2
    assert [r.status_code for r in responses] == [202, 202]
    assert len({r.json()["job_id"] for r in responses}) == 1
    assert sorted(r.json()["replayed"] for r in responses) == [False, True]
    assert api.counts() == {
        **before,
        "job_runs": before["job_runs"] + 1,
        "job_steps": before["job_steps"] + 1,
    }
