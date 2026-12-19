"""适配层共享的离线字幕繁简转换边界。"""

from __future__ import annotations

from functools import lru_cache
from typing import Protocol, cast


class _SimplifiedChineseConverter(Protocol):
    """约束转换器只接收文本并返回文本。"""

    def convert(self, value: str) -> str:
        """把繁体或混排文本转换为简体。"""
        ...


@lru_cache(maxsize=1)
def _get_converter() -> _SimplifiedChineseConverter:
    """首次使用时创建固定t2s转换器，后续复用同一离线实例。"""
    from opencc import OpenCC

    return cast(_SimplifiedChineseConverter, OpenCC("t2s"))


def to_simplified_chinese(value: str) -> str:
    """确定性地把字幕文本统一为简体；失败时不携带原文结束调用。"""
    try:
        if not isinstance(value, str):
            raise TypeError
        converted = _get_converter().convert(value)
    except Exception:
        raise ValueError("simplified_chinese_conversion_failed") from None
    if not isinstance(converted, str):
        raise ValueError("simplified_chinese_conversion_failed")
    return converted
