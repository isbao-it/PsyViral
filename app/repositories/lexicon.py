"""正式词、单跳同义词与确定性四周热度查询。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import PsychSynonym as PsychSynonymRow
from app.db.models import PsychTerm as PsychTermRow
from app.db.models import StatisticsSet as StatisticsSetRow
from app.db.models import StatisticsSetSnapshot as StatisticsSetSnapshotRow
from app.db.models import TermFrequencySnapshot as TermFrequencySnapshotRow
from app.db.session import session_scope
from app.domain.entities import DomainError, PsychTerm, TermHeat, TermStatus
from app.domain.ports import LexiconRepositoryPort


def _term_projection(row: PsychTermRow) -> PsychTerm:
    """把正式词ORM行复制为不会延迟加载的领域投影。"""
    return PsychTerm(
        id=row.id,
        canonical_name=row.canonical_name,
        normalized_name=row.normalized_name,
        definition=row.definition,
        status=TermStatus(row.status),
        source=row.source,
        cluster_id=row.cluster_id,
        approved_at=row.approved_at,
        approved_by=row.approved_by,
        created_at=row.created_at,
    )


def _four_week_window(now: datetime) -> tuple[datetime, datetime]:
    """把UTC查询时间向下截断为最近周一并返回28天窗口。"""
    if now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise DomainError("datetime_must_be_utc")
    utc_now = now.astimezone(UTC)
    window_end = (utc_now - timedelta(days=utc_now.weekday())).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    return window_end - timedelta(days=28), window_end


class LexiconRepository(LexiconRepositoryPort):
    """只读取已批准ACTIVE正式词及一个确定统计修订。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次查询创建独立Session的工厂。

        Args:
            factory: 绑定真实SQLite文件库的Session工厂。
        """
        self._factory = factory

    def list_active_terms(self) -> Sequence[PsychTerm]:
        """返回全部已批准ACTIVE正式词并按ID稳定排序。

        Returns:
            已脱离Session的正式词领域投影。
        """
        statement = (
            select(PsychTermRow)
            .where(
                PsychTermRow.status == TermStatus.ACTIVE.value,
                PsychTermRow.approved_at.is_not(None),
            )
            .order_by(PsychTermRow.id.asc())
        )
        with session_scope(self._factory) as session:
            rows = session.scalars(statement).all()
            return [_term_projection(row) for row in rows]

    def resolve_alias(self, normalized_alias: str) -> str | None:
        """按规范同义词字面值返回其直接指向的ACTIVE正式词ID。

        Args:
            normalized_alias: 上层已经规范化的同义词字面值。

        Returns:
            唯一正式词ID；未命中或目标未批准时返回None。
        """
        statement = (
            select(PsychSynonymRow.term_id)
            .join(PsychTermRow, PsychTermRow.id == PsychSynonymRow.term_id)
            .where(
                PsychSynonymRow.normalized_alias == normalized_alias,
                PsychTermRow.status == TermStatus.ACTIVE.value,
                PsychTermRow.approved_at.is_not(None),
            )
        )
        with session_scope(self._factory) as session:
            return session.scalar(statement)

    def aggregate_four_week_heat(self, now: datetime) -> Sequence[TermHeat]:
        """选择精确UTC窗口内最大PUBLISHED修订并聚合全部ACTIVE词。

        Args:
            now: 用于向下截断周锚点的显式UTC时间。

        Returns:
            按term_id升序且包含零热度词的领域投影。

        Raises:
            DomainError: 时间非UTC或精确窗口没有合格发布集合。
        """
        window_start, window_end = _four_week_window(now)
        selected_set = (
            select(StatisticsSetRow.id)
            .where(
                StatisticsSetRow.window_start == window_start,
                StatisticsSetRow.window_end == window_end,
                StatisticsSetRow.status == "PUBLISHED",
                StatisticsSetRow.manifest_hash.is_not(None),
                func.trim(StatisticsSetRow.manifest_hash) != "",
            )
            .order_by(StatisticsSetRow.stats_revision.desc())
            .limit(1)
        )
        with session_scope(self._factory) as session:
            statistics_set_id = session.scalar(selected_set)
            if statistics_set_id is None:
                raise DomainError("published_statistics_not_found")

            # 为什么：先把单一统计集合按词簇聚合，再左连全部ACTIVE词，才能同时避免
            # 多修订拼接并保留没有词簇或没有快照的零热度正式词。
            heat = (
                select(
                    StatisticsSetSnapshotRow.cluster_id.label("cluster_id"),
                    func.sum(TermFrequencySnapshotRow.occurrence_count).label("occurrence_count"),
                    func.sum(TermFrequencySnapshotRow.document_count).label("document_count"),
                )
                .join(
                    TermFrequencySnapshotRow,
                    TermFrequencySnapshotRow.id == StatisticsSetSnapshotRow.snapshot_id,
                )
                .where(StatisticsSetSnapshotRow.statistics_set_id == statistics_set_id)
                .group_by(StatisticsSetSnapshotRow.cluster_id)
                .subquery()
            )
            statement = (
                select(
                    PsychTermRow.id,
                    func.coalesce(heat.c.occurrence_count, 0),
                    func.coalesce(heat.c.document_count, 0),
                )
                .outerjoin(heat, heat.c.cluster_id == PsychTermRow.cluster_id)
                .where(
                    PsychTermRow.status == TermStatus.ACTIVE.value,
                    PsychTermRow.approved_at.is_not(None),
                )
                .order_by(PsychTermRow.id.asc())
            )
            return [
                TermHeat(
                    term_id=term_id,
                    occurrence_count=occurrence_count,
                    document_count=document_count,
                )
                for term_id, occurrence_count, document_count in session.execute(statement)
            ]
