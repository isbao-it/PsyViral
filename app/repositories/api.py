"""卡12 API 专用真 SQLite 投影与任务受理仓储。"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import (
    AIProposal as AIProposalRow,
)
from app.db.models import (
    CaseAnalysis as CaseAnalysisRow,
)
from app.db.models import (
    ChatMessage as ChatMessageRow,
)
from app.db.models import (
    ChatSession as ChatSessionRow,
)
from app.db.models import (
    GuestDevice as GuestDeviceRow,
)
from app.db.models import (
    JobRun as JobRunRow,
)
from app.db.models import (
    JobStep as JobStepRow,
)
from app.db.models import (
    LexiconCandidate as LexiconCandidateRow,
)
from app.db.models import (
    ScriptDocument as ScriptDocumentRow,
)
from app.db.models import (
    ScriptVersion as ScriptVersionRow,
)
from app.db.models import (
    TermClusterMember as TermClusterMemberRow,
)
from app.db.models import (
    UsageDaily as UsageDailyRow,
)
from app.db.models import (
    VideoCase as VideoCaseRow,
)
from app.db.models import (
    VideoTag as VideoTagRow,
)
from app.db.models import (
    WeeklyRunInput as WeeklyRunInputRow,
)
from app.db.session import session_scope
from app.domain.entities import DomainError, JobState, PrincipalType, SessionOwner, UsagePrincipal
from app.domain.ports import ApiReadRepositoryPort


def _owner_condition(owner: SessionOwner):  # type: ignore[no-untyped-def]
    """把唯一所有者转换为SQL条件，调用方已通过领域真值表校验。"""
    if owner.user_id is not None:
        return ChatSessionRow.user_id == owner.user_id
    return ChatSessionRow.guest_device_id == owner.guest_device_id


def _next_cursor(rows: Sequence[Mapping[str, object]], limit: int, key: str) -> str | None:
    """仅在取满一页时返回最后一项稳定ID。"""
    return str(rows[-1][key]) if len(rows) == limit and rows else None


class ApiReadRepository(ApiReadRepositoryPort):
    """使用短事务返回逐字段安全投影，绝不向上层交付ORM行。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次公开调用创建独立Session的工厂。"""
        self._factory = factory

    def accept_job(
        self,
        *,
        job_type: str,
        idempotency_key: str,
        payload_hash: str,
        scheduled_for: datetime,
        step_name: str,
        conflict_code: str = "immutable_history",
        payload: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], bool]:
        """用现有任务唯一键原子受理，并冻结已校验的执行载荷和原hash。"""
        job_id = secrets.token_hex(16)
        checkpoint = json.dumps(
            {"api_payload_hash": payload_hash, "api_payload": payload or {}},
            separators=(",", ":"),
            sort_keys=True,
        )
        try:
            with session_scope(self._factory) as database:
                database.add(
                    JobRunRow(
                        id=job_id,
                        job_type=job_type,
                        idempotency_key=idempotency_key,
                        status=JobState.RUNNING.value,
                        scheduled_for=scheduled_for,
                        attempt=1,
                        lease_until=None,
                        started_at=None,
                        finished_at=None,
                        error_code=None,
                        error_detail=None,
                    )
                )
                database.add(
                    JobStepRow(
                        job_id=job_id,
                        step_name=step_name,
                        status=JobState.RUNNING.value,
                        checkpoint_json=checkpoint,
                        attempt=1,
                        started_at=None,
                        finished_at=None,
                    )
                )
            return {
                "job_id": job_id,
                "state": JobState.RUNNING.value,
                "accepted_at": scheduled_for,
            }, False
        except IntegrityError:
            with session_scope(self._factory) as database:
                row = database.scalar(
                    select(JobRunRow).where(
                        JobRunRow.job_type == job_type,
                        JobRunRow.idempotency_key == idempotency_key,
                    )
                )
                if row is None:
                    raise DomainError("lease_conflict") from None
                stored_hash = database.scalar(
                    select(JobStepRow.checkpoint_json).where(
                        JobStepRow.job_id == row.id,
                        JobStepRow.step_name == step_name,
                    )
                )
                try:
                    same_payload = (
                        json.loads(stored_hash or "{}").get("api_payload_hash") == payload_hash
                    )
                except (TypeError, ValueError):
                    same_payload = False
                if not same_payload:
                    raise DomainError(conflict_code) from None
                try:
                    decoded = json.loads(stored_hash or "{}")
                except (TypeError, ValueError):
                    decoded = {}
                if "api_payload" not in decoded:
                    # 旧记录只有hash时，仅同键同载荷重放可原子补上本次已校验载荷。
                    changed = database.execute(
                        update(JobStepRow)
                        .where(
                            JobStepRow.job_id == row.id,
                            JobStepRow.step_name == step_name,
                            JobStepRow.checkpoint_json == stored_hash,
                        )
                        .values(
                            checkpoint_json=json.dumps(
                                {"api_payload_hash": payload_hash, "api_payload": payload or {}},
                                separators=(",", ":"),
                                sort_keys=True,
                            )
                        )
                    )
                    if changed.rowcount != 1:
                        raise DomainError(conflict_code) from None
                return {
                    "job_id": row.id,
                    "state": row.status,
                    "accepted_at": row.scheduled_for,
                }, True

    def get_job(self, job_id: str) -> Mapping[str, object] | None:
        """逐字段投影任务和步骤；失败详情只保留公开错误码。"""
        with self._factory() as database:
            row = database.get(JobRunRow, job_id)
            if row is None:
                return None
            steps = database.scalars(
                select(JobStepRow).where(JobStepRow.job_id == job_id).order_by(JobStepRow.step_name)
            ).all()
            return {
                "job_id": row.id,
                "job_type": row.job_type,
                "state": row.status,
                "attempt": row.attempt,
                "scheduled_for": row.scheduled_for,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
                "steps": [
                    {
                        "name": item.step_name,
                        "state": item.status,
                        "attempt": item.attempt,
                        "started_at": item.started_at,
                        "finished_at": item.finished_at,
                    }
                    for item in steps
                ],
                "error": None if row.error_code is None else {"code": row.error_code},
            }

    def list_job_inputs(
        self, job_id: str, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """按ID游标读取输入定位和hash，排除input_json与error原文。"""
        with self._factory() as database:
            run_id = database.scalar(
                select(JobRunRow.id).where(
                    JobRunRow.id == job_id,
                    JobRunRow.job_type == "WEEKLY_LEXICON",
                )
            )
            if run_id is None:
                raise DomainError("not_found")
            statement = select(WeeklyRunInputRow).where(WeeklyRunInputRow.run_id == job_id)
            if cursor is not None:
                statement = statement.where(WeeklyRunInputRow.id > cursor)
            rows = database.scalars(statement.order_by(WeeklyRunInputRow.id).limit(limit)).all()
            items = [
                {
                    "input_id": row.id,
                    "case_id": row.case_id,
                    "case_revision_id": row.case_revision_id,
                    "analysis_id": row.analysis_id,
                    "input_hash": row.input_hash,
                    "status": row.status,
                    "error_code": None if row.error is None else "input_failed",
                }
                for row in rows
            ]
            return items, _next_cursor(items, limit, "input_id")

    def list_candidates(
        self, status: str, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """读取候选及词簇表面词，证据仅返回稳定定位的空安全集合。"""
        with self._factory() as database:
            statement = select(LexiconCandidateRow).where(LexiconCandidateRow.status == status)
            if cursor is not None:
                statement = statement.where(LexiconCandidateRow.id > cursor)
            rows = database.scalars(statement.order_by(LexiconCandidateRow.id).limit(limit)).all()
            items = [self._candidate_projection(database, row) for row in rows]
            return items, _next_cursor(items, limit, "candidate_id")

    def get_candidate(self, candidate_id: str) -> Mapping[str, object] | None:
        """按主键读取审核所需候选投影。"""
        with self._factory() as database:
            row = database.get(LexiconCandidateRow, candidate_id)
            return None if row is None else self._candidate_projection(database, row)

    def list_cases(
        self,
        *,
        search_text: str | None,
        platform: str | None,
        visible: bool | None,
        cursor: str | None,
        limit: int,
        include_hidden: bool,
    ) -> tuple[Sequence[Mapping[str, object]], str | None, int]:
        """按可信管理员开关和白名单条件投影案例列表。"""
        conditions = []
        if not include_hidden:
            conditions.extend([VideoCaseRow.visible.is_(True), VideoCaseRow.deleted_at.is_(None)])
        elif visible is not None:
            conditions.append(VideoCaseRow.visible.is_(visible))
        if search_text:
            conditions.append(VideoCaseRow.title.contains(search_text))
        if platform:
            conditions.append(VideoCaseRow.platform == platform)
        if cursor is not None:
            conditions.append(VideoCaseRow.id > cursor)
        with self._factory() as database:
            total_conditions = [item for item in conditions if item is not None]
            total = database.scalar(
                select(func.count()).select_from(VideoCaseRow).where(*total_conditions)
            )
            rows = database.scalars(
                select(VideoCaseRow).where(*total_conditions).order_by(VideoCaseRow.id).limit(limit)
            ).all()
            items = [self._case_list_projection(database, row) for row in rows]
            return items, _next_cursor(items, limit, "id"), int(total or 0)

    def get_case(self, case_id: str, *, include_hidden: bool) -> Mapping[str, object] | None:
        """返回案例详情的允许字段，正文仅表现是否存在。"""
        with self._factory() as database:
            statement = select(VideoCaseRow).where(VideoCaseRow.id == case_id)
            if not include_hidden:
                statement = statement.where(
                    VideoCaseRow.visible.is_(True), VideoCaseRow.deleted_at.is_(None)
                )
            row = database.scalar(statement)
            if row is None:
                return None
            tags = tuple(
                database.scalars(
                    select(VideoTagRow.tag)
                    .where(VideoTagRow.case_id == row.id)
                    .order_by(VideoTagRow.tag)
                ).all()
            )
            return {
                "id": row.id,
                "title": row.title,
                "platform": row.platform,
                "tags": tags,
                "visible": row.visible,
                "revision": row.revision,
                "current_analysis_id": row.current_analysis_id,
                "analysis_stale": row.analysis_stale,
                "transcript_available": bool(row.transcript),
                "transcript_source": row.transcript_source,
                "duplicate_of_id": row.duplicate_of_id,
            }

    def list_case_duplicates(self, case_id: str) -> Sequence[Mapping[str, object]]:
        """只投影数据库已记录的精确重复关系。"""
        with self._factory() as database:
            exists = database.get(VideoCaseRow, case_id)
            if exists is None:
                raise DomainError("not_found")
            rows = database.scalars(
                select(VideoCaseRow)
                .where(
                    or_(
                        VideoCaseRow.duplicate_of_id == case_id,
                        and_(
                            VideoCaseRow.id == case_id,
                            VideoCaseRow.duplicate_of_id.is_not(None),
                        ),
                    )
                )
                .order_by(VideoCaseRow.id)
            ).all()
            return [{"case_id": row.id, "match": "exact_reference", "score": 1.0} for row in rows]

    def get_guest_quota(self, guest_device_id: str) -> Mapping[str, object] | None:
        """返回游客服务端计数与派生剩余额度。"""
        with self._factory() as database:
            row = database.get(GuestDeviceRow, guest_device_id)
            if row is None:
                return None
            remaining = max(0, row.total_limit - row.used_count - row.reserved_count)
            return {
                "guest_id": row.id,
                "limit": row.total_limit,
                "used": row.used_count,
                "reserved": row.reserved_count,
                "remaining": remaining,
                "registration_required": remaining == 0,
            }

    def get_usage(self, principal: UsagePrincipal) -> Mapping[str, object]:
        """聚合业务日表，数字token是计量而非认证凭证。"""
        if principal.principal_type is PrincipalType.USER:
            principal_id = principal.user_id or ""
        elif principal.principal_type is PrincipalType.GUEST:
            principal_id = principal.guest_device_id or ""
        else:
            principal_id = "SYSTEM"
        with self._factory() as database:
            values = database.execute(
                select(
                    func.coalesce(func.sum(UsageDailyRow.request_count), 0),
                    func.coalesce(func.sum(UsageDailyRow.input_tokens), 0),
                    func.coalesce(func.sum(UsageDailyRow.output_tokens), 0),
                    func.coalesce(func.sum(UsageDailyRow.estimated_cost), 0.0),
                ).where(
                    UsageDailyRow.principal_type == principal.principal_type.value,
                    UsageDailyRow.principal_id == principal_id,
                )
            ).one()
            return {
                "request_count": int(values[0]),
                "input_tokens": int(values[1]),
                "output_tokens": int(values[2]),
                "estimated_cost": float(values[3]),
            }

    def list_sessions(
        self, owner: SessionOwner, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """读取自有未删除会话并投影侧栏字段。"""
        with self._factory() as database:
            statement = select(ChatSessionRow).where(
                _owner_condition(owner), ChatSessionRow.deleted_at.is_(None)
            )
            if cursor is not None:
                statement = statement.where(ChatSessionRow.id > cursor)
            rows = database.scalars(statement.order_by(ChatSessionRow.id).limit(limit)).all()
            items = [
                {"id": row.id, "title": row.title, "updated_at": row.updated_at} for row in rows
            ]
            return items, _next_cursor(items, limit, "id")

    def get_session_detail(
        self, session_id: str, owner: SessionOwner
    ) -> Mapping[str, object] | None:
        """在所有权根下投影当前剧本与待处理提案。"""
        with self._factory() as database:
            session = database.scalar(
                select(ChatSessionRow).where(
                    ChatSessionRow.id == session_id,
                    _owner_condition(owner),
                    ChatSessionRow.deleted_at.is_(None),
                )
            )
            if session is None:
                return None
            document = database.scalar(
                select(ScriptDocumentRow).where(ScriptDocumentRow.session_id == session_id)
            )
            script = None
            pending: list[str] = []
            if document is not None:
                content = ""
                if document.current_version_id is not None:
                    version = database.get(ScriptVersionRow, document.current_version_id)
                    content = "" if version is None else version.content
                script = {
                    "id": document.id,
                    "current_version_id": document.current_version_id,
                    "last_ai_version_id": document.last_ai_version_id,
                    "content": content,
                }
                pending = list(
                    database.scalars(
                        select(AIProposalRow.id)
                        .where(
                            AIProposalRow.script_id == document.id,
                            AIProposalRow.status == "PENDING",
                        )
                        .order_by(AIProposalRow.id)
                    ).all()
                )
            return {
                "id": session.id,
                "title": session.title,
                "revision": session.revision,
                "script": script,
                "pending_proposals": pending,
                "selected_scoring_run_id": session.selected_scoring_run_id,
                "confirmed_direction": (
                    json.loads(session.confirmed_direction_json)
                    if session.confirmed_direction_json
                    else None
                ),
            }

    def list_messages(
        self, session_id: str, owner: SessionOwner, before: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """先验证会话根归属，再按倒序游标读取消息。"""
        with self._factory() as database:
            authorized = database.scalar(
                select(ChatSessionRow.id).where(
                    ChatSessionRow.id == session_id,
                    _owner_condition(owner),
                    ChatSessionRow.deleted_at.is_(None),
                )
            )
            if authorized is None:
                raise DomainError("not_found")
            statement = select(ChatMessageRow).where(ChatMessageRow.session_id == session_id)
            if before is not None:
                before_seq = database.scalar(
                    select(ChatMessageRow.sequence_no).where(ChatMessageRow.id == before)
                )
                if before_seq is not None:
                    statement = statement.where(ChatMessageRow.sequence_no < before_seq)
            rows = database.scalars(
                statement.order_by(ChatMessageRow.sequence_no.desc()).limit(limit)
            ).all()
            items = [
                {
                    "id": row.id,
                    "role": row.role,
                    "content": row.content,
                    "sequence_no": row.sequence_no,
                    "created_at": row.created_at,
                }
                for row in reversed(rows)
            ]
            return items, (items[0]["id"] if len(items) == limit and items else None)

    @staticmethod
    def _candidate_projection(database: Session, row: LexiconCandidateRow) -> Mapping[str, object]:
        """逐字段构造候选DTO原料，永不复制提取证据原文。"""
        aliases = tuple(
            database.scalars(
                select(TermClusterMemberRow.surface_form)
                .where(TermClusterMemberRow.cluster_id == row.cluster_id)
                .order_by(TermClusterMemberRow.normalized_form)
            ).all()
        )
        return {
            "candidate_id": row.id,
            "statistics_set_id": row.statistics_set_id,
            "proposed_name": row.proposed_name,
            "aliases": aliases,
            "four_week_documents": row.four_week_documents,
            "weekly_documents": (),
            "active_weeks": row.active_weeks,
            "evidence_cases": (),
        }

    @staticmethod
    def _case_list_projection(database: Session, row: VideoCaseRow) -> Mapping[str, object]:
        """逐字段构造案例列表DTO原料。"""
        analysis_version = None
        if row.current_analysis_id is not None:
            analysis_version = database.scalar(
                select(CaseAnalysisRow.version_no).where(
                    CaseAnalysisRow.id == row.current_analysis_id
                )
            )
        tags = tuple(
            database.scalars(
                select(VideoTagRow.tag)
                .where(VideoTagRow.case_id == row.id)
                .order_by(VideoTagRow.tag)
            ).all()
        )
        return {
            "id": row.id,
            "title": row.title,
            "platform": row.platform,
            "collected_at": row.collected_at,
            "terms": tags,
            "views": row.views,
            "likes": row.likes,
            "revision": row.revision,
            "analysis_version": analysis_version,
            "duplicate_of_id": row.duplicate_of_id,
        }
