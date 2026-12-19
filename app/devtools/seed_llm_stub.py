"""卡16开发种子CLI：固定开发库迁移、受保护reset与幂等真实证据链。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db import models
from app.db.session import create_db_engine, create_session_factory, session_scope
from app.domain.entities import DomainError, JobState, TermStatus
from app.domain.ports import ClockPort

DEV_STUB_MARKER = "DEV_STUB_ONLY"
DEV_STUB_DB_NAME = "cases.sqlite3"
# 与 app/core/config.py 的四闸常量保持一致；CLI 与应用都必须复核。
_DEV_STUB_DATA_PATH = "data/dev-llm-stub"
_MARK_DATA = "【开发数据】"
_USER_ID = "dev-stub-user"

_CATEGORIES = (
    ("dev-stub-cat-1", "反转"),
    ("dev-stub-cat-2", "职场"),
    ("dev-stub-cat-3", "情感"),
)
_TERMS = (
    ("dev-stub-term-1", "情绪共鸣"),
    ("dev-stub-term-2", "身份反转"),
    ("dev-stub-term-3", "情绪落差"),
)
_CASE_DOCUMENTS = (3, 2, 1)


@dataclass(frozen=True, slots=True)
class SeedReport:
    """报告一次seed的目标库、是否已迁移与是否真正插入。"""

    database_path: str
    migrated: bool
    inserted: bool


class _SystemClock:
    """CLI生产入口的UTC时钟。

    为什么不复用 `app.main.SystemClock`：导入组合根会执行应用级副作用
    （创建FastAPI与正式库引擎），CLI必须保持零副作用；此处只返回UTC当前时间。
    """

    def now(self) -> datetime:
        """返回带时区的当前UTC时间。"""
        return datetime.now(UTC)


def _reject_reparse(path: Path) -> None:
    """拒绝符号链接或目录联接，避免reset被重定向到正式库。"""
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.abspath(path)):
        raise DomainError("invalid_config_value")


def _assert_fixed_data_root(data_root: Path) -> None:
    """只接受形如 `.../data/dev-llm-stub` 的固定目录且不得是链接。"""
    if data_root.name != "dev-llm-stub" or data_root.parent.name != "data":
        raise DomainError("invalid_config_value")
    _reject_reparse(data_root)


def reset_dev_database(database_path: Path) -> None:
    """删除固定开发库及SQLite sidecar；任何其它路径或无标记目录立即拒绝。

    Args:
        database_path: 解析后的开发库文件路径，必须是 `<...>/data/dev-llm-stub/cases.sqlite3`。

    Raises:
        DomainError: 目录名不符、缺少 `DEV_STUB_ONLY` 标记或路径是链接。
    """
    data_root = database_path.parent
    _assert_fixed_data_root(data_root)
    if database_path.name != DEV_STUB_DB_NAME:
        raise DomainError("invalid_config_value")
    if not (data_root / DEV_STUB_MARKER).is_file():
        raise DomainError("invalid_config_value")
    _reject_reparse(database_path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(f"{database_path}{suffix}")
        if target.is_symlink():
            raise DomainError("invalid_config_value")
        target.unlink(missing_ok=True)


def _upgrade(database_url: str) -> None:
    """在显式URL上执行现有Alembic head，绝不猜测业务库路径。"""
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")


def seed_dev_database(
    data_root: Path,
    *,
    clock: ClockPort,
    reset: bool = False,
) -> SeedReport:
    """迁移并幂等填充固定开发库，返回本次执行报告。

    Args:
        data_root: 固定开发目录，必须形如 `.../data/dev-llm-stub`。
        clock: 提供全部落库时间的端口；本函数不读系统时钟。
        reset: 为True时先删除固定开发库及sidecar再重建。

    Returns:
        含逻辑库路径、迁移标记与是否插入新行的报告。

    Raises:
        DomainError: 目录不是固定开发目录、路径是链接或reset被拒。
    """
    _assert_fixed_data_root(data_root)
    database_path = data_root / DEV_STUB_DB_NAME
    if reset:
        reset_dev_database(database_path)
    data_root.mkdir(parents=True, exist_ok=True)
    marker = data_root / DEV_STUB_MARKER
    if not marker.is_file():
        marker.write_text(
            "DEV_STUB_ONLY\n# 本目录只允许 data/dev-llm-stub 的开发数据；禁止存放正式库。\n",
            encoding="utf-8",
        )

    database_url = f"sqlite:///{database_path.as_posix()}"
    _upgrade(database_url)
    engine = create_db_engine(database_url)
    try:
        inserted = _insert_development_rows(
            create_session_factory(engine), clock.now().astimezone(UTC)
        )
    finally:
        engine.dispose()
    logical_path = f"{_DEV_STUB_DATA_PATH}/{DEV_STUB_DB_NAME}"
    return SeedReport(database_path=logical_path, migrated=True, inserted=inserted)


def _insert_development_rows(factory: sessionmaker[Session], now: datetime) -> bool:
    """在一个事务内写入固定开发证据链；已存在时跳过并返回False。"""
    # 评分窗口与卡06 `_window` 一致：本周一为终点，向前四周。
    week_end = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    week_start = week_end - timedelta(weeks=4)
    statistics_week = week_end - timedelta(weeks=1)
    with session_scope(factory) as database:
        if database.get(models.StatisticsSet, "dev-stub-statistics") is not None:
            return False
        # 为什么：卡06 `_case_text` 读取 `case_tags`，而现有迁移只有 `video_tags`。
        # 该兼容视图只建在独立开发库内，供真实评分仓储拼支持案例文本，不触碰迁移与正式库。
        database.execute(
            text(
                "CREATE VIEW IF NOT EXISTS case_tags AS "
                "SELECT case_id, normalized_tag FROM video_tags"
            )
        )
        database.add(
            models.User(
                id=_USER_ID,
                normalized_email="dev-stub@example.invalid",
                password_hash="dev-stub-disabled-password",
                role="ADMIN",
                status="enabled",
                token_version=0,
                quota_enabled=False,
            )
        )
        for category_id, name in _CATEGORIES:
            database.add(
                models.ContentCategory(
                    id=category_id,
                    name=f"{_MARK_DATA}{name}",
                    definition=f"{_MARK_DATA}{name}开发分类",
                    active=True,
                )
            )
        for index, (_, name) in enumerate(_TERMS, start=1):
            database.add(
                models.TermCluster(
                    id=f"dev-stub-cluster-{index}",
                    representative_name=f"{_MARK_DATA}{name}",
                    normalized_key=f"dev-stub-normalized-{index}",
                    linked_term_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )
        database.flush()
        for index, (term_id, name) in enumerate(_TERMS, start=1):
            database.add(
                models.PsychTerm(
                    id=term_id,
                    canonical_name=f"{_MARK_DATA}{name}",
                    normalized_name=f"{_MARK_DATA}{name}",
                    definition=f"{_MARK_DATA}{name}开发词",
                    status=TermStatus.ACTIVE.value,
                    source="SEED",
                    cluster_id=f"dev-stub-cluster-{index}",
                    approved_at=now,
                    approved_by=_USER_ID,
                    created_at=now,
                )
            )
        database.flush()
        for index, (term_id, _) in enumerate(_TERMS, start=1):
            cluster = database.get(models.TermCluster, f"dev-stub-cluster-{index}")
            if cluster is not None:
                cluster.linked_term_id = term_id
            database.add(
                models.PsychSynonym(
                    id=f"dev-stub-synonym-{index}",
                    term_id=term_id,
                    alias=f"{_MARK_DATA}同义词{index}",
                    normalized_alias=f"dev-stub-alias-{index}",
                    created_at=now,
                )
            )
        database.flush()

        for index in range(1, 4):
            database.add(
                models.VideoCase(
                    id=f"dev-stub-case-{index}",
                    platform="dev_stub",
                    external_id=f"dev-stub-external-{index}",
                    canonical_url=f"https://dev-stub.invalid/case-{index}",
                    title=f"{_MARK_DATA}案例{index}",
                    description=f"{_MARK_DATA}案例{index}描述",
                    transcript=f"{_MARK_DATA}案例{index}字幕正文",
                    collected_at=now - timedelta(days=index),
                    views=100 - index * 10,
                    likes=30 - index * 5,
                    visible=True,
                    revision=1,
                    analysis_stale=False,
                    current_analysis_id=None,
                )
            )
            database.add(
                models.VideoTag(
                    case_id=f"dev-stub-case-{index}",
                    tag=f"{_MARK_DATA}标签{index}",
                    normalized_tag=f"{_MARK_DATA}标签{index}",
                )
            )
            database.add(
                models.JobRun(
                    id=f"dev-stub-job-{index}",
                    job_type="CASE_ANALYSIS",
                    idempotency_key=f"dev-stub-job-key-{index}",
                    status=JobState.SUCCESS.value,
                    scheduled_for=now,
                    attempt=1,
                    started_at=now,
                    finished_at=now,
                )
            )
        database.flush()

        for index in range(1, 4):
            database.add(
                models.CaseAnalysis(
                    id=f"dev-stub-analysis-{index}",
                    case_id=f"dev-stub-case-{index}",
                    summary=f"{_MARK_DATA}案例{index}分析摘要",
                    psychology_json="{}",
                    evidence_json="{}",
                    model_provider="dev_stub",
                    model_name="dev-stub",
                    prompt_version="dev-stub-v1",
                    input_hash=f"dev-stub-analysis-hash-{index}",
                    created_at=now,
                    version_no=1,
                    source_case_revision=1,
                    status=JobState.SUCCESS.value,
                    job_id=f"dev-stub-job-{index}",
                )
            )
        database.flush()
        for index in range(1, 4):
            case = database.get(models.VideoCase, f"dev-stub-case-{index}")
            if case is not None:
                case.current_analysis_id = f"dev-stub-analysis-{index}"
        database.flush()

        for index in range(1, 4):
            for category_id, _ in _CATEGORIES:
                database.add(
                    models.CaseCategory(
                        case_id=f"dev-stub-case-{index}",
                        category_id=category_id,
                        confidence=0.9,
                        source="LLM",
                        analysis_id=f"dev-stub-analysis-{index}",
                    )
                )
            for term_id, _ in _TERMS:
                database.add(
                    models.CaseTermLabel(
                        case_id=f"dev-stub-case-{index}",
                        term_id=term_id,
                        analysis_id=f"dev-stub-analysis-{index}",
                        confidence=0.9,
                        evidence_json="{}",
                        source="LLM",
                    )
                )
            database.add(
                models.CaseRevision(
                    id=f"dev-stub-revision-{index}",
                    case_id=f"dev-stub-case-{index}",
                    revision_no=1,
                    before_json="{}",
                    after_json="{}",
                    reason="DEV_STUB_SEED",
                    actor_user_id=_USER_ID,
                    created_at=now,
                )
            )
        database.flush()

        database.add(
            models.WeeklyLexiconRun(
                id="dev-stub-weekly-run",
                week_start=week_start,
                week_end=week_end,
                pipeline_version="lexicon-v1",
                status=JobState.SUCCESS.value,
                source_case_count=3,
                input_manifest_hash="dev-stub-manifest-hash",
                input_locked_at=now,
                started_at=now,
                finished_at=now,
                error=None,
            )
        )
        database.flush()
        for index in range(1, 4):
            payload = {
                "case_id": f"dev-stub-case-{index}",
                "sources": [
                    {
                        "source_type": "TRANSCRIPT",
                        "source_id": f"dev-stub-segment-{index}",
                        "field": "text",
                        "value": f"{_MARK_DATA}案例{index}字幕正文",
                    }
                ],
            }
            database.add(
                models.WeeklyRunInput(
                    id=f"dev-stub-input-{index}",
                    run_id="dev-stub-weekly-run",
                    case_id=f"dev-stub-case-{index}",
                    case_revision_id=f"dev-stub-revision-{index}",
                    analysis_id=f"dev-stub-analysis-{index}",
                    input_json=json.dumps(payload, ensure_ascii=False),
                    input_hash=f"dev-stub-input-hash-{index}",
                    status="SUCCESS",
                    error=None,
                )
            )
        database.flush()

        for index in range(1, 4):
            database.add(
                models.ContributionSet(
                    id=f"dev-stub-contribution-{index}",
                    case_id=f"dev-stub-case-{index}",
                    week_start=statistics_week,
                    revision_no=1,
                    input_item_id=f"dev-stub-input-{index}",
                    source_analysis_id=f"dev-stub-analysis-{index}",
                    normalization_json="{}",
                    supersedes_set_id=None,
                    status="READY",
                    created_at=now,
                )
            )
        database.flush()
        for index in range(1, 4):
            database.add(
                models.FrequencyContribution(
                    id=f"dev-stub-frequency-{index}",
                    contribution_set_id=f"dev-stub-contribution-{index}",
                    case_id=f"dev-stub-case-{index}",
                    cluster_id=f"dev-stub-cluster-{index}",
                    week_start=statistics_week,
                    occurrence_count=1,
                    document_present=1,
                    source_analysis_id=f"dev-stub-analysis-{index}",
                )
            )
        database.flush()

        for cluster_index in range(1, 4):
            for week_index in range(4):
                document_count = _CASE_DOCUMENTS[cluster_index - 1] if week_index == 3 else 0
                database.add(
                    models.TermFrequencySnapshot(
                        id=f"dev-stub-snapshot-{cluster_index}-{week_index}",
                        cluster_id=f"dev-stub-cluster-{cluster_index}",
                        week_start=week_start + timedelta(weeks=week_index),
                        occurrence_count=document_count,
                        document_count=document_count,
                        representative_name=f"{_MARK_DATA}{_TERMS[cluster_index - 1][1]}",
                        computed_at=now,
                        stats_revision=1,
                        eligibility_revision=1,
                    )
                )
        database.flush()

        # 为什么统计集用原始SQL写入：卡06 `get_published_statistics_set` 以 `text()`
        # 绑定 datetime 做精确等值（SQLite 默认适配器输出空格分隔文本），而 ORM
        # UTCDateTime 写的是 `isoformat()`（T分隔、+00:00）。开发库必须与生产查询
        # 的文本口径逐字一致，否则真实评分仓储永远选不中该统计集。
        database.execute(
            text(
                "INSERT INTO statistics_sets "
                "(id,run_id,window_start,window_end,stats_revision,eligibility_revision,"
                "rules_json,manifest_hash,status,created_at) VALUES "
                "('dev-stub-statistics','dev-stub-weekly-run',:window_start,:window_end,"
                "1,1,'{}','dev-stub-manifest','PUBLISHED',:created_at)"
            ),
            {"window_start": week_start, "window_end": week_end, "created_at": now},
        )
        database.flush()
        for index in range(1, 4):
            database.add(
                models.StatisticsSetCase(
                    statistics_set_id="dev-stub-statistics",
                    case_id=f"dev-stub-case-{index}",
                    week_start=statistics_week,
                    contribution_set_id=f"dev-stub-contribution-{index}",
                    eligible=1,
                    exclusion_reason=None,
                )
            )
            for week_index in range(4):
                database.add(
                    models.StatisticsSetSnapshot(
                        statistics_set_id="dev-stub-statistics",
                        cluster_id=f"dev-stub-cluster-{index}",
                        week_start=week_start + timedelta(weeks=week_index),
                        snapshot_id=f"dev-stub-snapshot-{index}-{week_index}",
                    )
                )
        database.flush()
        return True


def _assert_refresh_settings(settings: Settings) -> None:
    """校验刷新入口的四项开发闸门，失败时不得触碰文件系统。"""
    if (
        settings.app_env != "development"
        or settings.llm_provider != "dev_stub"
        or settings.dev_llm_stub_ack != "I_ACCEPT_FAKE_LOCAL_CONTENT"
        or settings.data_path != _DEV_STUB_DATA_PATH
    ):
        raise DomainError("invalid_config_value")


def _refresh_window(now: datetime) -> tuple[datetime, datetime, datetime]:
    """将单次时钟读数转换为当前四周窗口终点、起点和末周起点。"""
    utc_now = now.astimezone(UTC)
    end = (utc_now - timedelta(days=utc_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return end - timedelta(weeks=4), end, end - timedelta(weeks=1)


def refresh_dev_statistics(data_root: Path, *, clock: ClockPort, settings: Settings) -> SeedReport:
    """向固定开发库追加当前窗口证据并原子发布统计集。

    Args:
        data_root: 形如 `<项目>/data/dev-llm-stub` 的既有开发目录。
        clock: 提供本次唯一UTC时间读数的时钟。
        settings: 必须满足开发环境、开发桩、确认短语和固定数据路径四闸。

    Returns:
        使用原SeedReport表示目标库及本次是否新增业务行；刷新不执行迁移。

    Raises:
        DomainError: 配置、路径、marker、基础种子或当窗数据不符合冻结契约。
    """
    _assert_refresh_settings(settings)
    _assert_fixed_data_root(data_root)
    database_path = data_root / DEV_STUB_DB_NAME
    if database_path.name != DEV_STUB_DB_NAME or not database_path.is_file():
        raise DomainError("invalid_config_value")
    marker = data_root / DEV_STUB_MARKER
    if marker.is_symlink() or not marker.is_file():
        raise DomainError("invalid_config_value")
    if "DEV_STUB_ONLY" not in marker.read_text(encoding="utf-8"):
        raise DomainError("invalid_config_value")
    _reject_reparse(database_path)
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(f"{database_path}{suffix}").is_symlink():
            raise DomainError("invalid_config_value")

    # 入口到窗口计算只使用这一次读数，避免周界附近跨时刻产生混合窗口。
    now = clock.now().astimezone(UTC)
    window_start, window_end, week_start = _refresh_window(now)
    key = window_end.strftime("%Y%m%d")
    database_url = f"sqlite:///{database_path.as_posix()}"
    engine = create_db_engine(database_url)
    try:
        factory = create_session_factory(engine)
        inserted = _append_refresh_evidence(factory, now, window_start, window_end, week_start, key)
    finally:
        engine.dispose()
    return SeedReport(
        database_path=f"{_DEV_STUB_DATA_PATH}/{DEV_STUB_DB_NAME}",
        migrated=False,
        inserted=inserted,
    )


def _append_refresh_evidence(
    factory: sessionmaker[Session],
    now: datetime,
    window_start: datetime,
    window_end: datetime,
    week_start: datetime,
    key: str,
) -> bool:
    """在一个现有库事务中验证幂等结果或追加整条开发证据链。"""
    with session_scope(factory) as database:
        # 先确认共享基础资料完整；刷新不负责修补坏库或补建seed。
        if (
            database.get(models.User, _USER_ID) is None
            or any(database.get(models.ContentCategory, item[0]) is None for item in _CATEGORIES)
            or any(database.get(models.PsychTerm, item[0]) is None for item in _TERMS)
            or database.get(models.StatisticsSet, "dev-stub-statistics") is None
        ):
            raise DomainError("invalid_config_value")

        matching = (
            database.execute(
                text(
                    "SELECT id,stats_revision,rules_json,manifest_hash FROM statistics_sets "
                    "WHERE window_start=:start AND window_end=:end AND status='PUBLISHED' "
                    "AND manifest_hash IS NOT NULL AND manifest_hash<>'' "
                    "ORDER BY stats_revision DESC,id ASC"
                ),
                {"start": window_start, "end": window_end},
            )
            .mappings()
            .all()
        )
        if matching:
            selected = matching[0]
            if selected["id"] == "dev-stub-statistics":
                return False
            if str(selected["id"]).startswith(f"dev-stub-statistics-{key}-r"):
                expected_rules = json.dumps(
                    {"dev_stub": True, "seed_version": "dev-stub-refresh-v1"},
                    separators=(",", ":"),
                )
                if selected["rules_json"] != expected_rules or not selected["manifest_hash"]:
                    raise DomainError("invalid_config_value")
                case_count = database.execute(
                    text(
                        "SELECT count(*) FROM statistics_set_cases "
                        "WHERE statistics_set_id=:id AND eligible=1"
                    ),
                    {"id": selected["id"]},
                ).scalar_one()
                snapshot_count = database.execute(
                    text(
                        "SELECT count(*) FROM statistics_set_snapshots WHERE statistics_set_id=:id"
                    ),
                    {"id": selected["id"]},
                ).scalar_one()
                if case_count == 3 and snapshot_count == 12:
                    return False
                raise DomainError("invalid_config_value")
            raise DomainError("invalid_config_value")

        revision = (
            database.execute(
                text(
                    "SELECT max(value) FROM (SELECT coalesce(max(stats_revision),0) AS value "
                    "FROM statistics_sets UNION ALL SELECT coalesce(max(stats_revision),0) "
                    "FROM term_frequency_snapshots)"
                )
            ).scalar_one()
            + 1
        )
        suffix = f"-{key}-r{revision}"
        case_ids = [f"dev-stub-case-{i}{suffix}" for i in range(1, 4)]
        analysis_ids = [f"dev-stub-analysis-{i}{suffix}" for i in range(1, 4)]
        revision_ids = [f"dev-stub-revision-{i}{suffix}" for i in range(1, 4)]
        job_ids = [f"dev-stub-job-{i}{suffix}" for i in range(1, 4)]
        run_id = f"dev-stub-weekly-run{suffix}"
        statistics_id = f"dev-stub-statistics{suffix}"
        cluster_ids = [f"dev-stub-cluster-{i}" for i in range(1, 4)]

        for index, case_id in enumerate(case_ids, 1):
            collected = week_start + timedelta(days=index)
            database.add(
                models.VideoCase(
                    id=case_id,
                    platform="dev_stub",
                    external_id=f"dev-stub-external-{index}{suffix}",
                    canonical_url=f"https://dev-stub.invalid/case-{index}{suffix}",
                    title=f"{_MARK_DATA}案例{index}",
                    description=f"{_MARK_DATA}案例{index}描述",
                    transcript=f"{_MARK_DATA}案例{index}字幕正文",
                    collected_at=collected,
                    views=100 - index * 10,
                    likes=30 - index * 5,
                    visible=True,
                    revision=1,
                    analysis_stale=False,
                    current_analysis_id=None,
                )
            )
            database.add(
                models.VideoTag(
                    case_id=case_id,
                    tag=f"{_MARK_DATA}标签{index}",
                    normalized_tag=f"{_MARK_DATA}标签{index}",
                )
            )
            database.add(
                models.JobRun(
                    id=job_ids[index - 1],
                    job_type="CASE_ANALYSIS",
                    idempotency_key=f"dev-stub-job-key-{index}{suffix}",
                    status=JobState.SUCCESS.value,
                    scheduled_for=now,
                    attempt=1,
                    started_at=now,
                    finished_at=now,
                )
            )
        database.flush()
        for index, case_id in enumerate(case_ids, 1):
            database.add(
                models.CaseAnalysis(
                    id=analysis_ids[index - 1],
                    case_id=case_id,
                    summary=f"{_MARK_DATA}案例{index}分析摘要",
                    psychology_json="{}",
                    evidence_json="{}",
                    model_provider="dev_stub",
                    model_name="dev-stub",
                    prompt_version="dev-stub-refresh-v1",
                    input_hash=f"dev-stub-analysis-hash-{index}{suffix}",
                    created_at=now,
                    version_no=1,
                    source_case_revision=1,
                    status=JobState.SUCCESS.value,
                    job_id=job_ids[index - 1],
                )
            )
            case = database.get(models.VideoCase, case_id)
            assert case is not None
            case.current_analysis_id = analysis_ids[index - 1]
            database.add(
                models.CaseRevision(
                    id=revision_ids[index - 1],
                    case_id=case_id,
                    revision_no=1,
                    before_json="{}",
                    after_json="{}",
                    reason="DEV_STUB_REFRESH",
                    actor_user_id=_USER_ID,
                    created_at=now,
                )
            )
            for category_id, _ in _CATEGORIES:
                database.add(
                    models.CaseCategory(
                        case_id=case_id,
                        category_id=category_id,
                        confidence=0.9,
                        source="LLM",
                        analysis_id=analysis_ids[index - 1],
                    )
                )
            for term_id, _ in _TERMS:
                database.add(
                    models.CaseTermLabel(
                        case_id=case_id,
                        term_id=term_id,
                        analysis_id=analysis_ids[index - 1],
                        confidence=0.9,
                        evidence_json="{}",
                        source="LLM",
                    )
                )
        database.flush()
        database.add(
            models.WeeklyLexiconRun(
                id=run_id,
                week_start=week_start,
                week_end=window_end,
                pipeline_version="dev-stub-refresh-v1",
                status=JobState.SUCCESS.value,
                source_case_count=3,
                input_manifest_hash=f"dev-stub-manifest{suffix}",
                input_locked_at=now,
                started_at=now,
                finished_at=now,
                error=None,
            )
        )
        database.flush()
        for index, case_id in enumerate(case_ids, 1):
            input_id = f"dev-stub-input-{index}{suffix}"
            database.add(
                models.WeeklyRunInput(
                    id=input_id,
                    run_id=run_id,
                    case_id=case_id,
                    case_revision_id=revision_ids[index - 1],
                    analysis_id=analysis_ids[index - 1],
                    input_json=json.dumps(
                        {
                            "case_id": case_id,
                            "sources": [
                                {
                                    "source_type": "TRANSCRIPT",
                                    "source_id": f"dev-stub-segment-{index}{suffix}",
                                    "field": "text",
                                    "value": f"{_MARK_DATA}案例{index}字幕正文",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    input_hash=f"dev-stub-input-hash-{index}{suffix}",
                    status="SUCCESS",
                    error=None,
                )
            )
        database.flush()
        for index, case_id in enumerate(case_ids, 1):
            input_id = f"dev-stub-input-{index}{suffix}"
            database.add(
                models.ContributionSet(
                    id=f"dev-stub-contribution-{index}{suffix}",
                    case_id=case_id,
                    week_start=week_start,
                    revision_no=1,
                    input_item_id=input_id,
                    source_analysis_id=analysis_ids[index - 1],
                    normalization_json="{}",
                    supersedes_set_id=None,
                    status="READY",
                    created_at=now,
                )
            )
        database.flush()
        for case_index, clusters in enumerate(((1,), (1, 2), (1, 2, 3)), 1):
            for cluster_index in clusters:
                database.add(
                    models.FrequencyContribution(
                        id=f"dev-stub-frequency-{case_index}-{cluster_index}{suffix}",
                        contribution_set_id=f"dev-stub-contribution-{case_index}{suffix}",
                        case_id=case_ids[case_index - 1],
                        cluster_id=cluster_ids[cluster_index - 1],
                        week_start=week_start,
                        occurrence_count=1,
                        document_present=1,
                        source_analysis_id=analysis_ids[case_index - 1],
                    )
                )
        for cluster_index in range(1, 4):
            for week_index in range(4):
                count = _CASE_DOCUMENTS[cluster_index - 1] if week_index == 3 else 0
                database.add(
                    models.TermFrequencySnapshot(
                        id=f"dev-stub-snapshot-{cluster_index}-{week_index}{suffix}",
                        cluster_id=cluster_ids[cluster_index - 1],
                        week_start=window_start + timedelta(weeks=week_index),
                        occurrence_count=count,
                        document_count=count,
                        representative_name=f"{_MARK_DATA}{_TERMS[cluster_index - 1][1]}",
                        computed_at=now,
                        stats_revision=revision,
                        eligibility_revision=1,
                    )
                )
        database.flush()
        # 为什么沿用 text() datetime 参数：评分仓储在 SQLite 上做等值查询。
        # 改用 ORM 的 ISO 格式会导致分隔符不同，真实查询因此选不中统计集。
        database.execute(
            text(
                "INSERT INTO statistics_sets "
                "(id,run_id,window_start,window_end,stats_revision,eligibility_revision,"
                "rules_json,manifest_hash,status,created_at) "
                "VALUES (:id,:run,:start,:end,:revision,1,:rules,:manifest,'PUBLISHED',:created)"
            ),
            {
                "id": statistics_id,
                "run": run_id,
                "start": window_start,
                "end": window_end,
                "revision": revision,
                "rules": json.dumps(
                    {"dev_stub": True, "seed_version": "dev-stub-refresh-v1"},
                    separators=(",", ":"),
                ),
                "manifest": f"dev-stub-manifest-{key}-r{revision}",
                "created": now,
            },
        )
        database.flush()
        for case_index, case_id in enumerate(case_ids, 1):
            database.add(
                models.StatisticsSetCase(
                    statistics_set_id=statistics_id,
                    case_id=case_id,
                    week_start=week_start,
                    contribution_set_id=f"dev-stub-contribution-{case_index}{suffix}",
                    eligible=1,
                    exclusion_reason=None,
                )
            )
            for week_index in range(4):
                database.add(
                    models.StatisticsSetSnapshot(
                        statistics_set_id=statistics_id,
                        cluster_id=cluster_ids[case_index - 1],
                        week_start=window_start + timedelta(weeks=week_index),
                        snapshot_id=f"dev-stub-snapshot-{case_index}-{week_index}{suffix}",
                    )
                )
        database.flush()
        return True


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """命令行入口：显式四闸通过才seed，拒绝时只回显稳定错误码。

    Args:
        argv: 参数序列，默认取进程参数。
        settings: 测试可注入的显式配置；为空时按环境与 `.env` 构造。

    Returns:
        0表示成功，2表示配置或路径被拒。
    """
    supplied_args = list(sys.argv[1:] if argv is None else argv)
    if "--reset" in supplied_args and "--refresh-statistics" in supplied_args:
        print("开发桩种子被拒绝：invalid_config_value", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        prog="python -m app.devtools.seed_llm_stub",
        description="向固定目录 data/dev-llm-stub 写入卡16开发证据链（需要四重开发闸门）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--reset",
        action="store_true",
        help="先删除固定开发库 cases.sqlite3 及其 -wal/-shm/-journal 再重建",
    )
    mode.add_argument(
        "--refresh-statistics",
        action="store_true",
        help="向既有固定开发库追加并发布当前四周统计窗口",
    )
    arguments = parser.parse_args(supplied_args)
    try:
        active = Settings() if settings is None else settings
        _assert_refresh_settings(active)
        if arguments.refresh_statistics:
            report = refresh_dev_statistics(
                Path(active.data_path), clock=_SystemClock(), settings=active
            )
        else:
            report = seed_dev_database(
                Path(active.data_path), clock=_SystemClock(), reset=arguments.reset
            )
    except DomainError as error:
        print(f"开发桩种子被拒绝：{error.code}", file=sys.stderr)
        return 2
    except ValidationError:
        print("开发桩种子被拒绝：invalid_config_value", file=sys.stderr)
        return 2
    print(f"开发桩种子完成：{report.database_path}（inserted={report.inserted}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
