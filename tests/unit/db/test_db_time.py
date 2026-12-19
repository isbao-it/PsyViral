"""架构§9.1的UTC ISO-8601转换边界。"""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.db.base import UTCDateTime


def test_utc_text_round_trip_and_null() -> None:
    """带时区时间规范化为UTC文本，读取恢复datetime并保留NULL。"""
    kind = UTCDateTime()
    value = datetime(2026, 9, 13, 8, tzinfo=timezone(timedelta(hours=8)))
    assert kind.process_bind_param(value, None) == "2026-09-13T00:00:00+00:00"
    assert kind.process_bind_param("2026-09-13T08:00:00+08:00", None) == "2026-09-13T00:00:00+00:00"
    assert kind.process_result_value("2026-09-13T00:00:00Z", None) == datetime(
        2026, 9, 13, tzinfo=UTC
    )
    assert kind.process_bind_param(None, None) is None
    assert kind.process_result_value(None, None) is None


@pytest.mark.parametrize("value", [datetime(2026, 9, 13), "2026-09-13T00:00:00"])
def test_naive_database_time_is_rejected(value: datetime | str) -> None:
    """拒绝无时区输入，避免本地时间被误当UTC保存。"""
    with pytest.raises(ValueError, match="timezone"):
        UTCDateTime().process_bind_param(value, None)
