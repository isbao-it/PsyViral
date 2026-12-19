"""CARD21d片B正式库CLI的隔离与并库验收用例。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, event

from app.adapters.openai_compatible_llm import OpenAICompatibleLLM
from app.core.config import Settings
from app.db.models import Base
from app.db.session import create_db_engine
from app.devtools import real_data
from app.domain.entities import DomainError
from app.repositories.weekly_lexicon import WeeklyLexiconRepository


def make_runtime_root(root: Path) -> Path:
    """用真实迁移构造仅供测试的临时项目根目录。"""
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    project = Path(__file__).resolve().parents[2]
    shutil.copy2(project / "alembic.ini", root / "alembic.ini")
    shutil.copytree(project / "migrations", root / "migrations")
    return root


def create_test_source(database: Path) -> None:
    """创建含一个完整案例的临时来源数据库。"""
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            Base.metadata.tables["video_cases"]
            .insert()
            .values(
                id="case-test-1",
                platform="bilibili",
                external_id="BVtest1",
                canonical_url="https://example.invalid/video/BVtest1",
                title="测试案例",
                collected_at=datetime(2026, 1, 1, tzinfo=UTC),
                content_hash="hash-test",
            )
        )
        connection.execute(
            Base.metadata.tables["video_tags"]
            .insert()
            .values(case_id="case-test-1", tag="标签", normalized_tag="标签")
        )
        connection.execute(
            Base.metadata.tables["video_comments"]
            .insert()
            .values(
                id="comment-test-1",
                case_id="case-test-1",
                external_comment_id="ext-1",
                content="评论证据",
                like_count=0,
                collected_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        connection.execute(
            Base.metadata.tables["transcript_segments"]
            .insert()
            .values(
                id="segment-test-1",
                case_id="case-test-1",
                seq=1,
                start_ms=0,
                end_ms=100,
                text="字幕证据",
                source="manual",
            )
        )
    engine.dispose()


def test_init_reaches_existing_head_and_replay_adds_no_business_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init完成既有head迁移并在重放时保持业务表行数不变。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    database = root / "data" / "cases.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            "0003_usage_event_idempotency_scope"
        )
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert len(Base.metadata.tables) == 40
        names = set()
        for table in Base.metadata.tables.values():
            names.update(c.name for c in table.constraints if c.name)
            names.update(i.name for i in table.indexes if i.name)
        assert len(names) == 208
        before = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in real_data.TABLES
        }
        objects_before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    assert real_data.run_command(["init"]) == 0
    with sqlite3.connect(database) as connection:
        after = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in real_data.TABLES
        }
        objects_after = connection.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        assert after == before
        assert objects_after == objects_before


def test_init_does_not_create_legacy_tables_or_stub_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正式初始化仅执行既有迁移，不生成桩兼容对象。"""
    monkeypatch.setattr(real_data, "PROJECT_ROOT", make_runtime_root(tmp_path))
    assert real_data.run_command(["init"]) == 0
    with sqlite3.connect(tmp_path / "data" / "cases.sqlite3") as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "case_tags" not in names
    assert not any(name.startswith("dev_stub") for name in names)


def test_import_preview_is_read_only_and_emits_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """默认import只预览，信封完整且没有目标业务写入。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    source = root / "data" / "fixture"
    source.mkdir()
    create_test_source(source / "cases.sqlite3")
    code = real_data.run_command(["import", "--source", str(source)])
    output = capsys.readouterr().out
    result = json.loads(output)
    assert code == 0 and result["status"] == "PREVIEW" and result["replayed"] is False
    assert set(result) == {
        "command",
        "status",
        "database_path",
        "replayed",
        "counts",
        "result",
        "error",
    }
    assert (root / "data" / "cases.sqlite3").exists() is False


def test_import_apply_and_exact_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """apply并入四张证据表，重放完整同值来源为精确重复。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    capsys.readouterr()
    source = root / "data" / "card18-live"
    source.mkdir()
    create_test_source(source / "cases.sqlite3")
    assert real_data.run_command(["import", "--source", str(source)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "PREVIEW" and preview["replayed"] is False
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["result"]["delta"] == {table: 1 for table in real_data.TABLES}
    with sqlite3.connect(root / "data" / "cases.sqlite3") as connection:
        initial = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in real_data.TABLES
        }
        assert initial == {table: 1 for table in real_data.TABLES}
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["replayed"] is True
    assert replay["counts"]["inserted"] == 0
    assert replay["counts"]["duplicate"] == 1
    assert replay["result"]["delta"] == {table: 0 for table in real_data.TABLES}
    assert replay["result"]["case_results"] == [
        {"case_id": "case-test-1", "status": "EXACT_DUPLICATE", "error_code": None}
    ]


def test_invalid_source_paths_are_rejected_without_database_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """越界与桩目录来源在写库前拒绝。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    for source in (tmp_path.parent, root / "data" / "dev-llm-stub"):
        assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 2
        envelope = json.loads(capsys.readouterr().out)
        assert envelope["error"]["code"] == "invalid_config_value"
        assert not (root / "data" / "cases.sqlite3").exists()


def test_help_and_parse_errors_obey_stdout_contract(capsys: pytest.CaptureFixture[str]) -> None:
    """help为argparse例外，坏参数不输出JSON。"""
    assert real_data.run_command(["--help"]) == 0
    assert "usage:" in capsys.readouterr().out
    assert real_data.run_command(["--unknown"]) == 2
    assert capsys.readouterr().out == ""
    project = Path(__file__).resolve().parents[2]
    help_process = subprocess.run(
        [sys.executable, "-m", "app.devtools.real_data", "--help"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_process.returncode == 0
    assert "usage:" in help_process.stdout
    parse_process = subprocess.run(
        [sys.executable, "-m", "app.devtools.real_data", "import"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    )
    assert parse_process.returncode == 2
    assert parse_process.stdout == ""


def test_cli_source_excludes_stub_and_future_commands() -> None:
    """入口不导入开发桩、不暴露后续命令。"""
    source = Path(real_data.__file__).read_text(encoding="utf-8")
    assert "seed_llm_stub" not in source
    assert "--refresh-statistics" not in source
    assert 'add_parser("analyze-pending"' not in source
    assert 'add_parser("weekly"' not in source


def test_invalid_config_value_rolls_back_the_entire_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """主键内容冲突使来源事务整体回滚并保留原四表行数。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    source = root / "data" / "card19-live"
    source.mkdir()
    database = source / "cases.sqlite3"
    create_test_source(database)
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 0
    capsys.readouterr()
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE video_cases SET title='different-title' WHERE id='case-test-1'")
        connection.commit()
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 2
    envelope = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert envelope["status"] == "FAILED"
    assert envelope["error"]["code"] == "invalid_config_value"
    assert envelope["result"]["case_results"] == [
        {
            "case_id": "case-test-1",
            "status": "CONFLICT",
            "error_code": "invalid_config_value",
        }
    ]
    assert envelope["result"]["delta"] == {table: 0 for table in real_data.TABLES}
    with sqlite3.connect(root / "data" / "cases.sqlite3") as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in real_data.TABLES
        }
    assert counts == {table: 1 for table in real_data.TABLES}


def test_import_rejects_source_symlinks_and_target_database_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """硬链接与源目标别名在写库前拒绝。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    source = root / "data" / "fixture"
    source.mkdir()
    create_test_source(source / "cases.sqlite3")
    hardlink_dir = root / "data" / "hardlinked"
    hardlink_dir.mkdir()
    hardlink = hardlink_dir / "cases.sqlite3"
    os.link(source / "cases.sqlite3", hardlink)
    assert real_data.run_command(["import", "--source", str(hardlink_dir)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_config_value"
    target_alias = root / "data" / "cases.sqlite3"
    target_alias.touch()
    assert real_data.run_command(["import", "--source", str(root / "data")]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_config_value"


def test_clean_source_first_preview_succeeds_and_repeats_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """无sidecar的WAL来源首次预览成功，连续预览结果稳定且不建目标库。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    source = root / "data" / "clean-source"
    source.mkdir()
    database = source / "cases.sqlite3"
    create_test_source(database)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    for suffix in ("-wal", "-shm"):
        Path(f"{database}{suffix}").unlink(missing_ok=True)
    assert list(source.iterdir()) == [database]

    envelopes = []
    for _ in range(2):
        assert real_data.run_command(["import", "--source", str(source)]) == 0
        envelopes.append(json.loads(capsys.readouterr().out))
    assert envelopes[0]["status"] == "PREVIEW"
    assert envelopes[0]["replayed"] is False
    assert envelopes[0] == envelopes[1]
    assert envelopes[0]["counts"] == {
        "inserted": 0,
        "duplicate": 0,
        "conflict": 0,
        "analyzed": None,
        "skipped": 0,
        "failed": 0,
    }
    assert not (root / "data" / "cases.sqlite3").exists()


@pytest.mark.parametrize("week_start", ["2026-10-13", "9999-12-27", "2026-2-2", "bad-date"])
def test_weekly_invalid_or_open_week_is_rejected_before_business_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    week_start: str,
) -> None:
    """错误日期、非周一或未闭窗在装配业务链前拒绝，目标库无业务新增。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    capsys.readouterr()
    target = root / "data" / "cases.sqlite3"
    with sqlite3.connect(target) as connection:
        before = connection.iterdump()
        snapshot = tuple(before)
    assert real_data.run_command(["weekly", "--week-start", week_start]) == 2
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    envelope = json.loads(output)
    assert envelope["status"] == "FAILED"
    assert envelope["error"]["code"] == "invalid_config_value"
    with sqlite3.connect(target) as connection:
        assert tuple(connection.iterdump()) == snapshot


@pytest.mark.parametrize(
    "argv",
    [
        ["weekly"],
        ["weekly", "--week-start", "2026-10-05", "--pipeline-version", "other"],
        ["analyze-pending", "--clock", "2026-10-13"],
        ["reset"],
        ["check"],
    ],
)
def test_slice_d_rejects_missing_and_unapproved_parameters(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """必填参数及禁用覆盖参数保持解析错误退出二且stdout为空。"""
    assert real_data.run_command(argv) == 2
    assert capsys.readouterr().out == ""


def test_source_change_after_fingerprint_snapshot_is_rejected_without_fake_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """读取期间来源变化仍失败，整源错误不伪装成单案例冲突。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    source = root / "data" / "changing-source"
    source.mkdir()
    database = source / "cases.sqlite3"
    create_test_source(database)
    original_fingerprint = real_data._fingerprint
    calls = 0

    def change_source_after_snapshot(path: Path) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE video_cases SET title='并发变更' WHERE id='case-test-1'")
        return original_fingerprint(path)

    monkeypatch.setattr(real_data, "_fingerprint", change_source_after_snapshot)
    assert real_data.run_command(["import", "--source", str(source)]) == 2
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["status"] == "FAILED"
    assert envelope["error"]["code"] == "invalid_config_value"
    assert envelope["counts"]["conflict"] == 0
    assert envelope["counts"]["failed"] == 1
    assert envelope["result"]["case_results"] == [
        {
            "case_id": "case-test-1",
            "status": "FAILED",
            "error_code": "invalid_config_value",
        }
    ]
    assert not (root / "data" / "cases.sqlite3").exists()


@pytest.fixture
def slice_d_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    """建立真实迁移库，只替换时钟及真实适配器的外部HTTP传输。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    capsys.readouterr()
    target = root / "data" / "cases.sqlite3"
    create_test_source(target)
    with sqlite3.connect(target) as connection:
        connection.execute("UPDATE video_cases SET collected_at='2026-10-06T00:00:00Z', revision=3")
    # 配置从环境显式加载；逐个清除字段环境，防止本机真实key或路径进入测试。
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    values = {
        "LLM_PROVIDER": "openai_compatible",
        "LLM_API_KEY_SOURCE": "generic",
        "LLM_API_KEY": "fixture-only-key",
        "LLM_BASE_URL": "https://fixture.invalid/v1",
        "LLM_INPUT_PRICE_PER_MILLION": "1",
        "LLM_OUTPUT_PRICE_PER_MILLION": "2",
        "LLM_PRICE_SOURCE": "fixture prices",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[str, str]] = []
    failed_cases: set[str] = set()
    clock_state = {"now": datetime(2026, 10, 13, 7, 16, tzinfo=UTC), "calls": 0}

    class FixedClock:
        """可推进UTC钟；计数用于检查09的单次取钟。"""

        def now(self) -> datetime:
            """返回共享固定时刻并记录取钟次数。"""
            clock_state["calls"] += 1
            return clock_state["now"]

    def respond(request: httpx.Request) -> httpx.Response:
        """仅模拟HTTP响应，解析、计量、Agent与仓储仍走真实代码。"""
        wire = json.loads(request.content)
        source = json.loads(wire["messages"][1]["content"])
        case_id = source["case_id"]
        if case_id in failed_cases:
            calls.append(("failed", case_id))
            return httpx.Response(400, json={"error": "fixture-only-key private payload"})
        if "schema_version" in source:
            calls.append(("analysis", case_id))
            evidence = {"kind": "METADATA", "source_id": case_id, "field": "title"}
            output = {
                "summary": "测试分析",
                "conclusions": [{"text": "测试结论", "confidence": 0.8, "evidence": [evidence]}],
                "categories": [],
                "term_labels": [],
            }
        else:
            calls.append(("weekly", case_id))
            output = {
                "items": [
                    {
                        "surface_form": "测试心理词",
                        "count": 1,
                        "confidence": 0.9,
                        "evidence": [
                            {"source_type": "METADATA", "source_id": case_id, "field": "title"}
                        ],
                    }
                ]
            }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(output, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    adapters: list[OpenAICompatibleLLM] = []

    def make_adapter(settings: Settings) -> OpenAICompatibleLLM:
        """保留适配器与审计，只注入禁止联网的MockTransport。"""
        adapter = OpenAICompatibleLLM(settings, transport=httpx.MockTransport(respond))
        adapters.append(adapter)
        return adapter

    # main导入会创建API外壳；在临时cwd关闭dotenv，并清空认证环境，避免真实库装配。
    monkeypatch.chdir(root)
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})
    from app import main as composition_root

    monkeypatch.setattr(composition_root, "SystemClock", FixedClock)
    monkeypatch.setattr(real_data, "OpenAICompatibleLLM", make_adapter, raising=False)

    def make_clocked_engine(url: str) -> Any:
        """让SQLite默认created_at使用同一个测试钟，避免跨周断言混入机器墙钟。"""
        engine = create_db_engine(url)

        @event.listens_for(engine, "connect")
        def sqlite_clock(connection: sqlite3.Connection, record: Any) -> None:
            connection.create_function(
                "strftime",
                2,
                lambda fmt, value: clock_state["now"].isoformat().replace("+00:00", "Z"),
            )

        return engine

    monkeypatch.setattr(real_data, "create_db_engine", make_clocked_engine)
    yield {
        "root": root,
        "target": target,
        "calls": calls,
        "clock": clock_state,
        "failed_cases": failed_cases,
    }
    for adapter in adapters:
        adapter._client.close()


def _slice_d_output(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """读取单行信封并核对公共结构，不把提示或key写入stdout。"""
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1
    assert "fixture-only-key" not in output and "dev-stub-" not in output
    envelope = json.loads(output)
    assert set(envelope) == {
        "command",
        "status",
        "database_path",
        "replayed",
        "counts",
        "result",
        "error",
    }
    assert set(envelope["counts"]) == set(real_data.COUNT_KEYS)
    return envelope


def _weekly_revision_parent(target: Path) -> None:
    """仅在成功周批夹具中建立09原revision回退需要的合法FK父行，不改生产映射。"""
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO users(id,normalized_email,password_hash,role,status,"
            "token_version,quota_enabled) "
            "VALUES('fixture-user','fixture@example.invalid','unused-fixture-hash','USER','ACTIVE',1,0)"
        )
        connection.execute(
            "INSERT INTO case_revisions(id,case_id,revision_no,before_json,after_json,"
            "reason,actor_user_id) "
            "VALUES('00000000000000000000000000000003','case-test-1',3,'{}','{}',"
            "'周批FK测试父行','fixture-user')"
        )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_analyze_pending_order_and_valid_current_skip_zero_llm(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """乱序案例按ID处理；同case成功且revision相等的current重跑零LLM。"""
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        for case_id, visible in [("case-z", 1), ("case-a", 1), ("case-hidden", 0)]:
            connection.execute(
                "INSERT INTO video_cases(id,platform,external_id,canonical_url,title,"
                "collected_at,visible) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    case_id,
                    "bilibili",
                    case_id,
                    f"https://fixture.invalid/{case_id}",
                    "案例",
                    "2026-10-06T00:00:00Z",
                    visible,
                ),
            )
    assert real_data.run_command(["analyze-pending"]) == 0
    first = _slice_d_output(capsys)
    expected = ["case-a", "case-test-1", "case-z"]
    assert slice_d_runtime["calls"] == [("analysis", value) for value in expected]
    assert first["result"]["case_results"] == [
        {"case_id": value, "status": "SUCCESS", "error_code": None} for value in expected
    ]
    assert first["counts"]["analyzed"] == 3 and first["replayed"] is False
    slice_d_runtime["calls"].clear()
    assert real_data.run_command(["analyze-pending"]) == 0
    replay = _slice_d_output(capsys)
    assert slice_d_runtime["calls"] == []
    assert replay["replayed"] is True and replay["counts"]["skipped"] == 3
    assert all(item["status"] == "SKIPPED" for item in replay["result"]["case_results"])


def test_analyze_pending_revision_time_and_exact_idempotency_key(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """真实08保存revision与原采集时间，任务作用域内的幂等键逐字一致。"""
    target = slice_d_runtime["target"]
    with sqlite3.connect(target) as connection:
        collected_at = connection.execute("SELECT collected_at FROM video_cases").fetchone()[0]
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    with sqlite3.connect(target) as connection:
        row = connection.execute(
            "SELECT c.revision,a.source_case_revision,c.collected_at,a.status,j.idempotency_key "
            "FROM video_cases c JOIN case_analyses a ON a.id=c.current_analysis_id "
            "JOIN job_runs j ON j.id=a.job_id"
        ).fetchone()
        key = "rd-analysis-" + hashlib.sha256(b"case-test-1:3").hexdigest()
        assert row == (3, 3, collected_at, "SUCCESS", f"case-analysis:case-test-1:r3:{key}")
        assert connection.execute("SELECT provider FROM model_calls").fetchall() == [
            ("openai_compatible",)
        ]
        assert connection.execute("SELECT principal_type,status FROM usage_events").fetchall() == [
            ("SYSTEM", "SETTLED")
        ]


def test_analyze_pending_stale_revision_is_reanalyzed(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """成功旧current的revision不匹配时必须调用08并切换新current。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        connection.execute("UPDATE video_cases SET revision=4")
    slice_d_runtime["calls"].clear()
    assert real_data.run_command(["analyze-pending"]) == 0
    envelope = _slice_d_output(capsys)
    assert envelope["counts"]["analyzed"] == 1
    assert slice_d_runtime["calls"] == [("analysis", "case-test-1")]
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert connection.execute(
            "SELECT source_case_revision FROM case_analyses ORDER BY version_no"
        ).fetchall() == [(3,), (4,)]


def test_analyze_pending_domain_failure_keeps_successful_cases_and_sanitizes_output(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """单例HTTP失败返回08原错码，其他成功案例不回滚，原采集证据仍保留。"""
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        connection.execute(
            "INSERT INTO video_cases(id,platform,external_id,canonical_url,title,collected_at) "
            "VALUES('case-a','bilibili','case-a','https://fixture.invalid/case-a','案例','2026-10-06T00:00:00Z')"
        )
    slice_d_runtime["failed_cases"].add("case-test-1")
    assert real_data.run_command(["analyze-pending"]) == 2
    envelope = _slice_d_output(capsys)
    assert envelope["error"]["code"] == "analysis_generation_failed"
    assert envelope["counts"]["analyzed"] == 1 and envelope["counts"]["failed"] == 1
    assert envelope["result"]["case_results"] == [
        {"case_id": "case-a", "status": "SUCCESS", "error_code": None},
        {"case_id": "case-test-1", "status": "FAILED", "error_code": "analysis_generation_failed"},
    ]
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert connection.execute("SELECT case_id FROM case_analyses").fetchall() == [("case-a",)]
        assert connection.execute("SELECT COUNT(*) FROM transcript_segments").fetchone()[0] == 1
        assert (
            connection.execute("SELECT provider,status FROM model_calls ORDER BY created_at,id")
            .fetchall()
            .count(("openai_compatible", "FAILED"))
            == 1
        )


def test_weekly_real_chain_publishes_and_success_replay_does_not_republish(
    slice_d_runtime: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """09四步骤真实落库、PUBLISHED且同键重放返回旧任务，不新增发布或计量。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    _weekly_revision_parent(slice_d_runtime["target"])
    publish_calls = []
    original = WeeklyLexiconRepository.publish_statistics_set

    def publish_spy(self: WeeklyLexiconRepository, command: Any) -> Any:
        publish_calls.append(command)
        return original(self, command)

    monkeypatch.setattr(WeeklyLexiconRepository, "publish_statistics_set", publish_spy)
    args = ["weekly", "--week-start", "2026-10-05"]
    assert real_data.run_command(args) == 0
    first = _slice_d_output(capsys)
    assert first["status"] == "SUCCESS" and first["replayed"] is False
    assert set(first["result"]) == {"run_id", "job_id", "state", "statistics_set_id"}
    assert first["result"]["statistics_set_id"] and len(publish_calls) == 1
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert connection.execute("SELECT status FROM statistics_sets").fetchall() == [
            ("PUBLISHED",)
        ]
        assert set(row[0] for row in connection.execute("SELECT step_name FROM job_steps")) == {
            "EXTRACT",
            "NORMALIZE",
            "AGGREGATE",
            "CANDIDATE_GEN",
        }
        assert connection.execute("SELECT COUNT(*) FROM weekly_run_inputs").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT idempotency_key FROM job_runs WHERE job_type='WEEKLY_LEXICON'"
            ).fetchone()[0]
            == "weekly-lexicon:2026-10-05:lexicon-v1"
        )
        before = tuple(connection.iterdump())
    slice_d_runtime["clock"]["now"] += timedelta(days=7)
    slice_d_runtime["calls"].clear()
    assert real_data.run_command(args) == 0
    replay = _slice_d_output(capsys)
    assert replay["status"] == "SUCCESS" and replay["replayed"] is True
    assert replay["result"] == first["result"]
    assert len(publish_calls) == 1 and slice_d_runtime["calls"] == []
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == before


@pytest.fixture
def card21h_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """构造真实临时CLI包；扩展包路径仅加载原依赖，入口与目标均隔离。"""
    root = make_runtime_root(tmp_path)
    real_data._upgrade(root / "data" / "cases.sqlite3", root)
    # 旧迁移检查使用sqlite上下文而未显式close；只在本夹具收回其残留连接。
    import gc

    gc.collect()
    project = Path(__file__).resolve().parents[2]
    package = root / "app"
    (package / "devtools").mkdir(parents=True)
    (package / "__init__.py").write_text(
        f'"""临时隔离包。"""\n__path__.append({str(project / "app")!r})\n', encoding="utf-8"
    )
    (package / "devtools" / "__init__.py").write_text('"""临时CLI包。"""\n', encoding="utf-8")
    (package / "devtools" / "real_data.py").write_text(
        Path(real_data.__file__).read_text(encoding="utf-8"), encoding="utf-8"
    )
    target = root / "data" / "cases.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute(
            "INSERT INTO "
            "users(id,normalized_email,password_hash,role,status,token_ve"
            "rsion,quota_enabled,created_at) "
            "VALUES('fixture-admin','fixture-admin@fixture.invalid','!fixture-no-login!','ADMIN','enabled',0,0,'2026-10-12T00:00:00Z')"
        )
    content: dict[str, Any] = {
        "version": "baseline-v1",
        "categories": [
            {
                "id": "fixture-cli-category",
                "name": "CLI夹具类目",
                "definition": "测试定义",
                "active": True,
            }
        ],
        "terms": [
            {
                "id": "fixture-cli-term",
                "canonical_name": "CLI夹具词",
                "normalized_name": "CLI夹具规范词",
                "definition": "测试词义",
                "status": "ACTIVE",
                "source": "SEED",
                "cluster_id": None,
            }
        ],
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    content["approval"] = {
        "approved_by": "fixture-admin",
        "approved_at": "2026-01-01T00:00:00Z",
        "content_sha256": digest,
    }
    manifest = target.parent / "fixture-approved.json"
    manifest.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    for field in Settings.model_fields:
        env.pop(field.upper(), None)
    env.update(PYTHONPATH=str(root), PYTHONUTF8="1", DATA_PATH="data", LLM_PROVIDER="disabled")
    guard = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.devtools import real_data as r; print(r.__file__); print(r.PROJECT_ROOT)",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert guard.returncode == 0
    assert all(Path(line).is_relative_to(root) for line in guard.stdout.splitlines())
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    monkeypatch.setenv("DATA_PATH", "data")
    monkeypatch.setenv("LLM_PROVIDER", "disabled")
    connection.close()
    return {"root": root, "target": target, "manifest": manifest, "env": env, "content": content}


def _card21h_process(runtime: dict[str, Any], *args: str) -> subprocess.CompletedProcess[str]:
    """通过隔离包执行真CLI，不替换SQL、run_command或播种函数。"""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "app.devtools.real_data",
            "seed-baseline",
            "--manifest",
            str(runtime["manifest"]),
            *args,
        ],
        cwd=runtime["root"],
        env=runtime["env"],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def _card21h_envelope(
    process: subprocess.CompletedProcess[str], status: str, code: int = 0
) -> dict[str, Any]:
    """核对一行UTF-8结果、精确键集合、空counts及脱敏日志。"""
    assert process.returncode == code, (process.stdout, process.stderr)
    assert len(process.stdout.splitlines()) == 1
    payload = json.loads(process.stdout)
    assert set(payload) == {
        "command",
        "status",
        "database_path",
        "replayed",
        "counts",
        "result",
        "error",
    }
    assert payload["command"] == "seed-baseline" and payload["status"] == status
    assert payload["database_path"] == "data/cases.sqlite3"
    assert payload["counts"] == dict.fromkeys(
        ("inserted", "duplicate", "conflict", "analyzed", "skipped", "failed")
    )
    assert all(
        bait not in process.stdout + process.stderr
        for bait in ("诱饵密码", "诱饵token", "秘密原文", "Traceback")
    )
    if status == "FAILED":
        assert payload["replayed"] is False
    return payload


def test_card21h_seed_cli_preview_apply_replay(card21h_runtime: dict[str, Any]) -> None:
    """真CLI预览零写、首次按清单新增、完整重放保持全部旧行。"""
    runtime = card21h_runtime
    with sqlite3.connect(runtime["target"]) as connection:
        before = tuple(connection.iterdump())
    preview = _card21h_envelope(_card21h_process(runtime), "PREVIEW")
    assert preview["replayed"] is False
    assert preview["result"] == {
        "manifest_hash": runtime["content"]["approval"]["content_sha256"],
        "inserted": {"users": 0, "content_categories": 0, "psych_terms": 0},
        "existing": {"users": 0, "content_categories": 0, "psych_terms": 0},
    }
    with sqlite3.connect(runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == before
    first = _card21h_envelope(_card21h_process(runtime, "--apply"), "SUCCESS")
    assert first["replayed"] is False
    assert first["result"]["inserted"] == {"users": 1, "content_categories": 1, "psych_terms": 1}
    with sqlite3.connect(runtime["target"]) as connection:
        seeded = tuple(connection.iterdump())
    # 相对manifest也必须可读，仍只能写固定目标。
    runtime["manifest"] = Path("data/fixture-approved.json")
    after_preview = _card21h_envelope(_card21h_process(runtime), "PREVIEW")
    assert after_preview["result"]["existing"] == first["result"]["inserted"]
    replay = _card21h_envelope(_card21h_process(runtime, "--apply"), "SUCCESS")
    assert replay["replayed"] is True
    assert replay["result"]["inserted"] == {"users": 0, "content_categories": 0, "psych_terms": 0}
    with sqlite3.connect(runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == seeded


def _card21g_seed_revision_scene(target: Path) -> None:
    """向临时正式库写入 20 案例真形状：142 标签/36 评论/313 字幕、0 修订、
    15 条 SUCCESS 分析（前 15 案例有 current）、5 案例无 current。"""
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO job_runs(id,job_type,idempotency_key,status,scheduled_for,attempt) "
            "VALUES('card21g-analysis-job','CASE_ANALYSIS','card21g-analysis','SUCCESS',"
            "'2026-10-12T00:00:00Z',1)"
        )
        for index in range(1, 21):
            connection.execute(
                "INSERT INTO video_cases(id,platform,external_id,canonical_url,title,"
                "description,transcript,collected_at,revision) "
                "VALUES(?,?,?,?,?,?,?,?,1)",
                (
                    f"card21g-case-{index:02d}",
                    "bilibili",
                    f"BVcard21g{index:02d}",
                    f"https://example.invalid/video/BVcard21g{index:02d}",
                    f"案例标题{index}",
                    f"案例描述{index}",
                    f"案例逐字稿{index}",
                    "2026-10-06T00:00:00Z",
                ),
            )
        # 142 标签：前 2 案例各 8，后 18 案例各 7
        tag_index = 0
        for case_index in range(1, 21):
            tags = 8 if case_index <= 2 else 7
            for _ in range(tags):
                tag_index += 1
                connection.execute(
                    "INSERT INTO video_tags(case_id,tag,normalized_tag) VALUES(?,?,?)",
                    (f"card21g-case-{case_index:02d}", f"标签{tag_index}", f"标签{tag_index}"),
                )
        # 36 评论：前 18 案例各 2
        comment_index = 0
        for case_index in range(1, 19):
            for _ in range(2):
                comment_index += 1
                connection.execute(
                    "INSERT INTO video_comments(id,case_id,external_comment_id,content,"
                    "like_count,collected_at) VALUES(?,?,?,?,?,?)",
                    (
                        f"card21g-comment-{comment_index:03d}",
                        f"card21g-case-{case_index:02d}",
                        f"ext-{comment_index:03d}",
                        f"评论证据{comment_index}",
                        0,
                        "2026-10-06T00:00:00Z",
                    ),
                )
        # 313 字幕段：前 13 案例各 16，后 7 案例各 15
        segment_index = 0
        for case_index in range(1, 21):
            segments = 16 if case_index <= 13 else 15
            for seq in range(segments):
                segment_index += 1
                connection.execute(
                    "INSERT INTO transcript_segments(id,case_id,seq,start_ms,end_ms,text,source) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        f"card21g-segment-{segment_index:04d}",
                        f"card21g-case-{case_index:02d}",
                        seq,
                        seq * 1000,
                        seq * 1000 + 900,
                        f"字幕段{segment_index}",
                        "OFFICIAL",
                    ),
                )
        # 15 条 SUCCESS 分析：前 15 案例有 current，后 5 案例无
        for index in range(1, 16):
            case_id = f"card21g-case-{index:02d}"
            analysis_id = f"card21g-analysis-{index:02d}"
            connection.execute(
                "INSERT INTO case_analyses(id,case_id,summary,psychology_json,evidence_json,"
                "model_provider,model_name,prompt_version,input_hash,version_no,"
                "source_case_revision,status,job_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    analysis_id,
                    case_id,
                    "合成分析",
                    "{}",
                    "[]",
                    "fake",
                    "fake",
                    "v1",
                    "0" * 64,
                    1,
                    1,
                    "SUCCESS",
                    "card21g-analysis-job",
                ),
            )
            connection.execute(
                "UPDATE video_cases SET current_analysis_id=? WHERE id=?",
                (analysis_id, case_id),
            )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.fixture
def card21g_repair_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """构造隔离 CLI 包与 20 案例真形状库，供 repair-initial-revisions 真入口调用。"""
    root = make_runtime_root(tmp_path)
    real_data._upgrade(root / "data" / "cases.sqlite3", root)
    import gc

    gc.collect()
    project = Path(__file__).resolve().parents[2]
    package = root / "app"
    (package / "devtools").mkdir(parents=True)
    (package / "__init__.py").write_text(
        f'"""临时隔离包。"""\n__path__.append({str(project / "app")!r})\n', encoding="utf-8"
    )
    (package / "devtools" / "__init__.py").write_text('"""临时CLI包。"""\n', encoding="utf-8")
    (package / "devtools" / "real_data.py").write_text(
        Path(real_data.__file__).read_text(encoding="utf-8"), encoding="utf-8"
    )
    target = root / "data" / "cases.sqlite3"
    _card21g_seed_revision_scene(target)
    env = dict(os.environ)
    for field in Settings.model_fields:
        env.pop(field.upper(), None)
    env.update(PYTHONPATH=str(root), PYTHONUTF8="1", DATA_PATH="data", LLM_PROVIDER="disabled")
    return {"root": root, "target": target, "env": env}


def _card21g_repair_process(
    runtime: dict[str, Any], *args: str
) -> subprocess.CompletedProcess[str]:
    """通过隔离包执行 repair-initial-revisions 真入口。"""
    return subprocess.run(
        [sys.executable, "-m", "app.devtools.real_data", "repair-initial-revisions", *args],
        cwd=runtime["root"],
        env=runtime["env"],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def _card21g_repair_envelope(
    process: subprocess.CompletedProcess[str], status: str, code: int = 0
) -> dict[str, Any]:
    """核对一行 UTF-8 结果、精确键集合、counts 全 null 及脱敏日志。"""
    assert process.returncode == code, (process.stdout, process.stderr)
    assert len(process.stdout.splitlines()) == 1
    payload = json.loads(process.stdout)
    assert set(payload) == {
        "command",
        "status",
        "database_path",
        "replayed",
        "counts",
        "result",
        "error",
    }
    assert payload["command"] == "repair-initial-revisions" and payload["status"] == status
    assert payload["counts"] == dict.fromkeys(real_data.COUNT_KEYS)
    assert all(
        bait not in process.stdout + process.stderr
        for bait in ("诱饵密码", "诱饵token", "秘密原文", "Traceback")
    )
    if status == "FAILED":
        assert payload["replayed"] is False
    return payload


def test_card21g_repair_initial_revisions_real_cli(card21g_repair_runtime: dict[str, Any]) -> None:
    """真 CLI 预览只列缺行数、apply 补 20 修订 + 1 系统人、重放零写。"""
    runtime = card21g_repair_runtime
    target = runtime["target"]
    with sqlite3.connect(target) as connection:
        before_cases = connection.execute(
            "SELECT id, revision, current_analysis_id FROM video_cases ORDER BY id"
        ).fetchall()
        before_analyses = connection.execute(
            "SELECT id, case_id, status FROM case_analyses ORDER BY id"
        ).fetchall()

    preview = _card21g_repair_envelope(_card21g_repair_process(runtime), "PREVIEW")
    assert preview["replayed"] is False
    assert preview["result"] == {
        "eligible_count": 20,
        "inserted_revision_count": 0,
        "existing_revision_count": 0,
    }
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        assert connection.execute(
            "SELECT id, revision, current_analysis_id FROM video_cases ORDER BY id"
        ).fetchall() == before_cases

    apply = _card21g_repair_envelope(_card21g_repair_process(runtime, "--apply"), "SUCCESS")
    assert apply["replayed"] is False
    assert apply["result"] == {
        "eligible_count": 20,
        "inserted_revision_count": 20,
        "existing_revision_count": 0,
    }
    with sqlite3.connect(target) as connection:
        revisions = connection.execute(
            "SELECT id, case_id, revision_no, before_json, reason, actor_user_id "
            "FROM case_revisions ORDER BY case_id"
        ).fetchall()
        assert len(revisions) == 20
        for revision_id, case_id, revision_no, before_json, reason, actor in revisions:
            assert re.fullmatch(r"[0-9a-f]{32}", revision_id)
            assert revision_no == 1
            assert before_json == "{}"
            assert reason == "历史首版补录"
            assert actor == "system-case-ingestion-v1"
        assert connection.execute(
            "SELECT COUNT(*) FROM users WHERE id='system-case-ingestion-v1'"
        ).fetchone()[0] == 1
        # 旧案例/分析/采集时间原值保持
        assert connection.execute(
            "SELECT id, revision, current_analysis_id FROM video_cases ORDER BY id"
        ).fetchall() == before_cases
        assert connection.execute(
            "SELECT id, case_id, status FROM case_analyses ORDER BY id"
        ).fetchall() == before_analyses

    replay = _card21g_repair_envelope(_card21g_repair_process(runtime, "--apply"), "SUCCESS")
    assert replay["replayed"] is True
    assert replay["result"] == {
        "eligible_count": 0,
        "inserted_revision_count": 0,
        "existing_revision_count": 20,
    }
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 20


def test_card21g_repair_rejects_unrecoverable_revision(
    card21g_repair_runtime: dict[str, Any],
) -> None:
    """revision>1 缺当前修订整体 revision_conflict，0 补行。"""
    runtime = card21g_repair_runtime
    target = runtime["target"]
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "UPDATE video_cases SET revision=2 WHERE id='card21g-case-15'"
        )
    failed = _card21g_repair_envelope(_card21g_repair_process(runtime, "--apply"), "FAILED", 2)
    assert failed["error"]["code"] == "revision_conflict"
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 0


@pytest.mark.parametrize(
    "variant",
    [
        "missing_target",
        "wrong_head",
        "stub_marker",
        "stub_id",
        "target_hardlink",
        "manifest_hardlink",
        "manifest_database",
        "manifest_sidecar",
        "stub_directory",
        "manifest_marker",
        "target_symlink",
        "manifest_symlink",
        "target_junction",
        "manifest_junction",
        "missing_manifest",
        "outside_directory",
    ],
)
def test_card21h_seed_rejects_unsafe_path(card21h_runtime: dict[str, Any], variant: str) -> None:
    """拒绝全部不安全路径形状，链接失败也不触碰正式数据库。"""
    r = card21h_runtime
    target, manifest = r["target"], r["manifest"]
    if variant == "missing_target":
        target.unlink()
    elif variant == "wrong_head":
        with sqlite3.connect(target) as c:
            c.execute("UPDATE alembic_version SET version_num='0001_init'")
    elif variant == "stub_marker":
        (target.parent / "DEV_STUB_ONLY").write_text("测试桩标记", encoding="utf-8")
    elif variant == "stub_id":
        with sqlite3.connect(target) as c:
            c.execute(
                "INSERT INTO "
                "video_cases(id,platform,external_id,canonical_url,title,coll"
                "ected_at,content_hash) "
                "VALUES('dev-stub-fixture','bilibili','fixture','"
                "https://fixture.invalid/stub','测试', '2026-01-01','fixture')"
            )
    elif variant in ("target_hardlink", "manifest_hardlink"):
        os.link(target if variant == "target_hardlink" else manifest, r["root"] / "alias-file")
    elif variant == "manifest_database":
        r["manifest"] = target
    elif variant == "manifest_sidecar":
        r["manifest"] = Path(f"{target}-wal")
        r["manifest"].write_text(json.dumps(r["content"], ensure_ascii=False), encoding="utf-8")
    elif variant in ("stub_directory", "manifest_marker", "outside_directory", "manifest_junction"):
        folder = target.parent / (
            "dev-llm-stub" if variant == "stub_directory" else "fixture-source"
        )
        folder.mkdir()
        moved = folder / "manifest.json"
        manifest.rename(moved)
        r["manifest"] = moved
        if variant == "manifest_marker":
            (folder / "DEV_STUB_ONLY").write_text("测试桩标记", encoding="utf-8")
        if variant == "manifest_junction":
            alias = r["root"] / "junction"
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias), str(folder)],
                capture_output=True,
                check=True,
            )
            r["manifest"] = alias / "manifest.json"
    elif variant == "missing_manifest":
        manifest.unlink()
    elif variant == "target_junction":
        folder = r["root"] / "actual-data"
        target.parent.rename(folder)
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(target.parent), str(folder)],
            capture_output=True,
            check=True,
        )
    else:
        path = target if variant == "target_symlink" else manifest
        moved = path.with_name("actual-" + path.name)
        path.rename(moved)
        # Windows非开发者模式也可通过联接覆盖父链；文件符号链接用真实API尝试。
        try:
            path.symlink_to(moved)
        except OSError:
            folder = r["root"] / "link-source"
            folder.mkdir()
            moved.rename(folder / path.name)
            alias = r["root"] / "link-alias"
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(alias), str(folder)],
                capture_output=True,
                check=True,
            )
            if variant == "manifest_symlink":
                r["manifest"] = alias / path.name
            else:
                target.parent.rename(r["root"] / "old-data")
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(target.parent), str(folder)],
                    capture_output=True,
                    check=True,
                )
    payload = _card21h_envelope(_card21h_process(r, "--apply"), "FAILED", 2)
    assert payload["error"]["code"] == "invalid_config_value"
    if variant == "missing_target":
        assert not target.exists()


@pytest.mark.parametrize(
    "variant", ["non_utf8", "duplicate_key", "unknown_field", "broken_json", "approval_missing"]
)
def test_card21h_seed_rejects_manifest_format(
    card21h_runtime: dict[str, Any], variant: str
) -> None:
    """真文件解码/重复键/未知字段/坏JSON/缺审批均在写之前拒绝并脱敏。"""
    r = card21h_runtime
    if variant == "non_utf8":
        r["manifest"].write_text("诱饵密码", encoding="utf-16")
    elif variant == "duplicate_key":
        r["manifest"].write_text('{"version":"baseline-v1","version":"诱饵密码"}', encoding="utf-8")
    elif variant == "broken_json":
        r["manifest"].write_text("{诱饵密码", encoding="utf-8")
    else:
        content = dict(r["content"])
        if variant == "unknown_field":
            content["秘密原文"] = "诱饵token"
        else:
            del content["approval"]
        r["manifest"].write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    with sqlite3.connect(r["target"]) as c:
        before = tuple(c.iterdump())
    payload = _card21h_envelope(_card21h_process(r, "--apply"), "FAILED", 2)
    assert payload["error"]["code"] == "invalid_config_value"
    with sqlite3.connect(r["target"]) as c:
        assert tuple(c.iterdump()) == before


@pytest.mark.parametrize("data_path", ["data", "data/dev-llm-stub", "other", "./data"])
def test_card21h_seed_env_strings_without_llm(
    card21h_runtime: dict[str, Any], data_path: str
) -> None:
    """真实环境路径单独校验；dotenv诱饵和无效Provider配置均不进入维护路径。"""
    r = card21h_runtime
    r["env"].update(DATA_PATH=data_path, LLM_PROVIDER="disabled")
    (r["root"] / ".env").write_text(
        "DATA_PATH=data/dev-llm-stub\nLLM_API_KEY=诱饵token\nJWT_SECRET=诱饵密码\n",
        encoding="utf-8",
    )
    process = _card21h_process(r, "--apply")
    payload = _card21h_envelope(
        process, "SUCCESS" if data_path == "data" else "FAILED", 0 if data_path == "data" else 2
    )
    if data_path != "data":
        assert payload["error"]["code"] == "invalid_config_value"
    with sqlite3.connect(r["target"]) as c:
        assert [
            c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("model_calls", "usage_events", "job_runs")
        ] == [0, 0, 0]
        assert c.execute("SELECT COUNT(*) FROM content_categories").fetchone()[0] == (
            1 if data_path == "data" else 0
        )


@pytest.mark.parametrize(
    "argv",
    [
        ["seed-baseline"],
        ["seed-baseline", "--manifest", "fixture.json", "--reset"],
        ["seed-baseline", "--manifest", "fixture.json", "--target", "other"],
        ["seed-baseline", "--manifest", "fixture.json", "--now", "2026-01-01"],
    ],
)
def test_card21h_seed_parse_errors_keep_stdout_empty(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """追加新入口的禁止参数矩阵，保留既有解析断言。"""
    assert real_data.run_command(argv) == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("failure", ["driver", "value_error", "changed_manifest"])
def test_card21h_seed_cli_failure_rolls_back_and_sanitizes(
    card21h_runtime: dict[str, Any],
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """新入口诚实映射未知异常，写前二次指纹检查拒绝清单变化。"""
    r = card21h_runtime
    if failure == "driver":
        with sqlite3.connect(r["target"]) as c:
            c.execute(
                "CREATE TRIGGER fixture_fail BEFORE INSERT ON psych_terms BEGIN "
                "SELECT RAISE(ABORT,'诱饵密码 诱饵token 秘密原文'); END"
            )
    else:
        # 故障注入仍在真实SQL之前/之间；不替换run_command与仓储正常路径。
        if failure == "value_error":
            from app.repositories import baseline_seeding

            original = baseline_seeding.ensure_system_actor

            def fail(connection: Any, *, created_at: datetime) -> str:
                """先写真实系统人，再抛非领域错误以检查整个事务回滚。"""
                original(connection, created_at=created_at)
                raise ValueError("诱饵密码 诱饵token 秘密原文")

            monkeypatch.setattr(baseline_seeding, "ensure_system_actor", fail)
        else:
            original_read = Path.read_bytes
            state = {"reads": 0}

            def changed(path: Path) -> bytes:
                """只在清单第二次读取时模拟外部内容变化。"""
                raw = original_read(path)
                if path == r["manifest"]:
                    state["reads"] += 1
                    if state["reads"] > 1:
                        return raw + b" "
                return raw

            monkeypatch.setattr(Path, "read_bytes", changed)
    with sqlite3.connect(r["target"]) as c:
        before = tuple(c.iterdump())
    code = real_data.run_command(["seed-baseline", "--manifest", str(r["manifest"]), "--apply"])
    captured = capsys.readouterr()
    p = subprocess.CompletedProcess([], code, captured.out, captured.err)
    payload = _card21h_envelope(p, "FAILED", 2 if failure == "changed_manifest" else 1)
    assert payload["error"]["code"] == (
        "invalid_config_value" if failure == "changed_manifest" else "internal_error"
    )
    with sqlite3.connect(r["target"]) as c:
        assert tuple(c.iterdump()) == before


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 10, 13, 7, 16, tzinfo=UTC),
        datetime(2026, 10, 18, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 10, 19, tzinfo=UTC),
    ],
)
def test_weekly_publish_uses_agent_clock_current_monday_and_28_days(
    slice_d_runtime: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    now: datetime,
) -> None:
    """输入周不决定发布窗；09使用本周一与前28天，computed_at在本周内。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    _weekly_revision_parent(slice_d_runtime["target"])
    slice_d_runtime["clock"]["now"] = now
    observed = []
    original = WeeklyLexiconRepository.publish_statistics_set

    def publish_spy(self: WeeklyLexiconRepository, command: Any) -> Any:
        observed.append(command)
        return original(self, command)

    monkeypatch.setattr(WeeklyLexiconRepository, "publish_statistics_set", publish_spy)
    assert real_data.run_command(["weekly", "--week-start", "2026-10-05"]) == 0
    envelope = _slice_d_output(capsys)
    assert envelope["result"]["statistics_set_id"]
    command = observed[0]
    monday = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    assert command.window_end == monday
    assert command.window_start == monday - timedelta(days=28)
    assert len(command.snapshots) == 4
    assert all(
        monday <= item.computed_at < monday + timedelta(days=7) for item in command.snapshots
    )
    assert all(item.computed_at == now for item in command.snapshots)
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        created_at = datetime.fromisoformat(
            connection.execute("SELECT created_at FROM statistics_sets").fetchone()[0]
        )
        assert monday <= created_at < monday + timedelta(days=7)


def test_weekly_failed_without_force_stops_and_force_reuses_task(
    slice_d_runtime: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """发布领域失败保留输入/步骤；无force零写，force复用原任务与冻结输入。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    _weekly_revision_parent(slice_d_runtime["target"])
    original = WeeklyLexiconRepository.publish_statistics_set

    def fail_publish(self: WeeklyLexiconRepository, command: Any) -> Any:
        raise DomainError("statistics_publish_conflict")

    monkeypatch.setattr(WeeklyLexiconRepository, "publish_statistics_set", fail_publish)
    args = ["weekly", "--week-start", "2026-10-05"]
    assert real_data.run_command(args) == 2
    failed = _slice_d_output(capsys)
    assert failed["error"]["code"] == "statistics_publish_conflict"
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert (
            connection.execute("SELECT status FROM weekly_lexicon_runs").fetchone()[0] == "FAILED"
        )
        before = tuple(connection.iterdump())
    slice_d_runtime["calls"].clear()
    assert real_data.run_command(args) == 2
    replay = _slice_d_output(capsys)
    assert replay["status"] == "FAILED" and replay["replayed"] is False
    assert slice_d_runtime["calls"] == []
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == before
    monkeypatch.setattr(WeeklyLexiconRepository, "publish_statistics_set", original)
    assert real_data.run_command(args + ["--force-retry-failed"]) == 0
    resumed = _slice_d_output(capsys)
    assert resumed["result"]["run_id"] == failed["result"]["run_id"]
    assert resumed["result"]["job_id"] == failed["result"]["job_id"]


def test_weekly_stale_current_revision_stops_before_agent_writes(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """SQL核验目标revision；09没有revision谓词，CLI必须前置停报。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        connection.execute("UPDATE video_cases SET revision=4")
        before = tuple(connection.iterdump())
    assert real_data.run_command(["weekly", "--week-start", "2026-10-05"]) == 2
    assert _slice_d_output(capsys)["error"]["code"] == "revision_conflict"
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == before


def test_weekly_missing_revision_parent_preserves_existing_fk_failure(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """缺当前修订行时周批按领域错 revision_conflict 停报，不补行、不伪造发布。"""
    assert real_data.run_command(["analyze-pending"]) == 0
    _slice_d_output(capsys)
    assert real_data.run_command(["weekly", "--week-start", "2026-10-05"]) == 2
    envelope = _slice_d_output(capsys)
    assert envelope["error"]["code"] == "revision_conflict"
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert connection.execute("SELECT COUNT(*) FROM statistics_sets").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 0
        assert (
            connection.execute("SELECT status FROM weekly_lexicon_runs").fetchone()[0] == "FAILED"
        )


def test_weekly_empty_members_are_reported_as_unmet_stage(
    slice_d_runtime: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """09允许空输入落空集合，但CLI不能把缺成员报为目标达成。"""
    assert real_data.run_command(["weekly", "--week-start", "2026-10-05"]) == 2
    envelope = _slice_d_output(capsys)
    assert envelope["status"] == "FAILED"
    assert envelope["error"]["code"] == "published_statistics_not_found"


@pytest.mark.parametrize("argv", [["analyze-pending"], ["weekly", "--week-start", "2026-10-05"]])
@pytest.mark.parametrize("bad_config", ["missing_key", "disabled", "none", "bad_price"])
def test_slice_d_requires_real_provider_and_credentials_without_stub_fallback(
    slice_d_runtime: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    bad_config: str,
) -> None:
    """缺key、禁用provider、无key模式或缺费率全部前置拒绝，不降级开发桩。"""
    if bad_config == "missing_key":
        monkeypatch.delenv("LLM_API_KEY")
    elif bad_config == "disabled":
        monkeypatch.setenv("LLM_PROVIDER", "disabled")
    elif bad_config == "none":
        monkeypatch.setenv("LLM_API_KEY_SOURCE", "none")
        monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9999/v1")
    else:
        monkeypatch.delenv("LLM_PRICE_SOURCE")
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        before = tuple(connection.iterdump())
    assert real_data.run_command(argv) == 2
    assert _slice_d_output(capsys)["error"]["code"] == "invalid_config_value"
    assert slice_d_runtime["calls"] == []
    assert not (slice_d_runtime["root"] / "data" / "dev-llm-stub").exists()
    with sqlite3.connect(slice_d_runtime["target"]) as connection:
        assert tuple(connection.iterdump()) == before


def test_card21g_import_generates_revisions_without_extending_source_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """import 每个新案例派生一条真实首版修订，TABLES 仍为四来源表，不扩源。"""
    root = make_runtime_root(tmp_path)
    monkeypatch.setattr(real_data, "PROJECT_ROOT", root)
    assert real_data.run_command(["init"]) == 0
    capsys.readouterr()
    source = root / "data" / "card21g-import"
    source.mkdir()
    create_test_source(source / "cases.sqlite3")
    target = root / "data" / "cases.sqlite3"

    # preview：零目标业务写，不建修订或系统人
    assert real_data.run_command(["import", "--source", str(source)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "PREVIEW"
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0

    # apply：四表各 1 行 + 一条首版修订 + 一个系统人
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["result"]["delta"] == {table: 1 for table in real_data.TABLES}
    assert set(real_data.TABLES) == {"video_cases", "video_tags", "video_comments", "transcript_segments"}
    with sqlite3.connect(target) as connection:
        revisions = connection.execute(
            "SELECT id, case_id, revision_no, before_json, after_json, reason, actor_user_id, "
            "created_at FROM case_revisions WHERE case_id='case-test-1'"
        ).fetchall()
        assert len(revisions) == 1
        revision_id, rev_case, rev_no, before, after, reason, actor, created_at = revisions[0]
        assert re.fullmatch(r"[0-9a-f]{32}", revision_id)
        assert (rev_case, rev_no) == ("case-test-1", 1)
        assert before == "{}"
        assert reason == "首次入库"
        assert actor == "system-case-ingestion-v1"
        snapshot = json.loads(after)
        assert snapshot["title"] == "测试案例"
        assert snapshot["tags"] == ["标签"]
        assert snapshot["revision"] == 1
        assert created_at is not None
        actor_row = connection.execute(
            "SELECT role, status FROM users WHERE id='system-case-ingestion-v1'"
        ).fetchone()
        assert actor_row == ("USER", "disabled")

    # replay：修订 id/快照/created_at 不变，0 新增
    first_revision = revisions[0]
    assert real_data.run_command(["import", "--source", str(source), "--apply"]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["replayed"] is True
    with sqlite3.connect(target) as connection:
        assert connection.execute(
            "SELECT id, before_json, after_json, created_at FROM case_revisions "
            "WHERE case_id='case-test-1'"
        ).fetchall() == [(first_revision[0], first_revision[3], first_revision[4], first_revision[7])]
        assert connection.execute("SELECT COUNT(*) FROM case_revisions").fetchone()[0] == 1
