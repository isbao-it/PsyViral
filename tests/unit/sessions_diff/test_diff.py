"""GWT-04：DiffResult逐字符契约。"""

from __future__ import annotations

from app.services.sessions import DiffService


def test_diff_is_exact_stable_and_covers_empty_and_full_replacement() -> None:
    """两个golden、换行归一与Unicode索引必须确定。"""
    service = DiffService()
    result = service.compare("你好🙂\n第二行\n", "你好🙃\n新增行\n第二行\n")
    assert result.unified_diff == (
        "--- before\n+++ after\n@@ -1,3 +1,4 @@\n-你好🙂\n+你好🙃\n+新增行\n 第二行\n \n"
    )
    assert [change.model_dump() for change in result.line_changes] == [
        {
            "tag": "replace",
            "old_start": 0,
            "old_end": 1,
            "new_start": 0,
            "new_end": 2,
            "old_lines": ("你好🙂",),
            "new_lines": ("你好🙃", "新增行"),
        }
    ]
    assert [change.model_dump() for change in result.inline_changes] == [
        {
            "tag": "replace",
            "old_line": 0,
            "new_line": 0,
            "old_start": 2,
            "old_end": 3,
            "new_start": 2,
            "new_end": 3,
            "old_text": "🙂",
            "new_text": "🙃",
        },
        {
            "tag": "insert",
            "old_line": None,
            "new_line": 1,
            "old_start": None,
            "old_end": None,
            "new_start": 0,
            "new_end": 3,
            "old_text": "",
            "new_text": "新增行",
        },
    ]
    tail = service.compare("尾行", "尾行\n")
    assert tail.unified_diff == "--- before\n+++ after\n@@ -1 +1,2 @@\n 尾行\n+\n"
    assert tail.inline_changes == ()
    assert (tail.before_ends_with_newline, tail.after_ends_with_newline) == (False, True)
    assert service.compare("a\r\nb\r", "a\nb\n").unified_diff == ""
    assert service.compare("é", "e\u0301").unified_diff != ""
    assert service.compare("same", "same").line_changes == ()
    assert service.compare("", "全文").line_changes[0].tag == "insert"
    assert service.compare("全文", "").line_changes[0].tag == "delete"
    assert service.compare("甲\n乙", "丙\n丁").line_changes[0].tag == "replace"
    assert len({service.compare("甲", "乙").model_dump_json() for _ in range(20)}) == 1
