"""主体真值表、幂等范围和日桶复合主键。"""

from collections.abc import Callable
from typing import Any

from sqlalchemy import inspect, text


def test_usage_event_principal_truth_table(db_rows: Any) -> None:
    """三个合法组合和五类非法组合均通过独立事务验证。"""
    db_rows.insert("users")
    db_rows.insert("guest_devices")
    for kind, user, guest in (("USER", "u1", None), ("GUEST", None, "g1"), ("SYSTEM", None, None)):
        db_rows.insert(
            "usage_events", id=kind, principal_type=kind, user_id=user, guest_device_id=guest
        )
    assert db_rows.count("usage_events") == 3
    for kind, user, guest in (
        ("USER", None, None),
        ("USER", "u1", "g1"),
        ("GUEST", None, None),
        ("GUEST", "u1", "g1"),
        ("SYSTEM", "u1", None),
    ):
        db_rows.reject(
            "usage_events",
            "ck_usage_events_principal_matches_type",
            id="bad",
            request_id="bad",
            principal_type=kind,
            user_id=user,
            guest_device_id=guest,
        )
        assert db_rows.count("usage_events") == 3


def test_usage_request_id_is_unique_per_principal_type(db_rows: Any) -> None:
    """USER重复被拒绝而同请求号GUEST可提交，最终恰好2行。"""
    db_rows.insert("users")
    db_rows.insert("guest_devices")
    db_rows.unique(
        "usage_events",
        "uq_usage_events_principal_type_request_id",
        ["principal_type", "request_id"],
    )
    db_rows.insert("usage_events")
    db_rows.reject("usage_events", id="duplicate")
    assert db_rows.count("usage_events") == 1
    db_rows.insert(
        "usage_events", id="guest-event", principal_type="GUEST", user_id=None, guest_device_id="g1"
    )
    with db_rows.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM usage_events WHERE request_id='req-1'")
            ).scalar_one()
            == 2
        )


def test_invalid_usage_status_is_rejected_by_named_check(invalid_enum: Callable) -> None:
    """用量非法状态被命名CHECK拒绝并回滚。"""
    invalid_enum("usage_events", "status")


def test_guest_counter_columns_use_approved_physical_names(
    db_metadata: Any, db_contract: dict
) -> None:
    """设备计数列固定为used_count/reserved_count。"""
    columns = set(db_metadata.tables["guest_devices"].c.keys())
    assert columns == set(db_contract["tables"]["guest_devices"]["columns"])
    assert {"used_count", "reserved_count"} <= columns
    assert not columns & {"used", "reserved"}


def test_usage_daily_composite_primary_key_rejects_duplicate_bucket(db_rows: Any) -> None:
    """同主体业务日只允许一个桶，SYSTEM键不依赖父表。"""
    assert inspect(db_rows.engine).get_pk_constraint("usage_daily") == {
        "name": "pk_usage_daily",
        "constrained_columns": ["principal_type", "principal_id", "business_date"],
    }
    db_rows.insert("usage_daily")
    db_rows.reject("usage_daily")
    assert db_rows.count("usage_daily") == 1
