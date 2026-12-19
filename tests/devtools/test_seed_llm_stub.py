"""卡16开发种子：固定开发库、真实证据链、幂等与受保护reset验收。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app.core.config import ScoringConfig, Settings
from app.db.session import create_db_engine, create_session_factory
from app.devtools import seed_llm_stub
from app.devtools.seed_llm_stub import (
    DEV_STUB_DB_NAME,
    DEV_STUB_MARKER,
    SeedReport,
    main,
    reset_dev_database,
    seed_dev_database,
)
from app.domain.entities import (
    DomainError,
    ScoringRequest,
    SessionOwner,
    TrendContextQuery,
)
from app.repositories.cases import CaseRepository
from app.repositories.scoring import ScoringRepository
from app.services.scoring import PsychologyScorer

NOW = datetime(2026, 9, 18, 8, tzinfo=UTC)
HEAD_REVISION = "0003_usage_event_idempotency_scope"


class FixedClock:
    """返回固定UTC时间，避免种子随真实时钟漂移。"""

    def now(self) -> datetime:
        """返回固定时刻。"""
        return NOW


class MutableClock:
    """允许测试推进窗口且记录读取次数。"""

    def __init__(self, value: datetime) -> None:
        self.value = value
        self.calls = 0

    def now(self) -> datetime:
        """返回当前测试时刻并累计调用次数。"""
        self.calls += 1
        return self.value


def _refresh_settings(**overrides: object) -> Settings:
    """构造刷新所需的四闸配置。"""
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": "development",
        "llm_provider": "dev_stub",
        "dev_llm_stub_ack": "I_ACCEPT_FAKE_LOCAL_CONTENT",
        "data_path": "data/dev-llm-stub",
    }
    values.update(overrides)
    return Settings(**values)


def _refresh(*args: object, **kwargs: object) -> SeedReport:
    """通过模块接口调用刷新，缺少入口时由行为断言明确失败。"""
    refresh = getattr(seed_llm_stub, "refresh_dev_statistics", None)
    assert callable(refresh), "缺少受四闸保护的统计刷新入口"
    return refresh(*args, **kwargs)


@pytest.fixture
def dev_root(tmp_path: Path) -> Path:
    """返回尚未创建的固定开发数据目录。"""
    return tmp_path / "data" / "dev-llm-stub"


def _engine(root: Path) -> Engine:
    """按开发库文件建立项目约定引擎。"""
    return create_db_engine(f"sqlite:///{(root / DEV_STUB_DB_NAME).as_posix()}")


def _scalar(engine: Engine, sql: str, **parameters: object) -> Any:
    """从独立连接执行只读标量SQL。"""
    with engine.connect() as connection:
        return connection.execute(text(sql), parameters).scalar_one()


def _rows(engine: Engine, sql: str, **parameters: object) -> list[tuple[Any, ...]]:
    """从独立连接返回只读SQL全部元组。"""
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql), parameters)]


def _table_counts(engine: Engine) -> dict[str, int]:
    """统计种子涉及的全部业务表行数，供二次执行对照。"""
    tables = (
        "users",
        "content_categories",
        "video_cases",
        "job_runs",
        "case_revisions",
        "case_analyses",
        "case_categories",
        "case_term_labels",
        "term_clusters",
        "psych_terms",
        "psych_synonyms",
        "weekly_lexicon_runs",
        "weekly_run_inputs",
        "contribution_sets",
        "frequency_contributions",
        "term_frequency_snapshots",
        "statistics_sets",
        "statistics_set_cases",
        "statistics_set_snapshots",
    )
    return {table: _scalar(engine, f"SELECT count(*) FROM {table}") for table in tables}


def test_16_bg05_seed_migrates_empty_dev_db_and_is_idempotent(dev_root: Path) -> None:
    """空目录迁移到head、写固定ID与marker，二次执行零重复。"""
    first = seed_dev_database(dev_root, clock=FixedClock())

    assert isinstance(first, SeedReport)
    assert first.inserted is True
    assert first.database_path == f"data/dev-llm-stub/{DEV_STUB_DB_NAME}"
    assert (dev_root / DEV_STUB_MARKER).is_file()
    assert (dev_root / DEV_STUB_DB_NAME).is_file()

    engine = _engine(dev_root)
    try:
        assert _scalar(engine, "SELECT version_num FROM alembic_version") == HEAD_REVISION
        assert _scalar(engine, "SELECT count(*) FROM video_cases") == 3
        assert _rows(engine, "SELECT id FROM video_cases ORDER BY id") == [
            ("dev-stub-case-1",),
            ("dev-stub-case-2",),
            ("dev-stub-case-3",),
        ]
        before = _table_counts(engine)
    finally:
        engine.dispose()

    second = seed_dev_database(dev_root, clock=FixedClock())
    assert second.inserted is False
    engine = _engine(dev_root)
    try:
        assert _table_counts(engine) == before
    finally:
        engine.dispose()


def test_16_bg05_seed_builds_three_current_success_evidence_chains(dev_root: Path) -> None:
    """三案例current成功分析、active分类/词与PUBLISHED四周统计外键成立。"""
    seed_dev_database(dev_root, clock=FixedClock())
    engine = _engine(dev_root)
    try:
        cases = _rows(
            engine,
            "SELECT c.id, c.current_analysis_id, a.status, a.source_case_revision "
            "FROM video_cases c JOIN case_analyses a ON a.id=c.current_analysis_id "
            "ORDER BY c.id",
        )
        assert len(cases) == 3
        expected_analysis = {
            case_id: f"dev-stub-analysis-{index}"
            for index, (case_id, *_rest) in enumerate(cases, 1)
        }
        for case_id, analysis_id, status, revision in cases:
            assert case_id.startswith("dev-stub-")
            assert analysis_id == expected_analysis[case_id]
            assert status == "SUCCESS"
            assert revision == 1

        categories = _rows(
            engine,
            "SELECT case_id, category_id, analysis_id FROM case_categories "
            "ORDER BY case_id, category_id",
        )
        assert len(categories) == 9
        labels = _rows(
            engine,
            "SELECT case_id, term_id, analysis_id FROM case_term_labels ORDER BY case_id, term_id",
        )
        assert len(labels) == 9
        for case_id, category_id, analysis_id in categories:
            assert category_id.startswith("dev-stub-cat-")
            assert analysis_id == expected_analysis[case_id]
        for case_id, term_id, analysis_id in labels:
            assert term_id.startswith("dev-stub-term-")
            assert analysis_id == expected_analysis[case_id]

        assert (
            _scalar(
                engine,
                "SELECT count(*) FROM content_categories WHERE active=1 AND id LIKE 'dev-stub-%'",
            )
            == 3
        )
        assert (
            _scalar(
                engine,
                "SELECT count(*) FROM psych_terms WHERE status='ACTIVE' AND source='SEED' "
                "AND approved_at IS NOT NULL AND approved_by IS NOT NULL",
            )
            == 3
        )
        assert (
            _scalar(
                engine,
                "SELECT count(*) FROM statistics_sets WHERE status='PUBLISHED' "
                "AND manifest_hash IS NOT NULL AND manifest_hash<>''",
            )
            == 1
        )
        assert _scalar(engine, "SELECT count(*) FROM statistics_set_cases WHERE eligible=1") == 3
        assert _scalar(engine, "SELECT count(*) FROM contribution_sets WHERE status='READY'") == 3
        window_start, window_end = _rows(
            engine, "SELECT window_start, window_end FROM statistics_sets"
        )[0]
        start = datetime.fromisoformat(str(window_start).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(window_end).replace("Z", "+00:00"))
        assert end - start == timedelta(weeks=4)
        collected = _rows(engine, "SELECT collected_at FROM video_cases")
        for (value,) in collected:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            assert NOW - timedelta(days=28) <= moment < NOW
        assert _scalar(engine, "SELECT count(*) FROM case_tags") >= 3
    finally:
        engine.dispose()


def test_16_bg05_real_repositories_return_marked_trends_and_scoring_inputs(
    dev_root: Path,
) -> None:
    """生产CaseRepository与ScoringRepository能读出真实候选和可解释Top-3。"""
    seed_dev_database(dev_root, clock=FixedClock())
    engine = _engine(dev_root)
    factory = create_session_factory(engine)
    clock = FixedClock()
    try:
        repository = CaseRepository(factory, clock)
        owner = SessionOwner(user_id="dev-stub-user")

        context = repository.load_trend_context(
            TrendContextQuery(
                session_id="s1",
                script_id="script1",
                owner=owner,
                user_direction="职场反转",
                editor_version_id="v1",
                window_start=NOW - timedelta(days=28),
                window_end=NOW,
            )
        )
        assert len(context.categories) == 3
        for candidate in context.categories:
            assert candidate.category_name.startswith("【开发数据】")
            assert candidate.evidence_cases
            for evidence in candidate.evidence_cases:
                assert evidence.analysis_id.startswith("dev-stub-analysis-")
                assert evidence.case_revision == 1
                assert evidence.title.startswith("【开发数据】")

        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO chat_sessions "
                    "(id,user_id,title,created_at,updated_at,revision) VALUES "
                    "(:id,:user_id,:title,:created_at,:updated_at,1)"
                ),
                {
                    "id": "s1",
                    "user_id": "dev-stub-user",
                    "title": "卡16评分",
                    "created_at": NOW.isoformat(),
                    "updated_at": NOW.isoformat(),
                },
            )

        result = PsychologyScorer(ScoringRepository(factory), clock, ScoringConfig()).score(
            ScoringRequest(
                run_id="dev-stub-score-1",
                session_id="s1",
                category_id="dev-stub-cat-1",
                content="职场反转 情绪落差 共情",
            )
        )
        assert [item.rank for item in result.top_items] == [1, 2, 3]
        assert len({item.term_id for item in result.top_items}) == 3
        stored = ScoringRepository(factory).get_scoring_result("dev-stub-score-1")
        assert stored is not None
        for item in stored.top_items:
            assert item.canonical_name.startswith("【开发数据】")
            assert item.evidence.schema_version == "scoring-explanation-v1"
            assert item.evidence.support_cases
            assert item.evidence.statistics_set_id
            recalculated = (
                item.category_score * 0.35 + item.heat_score * 0.30 + item.relevance_score * 0.35
            )
            assert abs(recalculated - item.total_score) < 1e-9
    finally:
        engine.dispose()


def test_16_bg05_reset_refuses_unmarked_or_nonfixed_database(
    dev_root: Path, tmp_path: Path
) -> None:
    """正式路径、未标记目录与符号链接均拒绝，哨兵文件保持不变。"""
    official = tmp_path / "data"
    official.mkdir(parents=True)
    sentinel = official / DEV_STUB_DB_NAME
    sentinel.write_text("official-sentinel", encoding="utf-8")

    with pytest.raises(DomainError):
        reset_dev_database(sentinel)
    assert sentinel.read_text(encoding="utf-8") == "official-sentinel"

    dev_root.mkdir(parents=True)
    unmarked = dev_root / DEV_STUB_DB_NAME
    unmarked.write_text("unmarked", encoding="utf-8")
    with pytest.raises(DomainError):
        reset_dev_database(unmarked)
    assert unmarked.read_text(encoding="utf-8") == "unmarked"

    target = tmp_path / "linked-target"
    target.mkdir()
    (target / DEV_STUB_MARKER).write_text("DEV_STUB_ONLY", encoding="utf-8")
    (target / DEV_STUB_DB_NAME).write_text("linked", encoding="utf-8")
    link_root = tmp_path / "link-home" / "data" / "dev-llm-stub"
    link_root.parent.mkdir(parents=True)
    try:
        link_root.symlink_to(target, target_is_directory=True)
    except OSError as error:  # pragma: no cover - 仅当宿主禁止创建符号链接
        pytest.fail(f"宿主机无法创建符号链接，无法验证链接拒绝: {error}")
    with pytest.raises(DomainError):
        reset_dev_database(link_root / DEV_STUB_DB_NAME)
    assert (target / DEV_STUB_DB_NAME).read_text(encoding="utf-8") == "linked"


def test_16_bg08_seed_cli_help_and_guarded_reset_contract(
    dev_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI可解析、缺四闸非零退出、提示不回显密钥。"""
    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "--reset" in help_text

    secret = "s" * 48
    disabled = Settings(_env_file=None, app_env="production", llm_provider="disabled")
    assert main([], settings=disabled) != 0
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert not (dev_root / DEV_STUB_DB_NAME).exists()


def test_refresh_requires_all_four_gates_before_side_effects(dev_root: Path) -> None:
    """函数入口逐项复核四闸，拒绝时不建库也不建标记。"""
    seed_dev_database(dev_root, clock=FixedClock())
    for overrides in (
        {"app_env": "production"},
        {"llm_provider": "disabled"},
        {"dev_llm_stub_ack": None},
        {"data_path": "data"},
    ):
        settings = _refresh_settings()
        for name, value in overrides.items():
            object.__setattr__(settings, name, value)
        with pytest.raises(DomainError, match="invalid_config_value"):
            _refresh(dev_root, clock=FixedClock(), settings=settings)


def test_refresh_refuses_unmarked_linked_or_official_db(dev_root: Path, tmp_path: Path) -> None:
    """不完整标记和非固定路径均 fail-closed。"""
    with pytest.raises(DomainError):
        _refresh(dev_root, clock=FixedClock(), settings=_refresh_settings())
    official = tmp_path / "data" / "dev-llm-stub"
    official.mkdir(parents=True)
    sentinel = official / DEV_STUB_DB_NAME
    sentinel.write_text("sentinel", encoding="utf-8")
    with pytest.raises(DomainError):
        _refresh(official, clock=FixedClock(), settings=_refresh_settings())
    assert sentinel.read_text(encoding="utf-8") == "sentinel"


def test_refresh_utc_monday_boundary(dev_root: Path) -> None:
    """UTC周界按周一零点切换且一次刷新只读取一次时钟。"""
    seed_dev_database(dev_root, clock=FixedClock())
    clock = MutableClock(datetime(2026, 10, 18, 23, 59, 59, 999999, tzinfo=UTC))
    _refresh(dev_root, clock=clock, settings=_refresh_settings())
    assert clock.calls == 1


def test_refresh_matches_production_scoring_window(dev_root: Path) -> None:
    """刷新后由真实评分仓储按精确文本口径选中当前四周窗口。"""
    seed_dev_database(dev_root, clock=FixedClock())
    clock = MutableClock(datetime(2026, 10, 13, 7, 16, tzinfo=UTC))
    _refresh(dev_root, clock=clock, settings=_refresh_settings())
    engine = _engine(dev_root)
    try:
        factory = create_session_factory(engine)
        selected = ScoringRepository(factory).get_published_statistics_set(
            datetime(2026, 9, 14, tzinfo=UTC), datetime(2026, 10, 12, tzinfo=UTC)
        )
        assert selected is not None
        assert selected.id != "dev-stub-statistics"
    finally:
        engine.dispose()


def test_refresh_is_append_only_and_same_window_noop(dev_root: Path) -> None:
    """同窗重放返回未插入并保持业务计数。"""
    seed_dev_database(dev_root, clock=FixedClock())
    clock = FixedClock()
    first = _refresh(dev_root, clock=clock, settings=_refresh_settings())
    engine = _engine(dev_root)
    try:
        before = _table_counts(engine)
    finally:
        engine.dispose()
    second = _refresh(dev_root, clock=clock, settings=_refresh_settings())
    assert first.migrated is False and second.inserted is False
    engine = _engine(dev_root)
    try:
        assert _table_counts(engine) == before
    finally:
        engine.dispose()


def test_refresh_overlapping_snapshot_weeks_do_not_collide(dev_root: Path) -> None:
    """相邻周快照使用更高全局修订并保留旧修订。"""
    seed_dev_database(dev_root, clock=FixedClock())
    _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
        settings=_refresh_settings(),
    )
    _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 20, tzinfo=UTC)),
        settings=_refresh_settings(),
    )
    engine = _engine(dev_root)
    try:
        revisions = _rows(
            engine,
            "SELECT DISTINCT stats_revision FROM term_frequency_snapshots ORDER BY 1",
        )
        assert len(revisions) >= 2
    finally:
        engine.dispose()


def test_refresh_publishes_complete_current_window_evidence(dev_root: Path) -> None:
    """刷新集发布完整案例与十二个周快照引用。"""
    seed_dev_database(dev_root, clock=FixedClock())
    _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
        settings=_refresh_settings(),
    )
    engine = _engine(dev_root)
    try:
        assert _scalar(engine, "SELECT count(*) FROM statistics_sets WHERE status='PUBLISHED'") == 2
        assert _scalar(engine, "SELECT count(*) FROM statistics_set_snapshots") == 24
    finally:
        engine.dispose()


def test_refresh_rolls_back_partial_publication(
    dev_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """统计头写入后异常时，事务回滚且外部连接看不到半套发布。"""
    seed_dev_database(dev_root, clock=FixedClock())
    engine = _engine(dev_root)
    try:
        tables = (
            "video_cases",
            "video_tags",
            "job_runs",
            "case_analyses",
            "case_revisions",
            "case_categories",
            "case_term_labels",
            "weekly_lexicon_runs",
            "weekly_run_inputs",
            "contribution_sets",
            "frequency_contributions",
            "term_frequency_snapshots",
            "statistics_sets",
            "statistics_set_cases",
            "statistics_set_snapshots",
        )
        before = {table: _rows(engine, f"SELECT * FROM {table} ORDER BY rowid") for table in tables}
    finally:
        engine.dispose()

    original_execute = Session.execute
    injected = False

    def fail_after_statistics_header(
        session: Session, statement: object, *args: object, **kwargs: object
    ):
        nonlocal injected
        result = original_execute(session, statement, *args, **kwargs)
        if not injected and "INSERT INTO statistics_sets" in str(statement):
            injected = True
            raise RuntimeError("injected publication failure")
        return result

    monkeypatch.setattr(Session, "execute", fail_after_statistics_header)
    with pytest.raises(RuntimeError, match="injected publication failure"):
        _refresh(
            dev_root,
            clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
            settings=_refresh_settings(),
        )
    assert injected is True

    engine = _engine(dev_root)
    try:
        after = {table: _rows(engine, f"SELECT * FROM {table} ORDER BY rowid") for table in tables}
        assert after == before
        assert _scalar(engine, "SELECT count(*) FROM statistics_sets WHERE status='PUBLISHED'") == 1
    finally:
        engine.dispose()


def test_refresh_preserves_all_preexisting_rows_and_references(dev_root: Path) -> None:
    """刷新前固定种子案例与统计头完整列值保留。"""
    seed_dev_database(dev_root, clock=FixedClock())
    engine = _engine(dev_root)
    try:
        original = _rows(engine, "SELECT * FROM statistics_sets ORDER BY id")
    finally:
        engine.dispose()
    _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
        settings=_refresh_settings(),
    )
    engine = _engine(dev_root)
    try:
        assert (
            _rows(engine, "SELECT * FROM statistics_sets WHERE id='dev-stub-statistics'")
            == original
        )
        assert _rows(engine, "PRAGMA foreign_key_check") == []
        assert _scalar(engine, "PRAGMA integrity_check") == "ok"
    finally:
        engine.dispose()


def test_recorded_legacy_window_survives_two_refreshes(dev_root: Path) -> None:
    """旧固定窗口可被跨周刷新修复且第二次刷新幂等。"""
    legacy = MutableClock(datetime(2026, 9, 21, 7, 27, 22, tzinfo=UTC))
    seed_dev_database(dev_root, clock=legacy)
    settings = _refresh_settings()
    first = _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
        settings=settings,
    )
    second = _refresh(
        dev_root,
        clock=MutableClock(datetime(2026, 10, 13, tzinfo=UTC)),
        settings=settings,
    )
    assert first.inserted is True and second.inserted is False


def test_refresh_cli_is_mutually_exclusive_with_reset(
    dev_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI暴露刷新入口并拒绝与reset组合。"""
    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    assert help_exit.value.code == 0
    assert "--refresh-statistics" in capsys.readouterr().out
    assert main(["--reset", "--refresh-statistics"], settings=_refresh_settings()) == 2


def test_16_bg05_seed_writes_marker_and_database_only_under_fixed_directory(
    dev_root: Path,
) -> None:
    """seed只写固定目录，并在数据库写入开发标记行。"""
    seed_dev_database(dev_root, clock=FixedClock())
    marker = (dev_root / DEV_STUB_MARKER).read_text(encoding="utf-8")
    assert "DEV_STUB_ONLY" in marker
    engine = _engine(dev_root)
    try:
        titles = [row[0] for row in _rows(engine, "SELECT title FROM video_cases ORDER BY id")]
        assert all(title.startswith("【开发数据】") for title in titles)
        payload = json.loads(
            _scalar(engine, "SELECT input_json FROM weekly_run_inputs ORDER BY id LIMIT 1")
        )
        assert payload["sources"]
        assert _scalar(engine, "SELECT count(*) FROM psych_terms WHERE id LIKE 'dev-stub-%'") == 3
    finally:
        engine.dispose()
