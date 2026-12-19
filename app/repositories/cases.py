"""案例仓储：可见查询、字面去重、乐观锁与真实修订审计。"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import CaseAnalysis as CaseAnalysisRow
from app.db.models import CaseCategory as CaseCategoryRow
from app.db.models import CaseRevision as CaseRevisionRow
from app.db.models import CaseTermLabel as CaseTermLabelRow
from app.db.models import ContentCategory as ContentCategoryRow
from app.db.models import JobRun as JobRunRow
from app.db.models import PsychTerm as PsychTermRow
from app.db.models import TranscriptSegment as TranscriptSegmentRow
from app.db.models import VideoCase as VideoCaseRow
from app.db.models import VideoComment as VideoCommentRow
from app.db.models import VideoTag as VideoTagRow
from app.db.session import session_scope
from app.domain.entities import (
    AnalysisCategoryOption,
    AnalysisSource,
    AnalysisTermOption,
    AnalyzeCaseCommand,
    CaseAnalysisInput,
    CaseAnalysisResult,
    CaseCreateCommand,
    CaseDuplicateQuery,
    CaseListQuery,
    CaseRevisionPatch,
    CollectionPersistResult,
    DomainError,
    JobState,
    RecordedComment,
    StructuredCaseAnalysis,
    TranscriptSegment,
    TrendCandidate,
    TrendContext,
    TrendContextQuery,
    TrendEvidenceCase,
    VideoCase,
)
from app.domain.ports import (
    CaseAnalysisRepositoryPort,
    CaseManagementRepositoryPort,
    CaseRepositoryPort,
    ClockPort,
)
from app.repositories.baseline_seeding import ensure_system_actor


def _case_projection(row: VideoCaseRow) -> VideoCase:
    """把已加载的案例ORM行复制为脱离Session的领域投影。"""
    return VideoCase(
        id=row.id,
        title=row.title,
        revision=row.revision,
        visible=row.visible,
        deleted_at=row.deleted_at,
        hidden_reason=row.hidden_reason,
    )


def _audit_snapshot(row: VideoCaseRow, tags: tuple[str, ...] = (), **changes: Any) -> str:
    """生成七个业务字段和三态字段的完整稳定JSON审计快照。"""
    values: dict[str, Any] = {
        "title": row.title,
        "tags": list(tags),
        "transcript": row.transcript,
        "description": row.description,
        "published_at": row.published_at.isoformat() if row.published_at else None,
        "views": row.views,
        "likes": row.likes,
        "visible": row.visible,
        "deleted_at": row.deleted_at.isoformat() if row.deleted_at else None,
        "hidden_reason": row.hidden_reason,
        "revision": row.revision,
        "analysis_stale": row.analysis_stale,
    }
    values.update(changes)
    if isinstance(values.get("deleted_at"), datetime):
        values["deleted_at"] = values["deleted_at"].isoformat()
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _add_initial_revision(
    session: Session, row: VideoCaseRow, tags: tuple[str, ...], created_at: datetime
) -> None:
    """主行写入成功后，在原事务内按需建系统人并追加首版审计。"""
    # 21g 首次入库没有旧对象。复用当前连接，子表失败时新系统人也随案例回滚。
    actor_id = ensure_system_actor(session.connection(), created_at=created_at)
    session.add(
        CaseRevisionRow(
            id=uuid4().hex,
            case_id=row.id,
            revision_no=1,
            before_json="{}",
            after_json=_audit_snapshot(row, tags),
            reason="首次入库",
            actor_user_id=actor_id,
            created_at=created_at,
        )
    )
    session.flush()


class CaseRepository(CaseRepositoryPort):
    """在短事务中实现案例端口，不覆盖原始采集证据。"""

    def __init__(self, factory: sessionmaker[Session], clock: ClockPort) -> None:
        """保存Session工厂和用于软删时间的UTC时钟。

        Args:
            factory: 每个公开调用创建独立Session的工厂。
            clock: 返回显式UTC当前时间的时钟端口。
        """
        self._factory = factory
        self._clock = clock

    def add(self, command: CaseCreateCommand) -> VideoCase:
        """按采集命令创建案例、首版审计及必要的系统人。

        Args:
            command: 已由上层规范化的案例字段。

        Returns:
            新案例的领域投影。

        Raises:
            DomainError: 唯一材料与既有案例冲突。
        """
        row = VideoCaseRow(
            **command.model_dump(),
            visible=True,
            deleted_at=None,
            hidden_reason=None,
            revision=1,
            current_analysis_id=None,
            analysis_stale=False,
        )
        try:
            with session_scope(self._factory) as session:
                session.add(row)
                session.flush()
                _add_initial_revision(session, row, (), self._clock.now())
                result = _case_projection(row)
        except IntegrityError as error:
            raise DomainError("duplicate_case") from error
        return result

    def store_collection(
        self,
        command: CaseCreateCommand,
        tags: Sequence[str],
        comments: Sequence[RecordedComment],
        transcript_segments: Sequence[TranscriptSegment],
        daily_window_start: datetime | None = None,
        daily_window_end: datetime | None = None,
        daily_limit: int | None = None,
    ) -> CollectionPersistResult:
        """单事务写入四表证据、首版审计及必要的系统人，并可重验每日配额。

        Args:
            command: 案例头字段。
            tags: 完整 view 链标签。
            comments: 规范化评论。
            transcript_segments: 官方或 ASR 字幕段。
            daily_window_start: UTC 日起点，省略时沿用旧单条调用方式。
            daily_window_end: UTC 日终点（不包含）。
            daily_limit: 当日新增上限。

        Returns:
            案例 ID 和重复标记；配额满时抛稳定错误码，四表均回滚。
        """
        if any(
            value is not None for value in (daily_window_start, daily_window_end, daily_limit)
        ) and not all(
            value is not None for value in (daily_window_start, daily_window_end, daily_limit)
        ):
            raise DomainError("invalid_collection_config")
        natural_key = (command.platform, command.external_id)
        with session_scope(self._factory) as session:
            existing = session.scalar(
                select(VideoCaseRow).where(
                    VideoCaseRow.platform == natural_key[0],
                    VideoCaseRow.external_id == natural_key[1],
                )
            )
            if existing is not None:
                return CollectionPersistResult(case_id=existing.id, duplicate=True)

        comment_ids: dict[str, str] = {}
        for comment in comments:
            if comment.external_comment_id in comment_ids:
                raise DomainError("invalid_external_content")
            comment_ids[comment.external_comment_id] = str(uuid4())
        parents = {
            comment.external_comment_id: comment.parent_external_comment_id for comment in comments
        }
        for external_id in parents:
            visited: set[str] = set()
            current: str | None = external_id
            while current in parents:
                if current in visited:
                    raise DomainError("invalid_external_content")
                visited.add(current)
                parent = parents[current]
                if parent == current:
                    raise DomainError("invalid_external_content")
                current = parent

        row = VideoCaseRow(
            **command.model_dump(),
            visible=True,
            deleted_at=None,
            hidden_reason=None,
            revision=1,
            current_analysis_id=None,
            analysis_stale=False,
        )
        try:
            with session_scope(self._factory) as session:
                session.add(row)
                session.flush()
                if daily_limit is not None:
                    # 为什么：先 flush 取得 SQLite 写锁再重计，避免并发批次看见同一余额。
                    used = session.scalar(
                        select(func.count())
                        .select_from(VideoCaseRow)
                        .where(
                            VideoCaseRow.platform == command.platform,
                            VideoCaseRow.collected_at >= daily_window_start,
                            VideoCaseRow.collected_at < daily_window_end,
                        )
                    )
                    if used is None or used > daily_limit:
                        raise DomainError("daily_collection_limit_reached")
                # 归一键只用于去重，首版保留实际写入的原文，顺序与后续修订读取一致。
                normalized: dict[str, str] = {}
                for tag in tags:
                    value = unicodedata.normalize("NFKC", tag).strip().casefold()
                    if value and value not in normalized:
                        normalized[value] = tag
                        session.add(VideoTagRow(case_id=command.id, tag=tag, normalized_tag=value))
                saved_tags = tuple(normalized[key] for key in sorted(normalized))
                _add_initial_revision(session, row, saved_tags, self._clock.now())
                comment_rows: dict[str, VideoCommentRow] = {}
                for comment in comments:
                    comment_row = VideoCommentRow(
                        id=comment_ids[comment.external_comment_id],
                        case_id=command.id,
                        external_comment_id=comment.external_comment_id,
                        parent_id=None,
                        author_hash=comment.author_hash,
                        content=comment.content,
                        like_count=comment.like_count,
                        published_at=comment.published_at,
                        collected_at=comment.collected_at,
                    )
                    comment_rows[comment.external_comment_id] = comment_row
                    session.add(comment_row)
                session.flush()
                # 为什么：SQLite批量插入时自引用目标可能尚未落行，先落父子行再补链接。
                for comment in comments:
                    if comment.parent_external_comment_id in comment_ids:
                        comment_rows[comment.external_comment_id].parent_id = comment_ids[
                            comment.parent_external_comment_id
                        ]
                if transcript_segments:
                    sources = {segment.source for segment in transcript_segments}
                    if not sources <= {"OFFICIAL", "ASR"}:
                        raise DomainError("invalid_external_content")
                    session.add_all(
                        [
                            TranscriptSegmentRow(
                                id=str(uuid4()),
                                case_id=command.id,
                                seq=segment.seq,
                                start_ms=segment.start_ms,
                                end_ms=segment.end_ms,
                                text=segment.text,
                                source=segment.source,
                            )
                            for segment in transcript_segments
                        ]
                    )
                session.flush()
                result = CollectionPersistResult(case_id=command.id, duplicate=False)
        except IntegrityError as error:
            with session_scope(self._factory) as session:
                winner = session.scalar(
                    select(VideoCaseRow).where(
                        VideoCaseRow.platform == natural_key[0],
                        VideoCaseRow.external_id == natural_key[1],
                    )
                )
            if winner is not None and winner.id != command.id:
                return CollectionPersistResult(case_id=winner.id, duplicate=True)
            raise DomainError("invalid_external_content") from error
        return result

    def count_daily_collections(self, platform: str, start: datetime, end: datetime) -> int:
        """只读统计 UTC 半开日窗内平台新增案例，供批次预检查余额。

        Args:
            platform: 平台键。
            start: UTC 日起点。
            end: 下一 UTC 日起点（不包含）。

        Returns:
            已入库案例数量，包括隐藏的保留证据。
        """
        with session_scope(self._factory) as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(VideoCaseRow)
                    .where(
                        VideoCaseRow.platform == platform,
                        VideoCaseRow.collected_at >= start,
                        VideoCaseRow.collected_at < end,
                    )
                )
                or 0
            )

    def list_visible(self, query: CaseListQuery) -> Sequence[VideoCase]:
        """过滤软删和隐藏案例后应用平台、时间、文本、排序与分页。

        Args:
            query: 不含include_deleted的可见查询条件。

        Returns:
            按批准顺序排列的案例领域投影。
        """
        statement = select(VideoCaseRow).where(
            VideoCaseRow.visible.is_(True),
            VideoCaseRow.deleted_at.is_(None),
        )
        if query.platform is not None:
            statement = statement.where(VideoCaseRow.platform == query.platform)
        if query.collected_from is not None:
            statement = statement.where(VideoCaseRow.collected_at >= query.collected_from)
        if query.collected_before is not None:
            statement = statement.where(VideoCaseRow.collected_at < query.collected_before)
        if query.search_text is not None:
            statement = statement.where(
                or_(
                    VideoCaseRow.title.contains(query.search_text, autoescape=True),
                    and_(
                        VideoCaseRow.description.is_not(None),
                        VideoCaseRow.description.contains(query.search_text, autoescape=True),
                    ),
                )
            )
        if query.sort == "views_desc":
            statement = statement.order_by(
                VideoCaseRow.views.is_(None),
                VideoCaseRow.views.desc(),
                VideoCaseRow.id.asc(),
            )
        else:
            statement = statement.order_by(VideoCaseRow.collected_at.desc(), VideoCaseRow.id.asc())
        statement = statement.limit(query.limit).offset(query.offset)
        with session_scope(self._factory) as session:
            rows = session.scalars(statement).all()
            return [_case_projection(row) for row in rows]

    def revise(
        self,
        case_id: str,
        expected_revision: int,
        patch: CaseRevisionPatch,
    ) -> VideoCase:
        """锁定当前修订后更新七字段中的显式字段并追加真实审计。

        Args:
            case_id: 要修改的案例ID。
            expected_revision: 调用方读取时看到的修订号。
            patch: 新标题及真实原因、操作用户。

        Returns:
            revision恰好增加一的新领域投影。
        """
        business_fields = {
            "title",
            "tags",
            "transcript",
            "description",
            "published_at",
            "views",
            "likes",
        }
        selected = patch.model_fields_set & business_fields
        if not selected or not patch.reason.strip() or not patch.actor_user_id.strip():
            raise DomainError("invalid_case_patch")
        try:
            with session_scope(self._factory) as session:
                before = session.get(VideoCaseRow, case_id)
                if before is None:
                    raise DomainError("not_found")
                # 为什么：先判锁再判同值，过期请求不能被no-op路径误吞。
                if before.revision != expected_revision:
                    raise DomainError("revision_conflict")
                if before.deleted_at is not None:
                    raise DomainError("invalid_case_state")
                old_tags = tuple(
                    session.scalars(
                        select(VideoTagRow.tag)
                        .where(VideoTagRow.case_id == case_id)
                        .order_by(VideoTagRow.normalized_tag.asc())
                    ).all()
                )
                changes = {field: getattr(patch, field) for field in selected if field != "tags"}
                new_tags = old_tags if "tags" not in selected else tuple(patch.tags or ())
                scalar_same = all(
                    getattr(before, field) == value for field, value in changes.items()
                )
                if scalar_same and old_tags == new_tags:
                    return _case_projection(before)
                before_json = _audit_snapshot(before, old_tags)
                next_revision = expected_revision + 1
                result = session.execute(
                    update(VideoCaseRow)
                    .where(VideoCaseRow.id == case_id, VideoCaseRow.revision == expected_revision)
                    .values(**changes, analysis_stale=True, revision=next_revision)
                )
                if result.rowcount != 1:
                    raise DomainError("revision_conflict")
                if "tags" in selected:
                    session.execute(delete(VideoTagRow).where(VideoTagRow.case_id == case_id))
                    for tag in new_tags:
                        session.add(VideoTagRow(case_id=case_id, tag=tag, normalized_tag=tag))
                session.expire(before)
                updated = session.get(VideoCaseRow, case_id)
                if updated is None:
                    raise DomainError("revision_conflict")
                session.add(
                    CaseRevisionRow(
                        id=uuid4().hex,
                        case_id=case_id,
                        revision_no=next_revision,
                        before_json=before_json,
                        after_json=_audit_snapshot(updated, new_tags),
                        reason=patch.reason,
                        actor_user_id=patch.actor_user_id,
                    )
                )
                session.flush()
                return _case_projection(updated)
        except IntegrityError as error:
            raise DomainError("analysis_persistence_failed") from error

    def soft_delete(
        self,
        case_id: str,
        expected_revision: int,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """以乐观锁隐藏并软删除案例，同时保留全部子证据。

        Args:
            case_id: 要软删除的案例ID。
            expected_revision: 调用方读取时看到的修订号。
            reason: 原样写入审计及隐藏原因的真实说明。
            actor_user_id: 已存在的真实操作用户ID。

        Returns:
            已不可见且revision增加一的领域投影。
        """
        return self._set_state(case_id, expected_revision, "delete", reason, actor_user_id)

    def restore(
        self,
        case_id: str,
        expected_revision: int,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """以乐观锁恢复软删案例并追加带真实原因的审计。

        Args:
            case_id: 要恢复的案例ID。
            expected_revision: 调用方读取时看到的修订号。
            reason: 原样写入审计的恢复原因。
            actor_user_id: 已存在的真实操作用户ID。

        Returns:
            重新可见且revision增加一的领域投影。
        """
        return self._set_state(case_id, expected_revision, "restore", reason, actor_user_id)

    def find_duplicate_candidates(self, query: CaseDuplicateQuery) -> Sequence[VideoCase]:
        """按三组已规范化字面材料返回去重后的可见候选。

        Args:
            query: 平台外部ID、规范URL及可选非空内容哈希。

        Returns:
            按案例ID升序排列的领域投影。
        """
        duplicate_conditions = [
            and_(
                VideoCaseRow.platform == query.platform,
                VideoCaseRow.external_id == query.external_id,
            ),
            VideoCaseRow.canonical_url == query.canonical_url,
        ]
        if query.content_hash:
            duplicate_conditions.append(VideoCaseRow.content_hash == query.content_hash)
        statement = (
            select(VideoCaseRow)
            .where(
                VideoCaseRow.visible.is_(True),
                VideoCaseRow.deleted_at.is_(None),
                or_(*duplicate_conditions),
            )
            .order_by(VideoCaseRow.id.asc())
        )
        with session_scope(self._factory) as session:
            rows = session.scalars(statement).all()
            return [_case_projection(row) for row in rows]

    def load_trend_context(self, query: TrendContextQuery) -> TrendContext:
        """聚合窗口内可见案例的current成功分析及active分类。

        Args:
            query: 已由服务端确定的会话、版本、分类集合和UTC半开窗口。

        Returns:
            最多八类、每类最多三条真实证据的稳定热点上下文。
        """
        statement = (
            select(VideoCaseRow, CaseAnalysisRow, CaseCategoryRow, ContentCategoryRow)
            .join(
                CaseAnalysisRow,
                CaseAnalysisRow.id == VideoCaseRow.current_analysis_id,
            )
            .join(
                CaseCategoryRow,
                and_(
                    CaseCategoryRow.case_id == VideoCaseRow.id,
                    CaseCategoryRow.analysis_id == CaseAnalysisRow.id,
                ),
            )
            .join(ContentCategoryRow, ContentCategoryRow.id == CaseCategoryRow.category_id)
            .where(
                VideoCaseRow.visible.is_(True),
                VideoCaseRow.deleted_at.is_(None),
                VideoCaseRow.collected_at >= query.window_start,
                VideoCaseRow.collected_at < query.window_end,
                CaseAnalysisRow.status == JobState.SUCCESS.value,
                ContentCategoryRow.active.is_(True),
            )
        )
        if query.category_ids:
            statement = statement.where(
                ContentCategoryRow.id.in_(tuple(sorted(set(query.category_ids))))
            )
        with session_scope(self._factory) as session:
            rows = session.execute(statement).all()

        # 为什么：数据库只负责冻结过滤，聚合和逐字段排序集中在这里，避免不同
        # SQLite版本的NULL排序或非分组列选择改变可复算结果。
        grouped: dict[str, dict[str, Any]] = {}
        for case, analysis, label, category in rows:
            bucket = grouped.setdefault(
                category.id,
                {"name": category.name, "cases": {}},
            )
            bucket["cases"].setdefault(
                case.id,
                TrendEvidenceCase(
                    case_id=case.id,
                    analysis_id=analysis.id,
                    case_revision=analysis.source_case_revision,
                    category_id=category.id,
                    category_confidence=label.confidence,
                    platform=case.platform,
                    title=case.title,
                    collected_at=case.collected_at,
                    views=case.views or 0,
                    likes=case.likes or 0,
                ),
            )
        candidates: list[TrendCandidate] = []
        for category_id, bucket in grouped.items():
            evidence = tuple(bucket["cases"].values())
            ordered = tuple(
                sorted(
                    evidence,
                    key=lambda item: (
                        -item.likes,
                        -item.views,
                        -item.collected_at.timestamp(),
                        item.case_id.encode("utf-8"),
                    ),
                )
            )
            candidates.append(
                TrendCandidate(
                    category_id=category_id,
                    category_name=bucket["name"],
                    case_count=len(evidence),
                    views_sum=sum(item.views for item in evidence),
                    likes_sum=sum(item.likes for item in evidence),
                    latest_collected_at=max(item.collected_at for item in evidence),
                    evidence_cases=ordered[:3],
                    fit_reason="",
                )
            )
        candidates.sort(
            key=lambda item: (
                -item.case_count,
                -item.likes_sum,
                -item.views_sum,
                -item.latest_collected_at.timestamp(),
                item.category_id.encode("utf-8"),
            )
        )
        return TrendContext(
            session_id=query.session_id,
            script_id=query.script_id,
            current_version_id=query.editor_version_id,
            window_start=query.window_start,
            window_end=query.window_end,
            categories=tuple(candidates[:8]),
        )

    def _set_state(
        self,
        case_id: str,
        expected_revision: int,
        operation: str,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """在锁校验后执行隐藏/软删/恢复，重复目标状态保持0写。"""
        if not reason.strip() or not actor_user_id.strip():
            raise DomainError("invalid_case_patch")
        try:
            with session_scope(self._factory) as session:
                before = session.get(VideoCaseRow, case_id)
                if before is None:
                    raise DomainError("not_found")
                if before.revision != expected_revision:
                    raise DomainError("revision_conflict")
                if operation == "hide":
                    if before.deleted_at is not None:
                        raise DomainError("invalid_case_state")
                    changes = {"visible": False, "deleted_at": None, "hidden_reason": reason}
                    already = not before.visible and before.deleted_at is None
                elif operation == "delete":
                    changes = {
                        "visible": False,
                        "deleted_at": self._clock.now(),
                        "hidden_reason": reason,
                    }
                    already = before.deleted_at is not None
                elif operation == "restore":
                    changes = {"visible": True, "deleted_at": None, "hidden_reason": None}
                    already = before.visible and before.deleted_at is None
                else:
                    raise DomainError("invalid_case_state")
                if already:
                    return _case_projection(before)
                old_tags = tuple(
                    session.scalars(
                        select(VideoTagRow.tag)
                        .where(VideoTagRow.case_id == case_id)
                        .order_by(VideoTagRow.normalized_tag.asc())
                    ).all()
                )
                before_json = _audit_snapshot(before, old_tags)
                next_revision = expected_revision + 1
                # 为什么：条件中同时锁定ID和旧revision，避免先读后写覆盖另一提交。
                result = session.execute(
                    update(VideoCaseRow)
                    .where(
                        VideoCaseRow.id == case_id,
                        VideoCaseRow.revision == expected_revision,
                    )
                    .values(**changes, analysis_stale=True, revision=next_revision)
                )
                if result.rowcount != 1:
                    raise DomainError("revision_conflict")
                session.expire(before)
                updated = session.get(VideoCaseRow, case_id)
                if updated is None:
                    raise DomainError("revision_conflict")
                session.add(
                    CaseRevisionRow(
                        id=uuid4().hex,
                        case_id=case_id,
                        revision_no=next_revision,
                        before_json=before_json,
                        after_json=_audit_snapshot(updated, old_tags),
                        reason=reason,
                        actor_user_id=actor_user_id,
                    )
                )
                session.flush()
                projected = _case_projection(updated)
        except IntegrityError as error:
            raise DomainError("analysis_persistence_failed") from error
        return projected


class CaseManagementRepository(CaseRepository, CaseManagementRepositoryPort):
    """在既有案例仓储之上补充隐藏命令，不扩大旧端口方法集合。"""

    def hide(
        self,
        case_id: str,
        expected_revision: int,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """隐藏未软删案例；重复隐藏在锁匹配后0写返回。"""
        return self._set_state(case_id, expected_revision, "hide", reason, actor_user_id)


class AnalysisRepository(CaseAnalysisRepositoryPort):
    """复用既有六张表读取证据并原子追加分析版本与标签。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次公开调用创建短事务的Session工厂。"""
        self._factory = factory

    def load_analysis_input(self, case_id: str, expected_revision: int) -> CaseAnalysisInput:
        """读取当前修订、三类证据及可用词/分类；软删案例拒绝分析。"""
        with session_scope(self._factory) as session:
            case = session.get(VideoCaseRow, case_id)
            if case is None:
                raise DomainError("not_found")
            if case.revision != expected_revision:
                raise DomainError("revision_conflict")
            if case.deleted_at is not None:
                raise DomainError("invalid_case_state")
            sources: list[AnalysisSource] = []
            for field in (
                "title",
                "description",
                "author",
                "platform",
                "published_at",
                "collected_at",
                "views",
                "likes",
                "transcript_source",
            ):
                value = getattr(case, field)
                if value is not None and str(value).strip():
                    sources.append(
                        AnalysisSource(
                            kind="METADATA", source_id=case.id, field=field, value=str(value)
                        )
                    )
            tags = tuple(
                session.scalars(
                    select(VideoTagRow.tag)
                    .where(VideoTagRow.case_id == case_id)
                    .order_by(VideoTagRow.normalized_tag.asc())
                ).all()
            )
            if tags:
                sources.append(
                    AnalysisSource(
                        kind="METADATA",
                        source_id=case.id,
                        field="tags",
                        value=json.dumps(tags, ensure_ascii=False, separators=(",", ":")),
                    )
                )
            segments = session.scalars(
                select(TranscriptSegmentRow)
                .where(TranscriptSegmentRow.case_id == case_id)
                .order_by(TranscriptSegmentRow.seq.asc())
            ).all()
            sources.extend(
                AnalysisSource(
                    kind="TRANSCRIPT_SEGMENT", source_id=row.id, field="text", value=row.text
                )
                for row in segments
                if row.text.strip()
            )
            comments = session.scalars(
                select(VideoCommentRow)
                .where(VideoCommentRow.case_id == case_id)
                .order_by(VideoCommentRow.id.asc())
            ).all()
            sources.extend(
                AnalysisSource(kind="COMMENT", source_id=row.id, field="content", value=row.content)
                for row in comments
                if row.content.strip()
            )
            revision = session.scalar(
                select(CaseRevisionRow)
                .where(
                    CaseRevisionRow.case_id == case_id,
                    CaseRevisionRow.revision_no == expected_revision,
                )
                .order_by(CaseRevisionRow.id.asc())
            )
            if revision is not None:
                after = json.loads(revision.after_json)
                for field in (
                    "title",
                    "tags",
                    "transcript",
                    "description",
                    "published_at",
                    "views",
                    "likes",
                ):
                    value = after.get(field)
                    if value is not None and str(value).strip():
                        sources.append(
                            AnalysisSource(
                                kind="METADATA",
                                source_id=revision.id,
                                field=field,
                                value=json.dumps(value, ensure_ascii=False)
                                if isinstance(value, list)
                                else str(value),
                            )
                        )
            terms = session.scalars(
                select(PsychTermRow)
                .where(
                    PsychTermRow.status == "ACTIVE",
                    PsychTermRow.approved_at.is_not(None),
                    PsychTermRow.approved_by.is_not(None),
                )
                .order_by(PsychTermRow.id.asc())
            ).all()
            categories = session.scalars(
                select(ContentCategoryRow)
                .where(ContentCategoryRow.active.is_(True))
                .order_by(ContentCategoryRow.id.asc())
            ).all()
            return CaseAnalysisInput(
                case_id=case.id,
                revision=case.revision,
                sources=tuple(sources),
                active_terms=tuple(
                    AnalysisTermOption(
                        term_id=row.id,
                        canonical_name=row.canonical_name,
                        definition=row.definition,
                    )
                    for row in terms
                ),
                active_categories=tuple(
                    AnalysisCategoryOption(
                        category_id=row.id, name=row.name, definition=row.definition
                    )
                    for row in categories
                ),
            )

    def get_analysis_replay(self, scope_key: str) -> CaseAnalysisResult | None:
        """通过job幂等键回读成功分析及当前案例指针。"""
        with session_scope(self._factory) as session:
            row = session.scalar(
                select(CaseAnalysisRow)
                .join(JobRunRow, JobRunRow.id == CaseAnalysisRow.job_id)
                .where(
                    JobRunRow.idempotency_key == scope_key,
                    CaseAnalysisRow.status == JobState.SUCCESS.value,
                )
                .order_by(CaseAnalysisRow.created_at.asc())
            )
            if row is None:
                return None
            case = session.get(VideoCaseRow, row.case_id)
            return CaseAnalysisResult(
                analysis_id=row.id,
                case_id=row.case_id,
                version_no=row.version_no,
                source_case_revision=row.source_case_revision,
                input_hash=row.input_hash,
                current_analysis_id=case.current_analysis_id if case else None,
                analysis_stale=case.analysis_stale if case else True,
                replayed=True,
            )

    def save_case_analysis(
        self,
        command: AnalyzeCaseCommand,
        analysis_input: CaseAnalysisInput,
        analysis: StructuredCaseAnalysis,
        input_hash: str,
        scope_key: str,
        created_at: datetime,
    ) -> CaseAnalysisResult:
        """在同一事务保存分析、分类、词标签，并条件切换当前指针。"""
        analysis_id = uuid4().hex
        try:
            with session_scope(self._factory) as session:
                job = session.get(JobRunRow, command.job_id)
                if job is None:
                    job = JobRunRow(
                        id=command.job_id,
                        job_type="CASE_ANALYSIS",
                        idempotency_key=scope_key,
                        status=JobState.RUNNING.value,
                        scheduled_for=created_at,
                        attempt=1,
                        lease_until=None,
                        started_at=created_at,
                        finished_at=None,
                        error_code=None,
                        error_detail=None,
                    )
                    session.add(job)
                    session.flush()
                elif job.idempotency_key != scope_key:
                    raise DomainError("analysis_idempotency_conflict")
                existing = session.scalar(
                    select(CaseAnalysisRow).where(CaseAnalysisRow.job_id == command.job_id)
                )
                if existing is not None:
                    if existing.input_hash != input_hash:
                        raise DomainError("analysis_idempotency_conflict")
                    case = session.get(VideoCaseRow, command.case_id)
                    return CaseAnalysisResult(
                        analysis_id=existing.id,
                        case_id=existing.case_id,
                        version_no=existing.version_no,
                        source_case_revision=existing.source_case_revision,
                        input_hash=existing.input_hash,
                        current_analysis_id=case.current_analysis_id if case else None,
                        analysis_stale=case.analysis_stale if case else True,
                        replayed=True,
                    )
                version_no = (
                    session.scalar(
                        select(func.max(CaseAnalysisRow.version_no)).where(
                            CaseAnalysisRow.case_id == command.case_id
                        )
                    )
                    or 0
                ) + 1
                evidence_json = json.dumps(
                    {
                        "conclusions": [
                            [ref.model_dump(mode="json") for ref in item.evidence]
                            for item in analysis.conclusions
                        ],
                        "categories": [
                            [ref.model_dump(mode="json") for ref in item.evidence]
                            for item in analysis.categories
                        ],
                        "term_labels": [
                            [ref.model_dump(mode="json") for ref in item.evidence]
                            for item in analysis.term_labels
                        ],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                session.add(
                    CaseAnalysisRow(
                        id=analysis_id,
                        case_id=command.case_id,
                        summary=analysis.summary,
                        psychology_json=analysis.model_dump_json(),
                        evidence_json=evidence_json,
                        model_provider="fake",
                        model_name="structured-analysis-v1",
                        prompt_version="case-analysis-prompt-v1",
                        input_hash=input_hash,
                        created_at=created_at,
                        version_no=version_no,
                        source_case_revision=analysis_input.revision,
                        status=JobState.SUCCESS.value,
                        job_id=command.job_id,
                    )
                )
                for label in analysis.categories:
                    session.add(
                        CaseCategoryRow(
                            case_id=command.case_id,
                            category_id=label.category_id,
                            confidence=label.confidence,
                            source="LLM",
                            analysis_id=analysis_id,
                        )
                    )
                for label in analysis.term_labels:
                    session.add(
                        CaseTermLabelRow(
                            case_id=command.case_id,
                            term_id=label.term_id,
                            analysis_id=analysis_id,
                            confidence=label.confidence,
                            evidence_json=json.dumps(
                                [ref.model_dump(mode="json") for ref in label.evidence],
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            source="LLM",
                        )
                    )
                session.flush()
                pointer = session.execute(
                    update(VideoCaseRow)
                    .where(
                        VideoCaseRow.id == command.case_id,
                        VideoCaseRow.revision == analysis_input.revision,
                        VideoCaseRow.deleted_at.is_(None),
                    )
                    .values(current_analysis_id=analysis_id, analysis_stale=False)
                )
                job.status = JobState.SUCCESS.value
                job.finished_at = created_at
                session.flush()
                activated = pointer.rowcount == 1
                return CaseAnalysisResult(
                    analysis_id=analysis_id,
                    case_id=command.case_id,
                    version_no=version_no,
                    source_case_revision=analysis_input.revision,
                    input_hash=input_hash,
                    current_analysis_id=analysis_id if activated else None,
                    analysis_stale=not activated,
                    replayed=False,
                )
        except DomainError:
            raise
        except IntegrityError as error:
            raise DomainError("analysis_persistence_failed") from error
