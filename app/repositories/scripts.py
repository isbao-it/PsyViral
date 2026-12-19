"""剧本聚合仓储：以单事务维护版本指针、终态和唯一审计。"""

from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Sequence
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import AIProposal as AIProposalRow
from app.db.models import ChatMessage as ChatMessageRow
from app.db.models import ChatSession as ChatSessionRow
from app.db.models import ProposalDecision as ProposalDecisionRow
from app.db.models import ScoringRun as ScoringRunRow
from app.db.models import ScriptDocument as ScriptDocumentRow
from app.db.models import ScriptVersion as ScriptVersionRow
from app.db.session import session_scope
from app.domain.entities import (
    AIProposal,
    AppendCreativeTurnCommand,
    AppendUserEditCommand,
    BindScoringRunCommand,
    CoauthorContext,
    CoauthorContextQuery,
    ConfirmDirectionCommand,
    ConfirmedDirection,
    ConfirmedDirectionResult,
    CreateInitialScriptCommand,
    CreativeReplayQuery,
    CreativeTurnResult,
    DecideProposalCommand,
    DiffResult,
    DomainError,
    Message,
    MessageRole,
    ProposalDecision,
    ProposalDecisionRecord,
    ProposalDecisionResult,
    ProposalTerminalDecision,
    ScriptDocument,
    ScriptMutationResult,
    ScriptOrigin,
    ScriptVersion,
    SessionOwner,
)
from app.domain.ports import ClockPort, ScriptRepositoryPort, SessionRepositoryPort
from app.repositories.scoring import ScoringRepository
from app.repositories.sessions import SessionRepository


def _owner_condition(owner: SessionOwner) -> ColumnElement[bool]:
    """按可信主体构造根会话授权条件。"""
    if owner.user_id is not None:
        return ChatSessionRow.user_id == owner.user_id
    return ChatSessionRow.guest_device_id == owner.guest_device_id


def _document(row: ScriptDocumentRow) -> ScriptDocument:
    """把文档ORM行复制为脱离事务的领域投影。"""
    return ScriptDocument(
        id=row.id,
        session_id=row.session_id,
        title=row.title,
        current_version_id=row.current_version_id,
        last_ai_version_id=row.last_ai_version_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _version(row: ScriptVersionRow) -> ScriptVersion:
    """把只追加版本ORM行复制为领域投影。"""
    return ScriptVersion(
        id=row.id,
        script_id=row.script_id,
        version_no=row.version_no,
        base_version_id=row.base_version_id,
        origin=ScriptOrigin(row.origin),
        content=row.content,
        unified_diff=row.unified_diff,
        content_hash=row.content_hash,
        created_at=row.created_at,
    )


def _proposal(row: AIProposalRow) -> AIProposal:
    """把物理status逐字映射为领域decision。"""
    return AIProposal(
        id=row.id,
        script_id=row.script_id,
        session_id=row.session_id,
        based_on_version_id=row.based_on_version_id,
        content=row.content,
        decision=ProposalDecision(row.status),
        unified_diff=row.unified_diff,
        created_at=row.created_at,
        decided_at=row.decided_at,
    )


def _decision(row: ProposalDecisionRow) -> ProposalDecisionRecord:
    """把唯一决策ORM行复制为只读审计投影。"""
    return ProposalDecisionRecord(
        id=row.id,
        proposal_id=row.proposal_id,
        decision=ProposalDecision(row.decision),
        expected_version_id=row.expected_version_id,
        resulting_version_id=row.resulting_version_id,
        created_at=row.created_at,
    )


def _empty_diff(before: str, after: str) -> DiffResult:
    """生成供卡11传输的即时统一diff，不改写卡05持久化语义。"""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile="before",
        tofile="after",
        n=3,
        lineterm="\n",
    )
    return DiffResult(
        unified_diff="".join(lines),
        line_changes=(),
        inline_changes=(),
        before_ends_with_newline=before.endswith("\n"),
        after_ends_with_newline=after.endswith("\n"),
    )


def _confirmed_direction(raw: str, scoring_run_id: str | None = None) -> ConfirmedDirection:
    """把规范确认JSON恢复为领域对象，并附当前绑定评分。"""
    value = json.loads(raw)
    return ConfirmedDirection(
        schema_version=value["schema_version"],
        category_id=value["category_id"],
        category_name=value["category_name"],
        user_direction=value["user_direction"],
        evidence_case_ids=tuple(value["evidence_case_ids"]),
        trend_input_hash=value["trend_input_hash"],
        confirmed_at=value["confirmed_at"],
        selected_scoring_run_id=scoring_run_id,
    )


def _owned_document(
    database: Session, script_id: str, owner: SessionOwner
) -> ScriptDocumentRow | None:
    """沿未删根会话读取授权文档，隐藏跨主体存在性。"""
    return database.scalar(
        select(ScriptDocumentRow)
        .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
        .where(
            ScriptDocumentRow.id == script_id,
            _owner_condition(owner),
            ChatSessionRow.deleted_at.is_(None),
        )
    )


class ScriptRepository(ScriptRepositoryPort):
    """用一个数据库事务维护剧本文档、版本、提案与决策。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次公开调用创建独立Session的工厂。"""
        self._factory = factory

    def create_initial(self, command: CreateInitialScriptCommand) -> ScriptMutationResult:
        """原子写入文档和INITIAL v1，重复会话绝不覆盖。"""
        try:
            with session_scope(self._factory) as database:
                authorized = database.scalar(
                    select(ChatSessionRow.id).where(
                        ChatSessionRow.id == command.session_id,
                        _owner_condition(command.owner),
                        ChatSessionRow.deleted_at.is_(None),
                    )
                )
                if authorized is None:
                    raise DomainError("not_found")
                if (
                    database.scalar(
                        select(ScriptDocumentRow.id).where(
                            ScriptDocumentRow.session_id == command.session_id
                        )
                    )
                    is not None
                ):
                    raise DomainError("script_already_exists")
                document_row = ScriptDocumentRow(
                    id=command.script_id,
                    session_id=command.session_id,
                    title=command.title,
                    current_version_id=None,
                    last_ai_version_id=None,
                    created_at=command.created_at,
                    updated_at=command.created_at,
                )
                database.add(document_row)
                database.flush()
                version_row = ScriptVersionRow(
                    id=command.version_id,
                    script_id=command.script_id,
                    version_no=1,
                    base_version_id=None,
                    origin=ScriptOrigin.INITIAL.value,
                    content=command.content,
                    unified_diff="",
                    content_hash=command.content_hash,
                    created_at=command.created_at,
                )
                database.add(version_row)
                database.flush()
                document_row.current_version_id = command.version_id
                database.flush()
                return ScriptMutationResult(
                    document=_document(document_row),
                    version=_version(version_row),
                    appended=True,
                    superseded_proposals=(),
                )
        except IntegrityError as error:
            raise DomainError("script_already_exists") from error

    def get_document_owned(self, script_id: str, owner: SessionOwner) -> ScriptDocument | None:
        """按根会话授权返回文档，不存在或不可见时为None。"""
        with session_scope(self._factory) as database:
            row = _owned_document(database, script_id, owner)
            return None if row is None else _document(row)

    def get_version_owned(self, version_id: str, owner: SessionOwner) -> ScriptVersion | None:
        """按根会话授权返回版本，不存在或不可见时为None。"""
        statement = (
            select(ScriptVersionRow)
            .join(ScriptDocumentRow, ScriptVersionRow.script_id == ScriptDocumentRow.id)
            .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
            .where(
                ScriptVersionRow.id == version_id,
                _owner_condition(owner),
                ChatSessionRow.deleted_at.is_(None),
            )
        )
        with session_scope(self._factory) as database:
            row = database.scalar(statement)
            return None if row is None else _version(row)

    def list_versions_owned(self, script_id: str, owner: SessionOwner) -> Sequence[ScriptVersion]:
        """按version_no与ID稳定返回自有文档历史。"""
        with session_scope(self._factory) as database:
            if _owned_document(database, script_id, owner) is None:
                return []
            rows = database.scalars(
                select(ScriptVersionRow)
                .where(ScriptVersionRow.script_id == script_id)
                .order_by(ScriptVersionRow.version_no.asc(), ScriptVersionRow.id.asc())
            ).all()
            return [_version(row) for row in rows]

    def get_proposal_owned(self, proposal_id: str, owner: SessionOwner) -> AIProposal | None:
        """按根会话授权返回提案，不存在或不可见时为None。"""
        statement = (
            select(AIProposalRow)
            .join(ScriptDocumentRow, AIProposalRow.script_id == ScriptDocumentRow.id)
            .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
            .where(
                AIProposalRow.id == proposal_id,
                _owner_condition(owner),
                ChatSessionRow.deleted_at.is_(None),
            )
        )
        with session_scope(self._factory) as database:
            row = database.scalar(statement)
            return None if row is None else _proposal(row)

    def list_proposals_owned(self, script_id: str, owner: SessionOwner) -> Sequence[AIProposal]:
        """按创建时间与ID稳定返回自有文档提案。"""
        with session_scope(self._factory) as database:
            if _owned_document(database, script_id, owner) is None:
                return []
            rows = database.scalars(
                select(AIProposalRow)
                .where(AIProposalRow.script_id == script_id)
                .order_by(AIProposalRow.created_at.asc(), AIProposalRow.id.asc())
            ).all()
            return [_proposal(row) for row in rows]

    def get_decision_owned(
        self, proposal_id: str, owner: SessionOwner
    ) -> ProposalDecisionRecord | None:
        """按根会话授权返回唯一决策审计。"""
        statement = (
            select(ProposalDecisionRow)
            .join(AIProposalRow, ProposalDecisionRow.proposal_id == AIProposalRow.id)
            .join(ScriptDocumentRow, AIProposalRow.script_id == ScriptDocumentRow.id)
            .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
            .where(
                ProposalDecisionRow.proposal_id == proposal_id,
                _owner_condition(owner),
                ChatSessionRow.deleted_at.is_(None),
            )
        )
        with session_scope(self._factory) as database:
            row = database.scalar(statement)
            return None if row is None else _decision(row)

    def append_user_edit(self, command: AppendUserEditCommand) -> ScriptMutationResult:
        """核对current后追加USER_EDIT，并在同事务淘汰过期提案。"""
        try:
            with session_scope(self._factory) as database:
                document_row = _owned_document(database, command.script_id, command.owner)
                if document_row is None:
                    raise DomainError("not_found")
                if document_row.current_version_id != command.expected_version_id:
                    raise DomainError("script_version_conflict")
                current_row = database.get(ScriptVersionRow, command.expected_version_id)
                if current_row is None:
                    raise DomainError("not_found")
                if current_row.content == command.content:
                    return ScriptMutationResult(
                        document=_document(document_row),
                        version=_version(current_row),
                        appended=False,
                        superseded_proposals=(),
                    )
                version_no = database.scalar(
                    select(func.max(ScriptVersionRow.version_no)).where(
                        ScriptVersionRow.script_id == command.script_id
                    )
                )
                version_row = ScriptVersionRow(
                    id=command.new_version_id,
                    script_id=command.script_id,
                    version_no=(version_no or 0) + 1,
                    base_version_id=command.expected_version_id,
                    origin=ScriptOrigin.USER_EDIT.value,
                    content=command.content,
                    unified_diff=command.unified_diff,
                    content_hash=command.content_hash,
                    created_at=command.created_at,
                )
                database.add(version_row)
                database.flush()
                changed = database.execute(
                    update(ScriptDocumentRow)
                    .where(
                        ScriptDocumentRow.id == command.script_id,
                        ScriptDocumentRow.current_version_id == command.expected_version_id,
                    )
                    .values(
                        current_version_id=command.new_version_id,
                        updated_at=command.created_at,
                    )
                )
                if changed.rowcount != 1:
                    raise DomainError("script_version_conflict")
                database.refresh(document_row)
                superseded = self._supersede_stale(
                    database, command.script_id, command.new_version_id, command.created_at
                )
                return ScriptMutationResult(
                    document=_document(document_row),
                    version=_version(version_row),
                    appended=True,
                    superseded_proposals=superseded,
                )
        except IntegrityError as error:
            raise DomainError("script_version_conflict") from error

    def decide_proposal(self, command: DecideProposalCommand) -> ProposalDecisionResult:
        """条件终决提案，并在采纳时原子追加版本、切指针和淘汰旧提案。"""
        try:
            with session_scope(self._factory) as database:
                owned_proposals = (
                    select(AIProposalRow.id)
                    .join(ScriptDocumentRow, AIProposalRow.script_id == ScriptDocumentRow.id)
                    .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
                    .where(
                        AIProposalRow.id == command.proposal_id,
                        _owner_condition(command.owner),
                        ChatSessionRow.deleted_at.is_(None),
                    )
                )
                conditions = [
                    AIProposalRow.id == command.proposal_id,
                    AIProposalRow.status == ProposalDecision.PENDING.value,
                    AIProposalRow.id.in_(owned_proposals),
                ]
                if command.target is ProposalTerminalDecision.ACCEPTED:
                    current_scripts = select(ScriptDocumentRow.id).where(
                        ScriptDocumentRow.current_version_id == command.expected_version_id
                    )
                    conditions.extend(
                        (
                            AIProposalRow.based_on_version_id == command.expected_version_id,
                            AIProposalRow.script_id.in_(current_scripts),
                        )
                    )
                # 为什么：SQLite延迟事务若先SELECT再UPDATE，会在双线程中形成锁升级冲突。
                # 把授权、PENDING和基线全部放进第一条写语句，等待后自然得到唯一胜者。
                changed = database.execute(
                    update(AIProposalRow)
                    .where(*conditions)
                    .values(status=command.target.value, decided_at=command.decided_at)
                )
                if changed.rowcount != 1:
                    proposal_row = database.scalar(
                        select(AIProposalRow).where(AIProposalRow.id.in_(owned_proposals))
                    )
                    if proposal_row is None:
                        raise DomainError("not_found")
                    if proposal_row.status != ProposalDecision.PENDING.value:
                        raise DomainError("invalid_proposal_transition")
                    raise DomainError("proposal_version_conflict")
                proposal_row = database.get(AIProposalRow, command.proposal_id)
                if proposal_row is None:
                    raise DomainError("not_found")
                document_row = database.get(ScriptDocumentRow, proposal_row.script_id)
                if document_row is None:
                    raise DomainError("not_found")
                resulting_row: ScriptVersionRow | None = None
                superseded: tuple[AIProposal, ...] = ()
                if command.target is ProposalTerminalDecision.ACCEPTED:
                    version_no = database.scalar(
                        select(func.max(ScriptVersionRow.version_no)).where(
                            ScriptVersionRow.script_id == proposal_row.script_id
                        )
                    )
                    resulting_row = ScriptVersionRow(
                        id=command.new_version_id,
                        script_id=proposal_row.script_id,
                        version_no=(version_no or 0) + 1,
                        base_version_id=command.expected_version_id,
                        origin=ScriptOrigin.AI_ACCEPT.value,
                        content=proposal_row.content,
                        unified_diff=command.unified_diff,
                        content_hash=command.content_hash,
                        created_at=command.decided_at,
                    )
                    database.add(resulting_row)
                    database.flush()
                    document_row.current_version_id = command.new_version_id
                    document_row.last_ai_version_id = command.new_version_id
                    document_row.updated_at = command.decided_at
                    database.flush()
                    superseded = self._supersede_stale(
                        database,
                        proposal_row.script_id,
                        command.new_version_id,
                        command.decided_at,
                    )
                decision_row = ProposalDecisionRow(
                    id=uuid4().hex,
                    proposal_id=command.proposal_id,
                    decision=command.target.value,
                    expected_version_id=command.expected_version_id,
                    resulting_version_id=(
                        command.new_version_id
                        if command.target is ProposalTerminalDecision.ACCEPTED
                        else None
                    ),
                    created_at=command.decided_at,
                )
                database.add(decision_row)
                database.flush()
                database.refresh(proposal_row)
                return ProposalDecisionResult(
                    proposal=_proposal(proposal_row),
                    decision=_decision(decision_row),
                    document=_document(document_row),
                    resulting_version=None if resulting_row is None else _version(resulting_row),
                    superseded_proposals=superseded,
                )
        except IntegrityError as error:
            raise DomainError("invalid_proposal_transition") from error

    def load_coauthor_context(self, query: CoauthorContextQuery) -> CoauthorContext:
        """读取当前剧本、确认方向、同会话评分和最近消息。

        Args:
            query: 已认证主体、脚本、编辑器版本和评分运行。

        Returns:
            交给共创Agent的完整且脱离数据库Session的上下文。

        Raises:
            DomainError: 资源不可见、版本过期、方向未确认或Top-3不完整。
        """
        with session_scope(self._factory) as database:
            document = _owned_document(database, query.script_id, query.owner)
            if document is None or document.session_id != query.session_id:
                raise DomainError("not_found")
            if document.current_version_id != query.editor_version_id:
                raise DomainError("proposal_version_conflict")
            session_row = database.get(ChatSessionRow, query.session_id)
            if (
                session_row is None
                or not session_row.confirmed_direction_json
                or session_row.selected_scoring_run_id != query.scoring_run_id
            ):
                raise DomainError("invalid_analysis_payload")
            current_row = database.get(ScriptVersionRow, query.editor_version_id)
            if current_row is None:
                raise DomainError("not_found")
            last_ai_row = (
                None
                if document.last_ai_version_id is None
                else database.get(ScriptVersionRow, document.last_ai_version_id)
            )
            recent_rows = list(
                reversed(
                    database.scalars(
                        select(ChatMessageRow)
                        .where(ChatMessageRow.session_id == query.session_id)
                        .order_by(
                            ChatMessageRow.sequence_no.desc(),
                            ChatMessageRow.id.desc(),
                        )
                        .limit(20)
                    ).all()
                )
            )
            current = _version(current_row)
            last_ai = None if last_ai_row is None else _version(last_ai_row)
            direction = _confirmed_direction(
                session_row.confirmed_direction_json,
                session_row.selected_scoring_run_id,
            )
            recent_messages = tuple(
                Message(role=MessageRole(row.role), content=row.content) for row in recent_rows
            )
        scoring = ScoringRepository(self._factory).get_scoring_result(query.scoring_run_id)
        if (
            scoring is None
            or scoring.session_id != query.session_id
            or scoring.returned_count != 3
            or len(scoring.top_items) != 3
            or [item.rank for item in scoring.top_items] != [1, 2, 3]
            or len({item.term_id for item in scoring.top_items}) != 3
        ):
            raise DomainError("invalid_analysis_payload")
        return CoauthorContext(
            session_id=query.session_id,
            script_id=query.script_id,
            current_version=current,
            last_ai_version=last_ai,
            detected_user_edits=_empty_diff(
                "" if last_ai is None else last_ai.content,
                current.content,
            ),
            confirmed_direction=direction,
            scoring_result=scoring,
            recent_messages=recent_messages,
        )

    def get_creative_turn_replay(
        self, query: CreativeReplayQuery
    ) -> CreativeTurnResult | None:
        """按派生ID回读同时存在的两条消息与PENDING提案。"""
        with session_scope(self._factory) as database:
            document = _owned_document(database, query.script_id, query.owner)
            if document is None or document.session_id != query.session_id:
                raise DomainError("not_found")
            if document.current_version_id != query.expected_current_version_id:
                raise DomainError("proposal_version_conflict")
            proposal_row = database.get(AIProposalRow, query.proposal_id)
            user_row = database.get(ChatMessageRow, query.user_message_id)
            assistant_row = database.get(ChatMessageRow, query.assistant_message_id)
            if proposal_row is None and user_row is None and assistant_row is None:
                return None
            if (
                proposal_row is None
                or user_row is None
                or assistant_row is None
                or proposal_row.script_id != query.script_id
                or proposal_row.session_id != query.session_id
                or proposal_row.based_on_version_id != query.expected_current_version_id
                or proposal_row.status != ProposalDecision.PENDING.value
                or user_row.proposal_id != proposal_row.id
                or assistant_row.proposal_id != proposal_row.id
                or user_row.role != MessageRole.USER.value
                or assistant_row.role != MessageRole.ASSISTANT.value
            ):
                raise DomainError("analysis_persistence_failed")
            return CreativeTurnResult(
                input_hash=query.input_hash,
                user_message_id=user_row.id,
                assistant_message_id=assistant_row.id,
                assistant_text=assistant_row.content,
                proposal=_proposal(proposal_row),
                detected_user_edits=_empty_diff("", ""),
                selected_psychology=(),
                evidence_case_ids=(),
                replayed=True,
            )

    def append_creative_turn(self, command: AppendCreativeTurnCommand) -> CreativeTurnResult:
        """一次事务写入连续USER/ASSISTANT消息与PENDING完整提案。

        Args:
            command: 已完成模型与证据校验的完整写入材料。

        Returns:
            新写入或唯一冲突后回读的完整轮次。

        Raises:
            DomainError: 资源不可见、current已变化或持久化失败。
        """
        query = CreativeReplayQuery(
            task_type=command.task_type,
            input_hash=command.input_hash,
            session_id=command.session_id,
            script_id=command.script_id,
            owner=command.owner,
            expected_current_version_id=command.expected_current_version_id,
            user_message_id=command.user_message_id,
            assistant_message_id=command.assistant_message_id,
            proposal_id=command.proposal_id,
        )
        replay = self.get_creative_turn_replay(query)
        if replay is not None:
            return replay
        try:
            with session_scope(self._factory) as database:
                document = _owned_document(database, command.script_id, command.owner)
                if document is None or document.session_id != command.session_id:
                    raise DomainError("not_found")
                if document.current_version_id != command.expected_current_version_id:
                    raise DomainError("proposal_version_conflict")
                sequence_no = (
                    database.scalar(
                        select(func.max(ChatMessageRow.sequence_no)).where(
                            ChatMessageRow.session_id == command.session_id
                        )
                    )
                    or 0
                )
                # 为什么：提案先INSERT取得SQLite单写者资格，随后两消息若任一失败，
                # session_scope会把三行一起回滚；禁止显式BEGIN IMMEDIATE。
                proposal_row = AIProposalRow(
                    id=command.proposal_id,
                    script_id=command.script_id,
                    session_id=command.session_id,
                    based_on_version_id=command.expected_current_version_id,
                    content=command.proposal_content,
                    unified_diff=command.unified_diff,
                    status=ProposalDecision.PENDING.value,
                    created_at=command.created_at,
                    decided_at=None,
                )
                database.add(proposal_row)
                database.flush()
                database.add_all(
                    (
                        ChatMessageRow(
                            id=command.user_message_id,
                            session_id=command.session_id,
                            role=MessageRole.USER.value,
                            content=command.user_message,
                            sequence_no=sequence_no + 1,
                            proposal_id=command.proposal_id,
                            model_call_id=None,
                            created_at=command.created_at,
                        ),
                        ChatMessageRow(
                            id=command.assistant_message_id,
                            session_id=command.session_id,
                            role=MessageRole.ASSISTANT.value,
                            content=command.assistant_text,
                            sequence_no=sequence_no + 2,
                            proposal_id=command.proposal_id,
                            model_call_id=command.model_call_id,
                            created_at=command.created_at,
                        ),
                    )
                )
                database.flush()
                return CreativeTurnResult(
                    input_hash=command.input_hash,
                    user_message_id=command.user_message_id,
                    assistant_message_id=command.assistant_message_id,
                    assistant_text=command.assistant_text,
                    proposal=_proposal(proposal_row),
                    detected_user_edits=_empty_diff("", ""),
                    selected_psychology=(),
                    evidence_case_ids=(),
                    replayed=False,
                )
        except DomainError:
            raise
        except IntegrityError as error:
            replay = self.get_creative_turn_replay(query)
            if replay is not None:
                return replay
            raise DomainError("analysis_persistence_failed") from error

    def confirm_direction(self, command: ConfirmDirectionCommand) -> ConfirmedDirectionResult:
        """同事务采纳方向稿、推进current/lastAI并写确认方向JSON。"""
        direction = ConfirmedDirection(
            category_id=command.category_id,
            category_name=command.category_name,
            user_direction=command.user_direction,
            evidence_case_ids=command.evidence_case_ids,
            trend_input_hash=command.trend_input_hash,
            confirmed_at=command.confirmed_at,
        )
        direction_json = json.dumps(
            direction.model_dump(mode="json", exclude={"selected_scoring_run_id"}),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        new_version_id = hashlib.sha256(
            f"confirmed-direction:{command.proposal_id}".encode()
        ).hexdigest()[:32]
        try:
            with session_scope(self._factory) as database:
                owned = (
                    select(AIProposalRow.id)
                    .join(ScriptDocumentRow, AIProposalRow.script_id == ScriptDocumentRow.id)
                    .join(ChatSessionRow, ScriptDocumentRow.session_id == ChatSessionRow.id)
                    .where(
                        AIProposalRow.id == command.proposal_id,
                        AIProposalRow.script_id == command.script_id,
                        AIProposalRow.session_id == command.session_id,
                        _owner_condition(command.owner),
                        ChatSessionRow.deleted_at.is_(None),
                    )
                )
                current_script = select(ScriptDocumentRow.id).where(
                    ScriptDocumentRow.id == command.script_id,
                    ScriptDocumentRow.current_version_id == command.expected_version_id,
                )
                changed = database.execute(
                    update(AIProposalRow)
                    .where(
                        AIProposalRow.id.in_(owned),
                        AIProposalRow.status == ProposalDecision.PENDING.value,
                        AIProposalRow.based_on_version_id == command.expected_version_id,
                        AIProposalRow.script_id.in_(current_script),
                    )
                    .values(
                        status=ProposalDecision.ACCEPTED.value,
                        decided_at=command.confirmed_at,
                    )
                )
                if changed.rowcount != 1:
                    proposal = database.scalar(
                        select(AIProposalRow).where(AIProposalRow.id.in_(owned))
                    )
                    if proposal is None:
                        raise DomainError("not_found")
                    if proposal.status != ProposalDecision.PENDING.value:
                        raise DomainError("invalid_proposal_transition")
                    raise DomainError("proposal_version_conflict")
                proposal_row = database.get(AIProposalRow, command.proposal_id)
                document_row = database.get(ScriptDocumentRow, command.script_id)
                if proposal_row is None or document_row is None:
                    raise DomainError("not_found")
                revision_changed = database.execute(
                    update(ChatSessionRow)
                    .where(
                        ChatSessionRow.id == command.session_id,
                        _owner_condition(command.owner),
                        ChatSessionRow.deleted_at.is_(None),
                        ChatSessionRow.revision == command.expected_revision,
                    )
                    .values(
                        confirmed_direction_json=direction_json,
                        selected_scoring_run_id=None,
                        revision=command.expected_revision + 1,
                        updated_at=command.confirmed_at,
                    )
                )
                if revision_changed.rowcount != 1:
                    raise DomainError("proposal_version_conflict")
                version_no = database.scalar(
                    select(func.max(ScriptVersionRow.version_no)).where(
                        ScriptVersionRow.script_id == command.script_id
                    )
                )
                version_row = ScriptVersionRow(
                    id=new_version_id,
                    script_id=command.script_id,
                    version_no=(version_no or 0) + 1,
                    base_version_id=command.expected_version_id,
                    origin=ScriptOrigin.AI_ACCEPT.value,
                    content=proposal_row.content,
                    unified_diff=proposal_row.unified_diff,
                    content_hash=hashlib.sha256(proposal_row.content.encode()).hexdigest(),
                    created_at=command.confirmed_at,
                )
                database.add(version_row)
                database.flush()
                document_row.current_version_id = new_version_id
                document_row.last_ai_version_id = new_version_id
                document_row.updated_at = command.confirmed_at
                decision_row = ProposalDecisionRow(
                    id=uuid4().hex,
                    proposal_id=command.proposal_id,
                    decision=ProposalDecision.ACCEPTED.value,
                    expected_version_id=command.expected_version_id,
                    resulting_version_id=new_version_id,
                    created_at=command.confirmed_at,
                )
                database.add(decision_row)
                database.flush()
                self._supersede_stale(
                    database,
                    command.script_id,
                    new_version_id,
                    command.confirmed_at,
                )
                database.refresh(proposal_row)
                return ConfirmedDirectionResult(
                    direction=direction,
                    proposal_decision=_decision(decision_row),
                    document=_document(document_row),
                    resulting_version=_version(version_row),
                )
        except DomainError:
            raise
        except IntegrityError as error:
            raise DomainError("invalid_proposal_transition") from error

    def _supersede_stale(
        self,
        database: Session,
        script_id: str,
        new_current_version_id: str,
        decided_at,
    ) -> tuple[AIProposal, ...]:
        """在current推进事务内终决其余基线过期的PENDING提案。"""
        rows = database.scalars(
            select(AIProposalRow)
            .where(
                AIProposalRow.script_id == script_id,
                AIProposalRow.status == ProposalDecision.PENDING.value,
                AIProposalRow.based_on_version_id != new_current_version_id,
            )
            .order_by(AIProposalRow.created_at.asc(), AIProposalRow.id.asc())
        ).all()
        results: list[AIProposal] = []
        for row in rows:
            changed = database.execute(
                update(AIProposalRow)
                .where(
                    AIProposalRow.id == row.id,
                    AIProposalRow.status == ProposalDecision.PENDING.value,
                )
                .values(
                    status=ProposalDecision.SUPERSEDED.value,
                    decided_at=decided_at,
                )
            )
            if changed.rowcount != 1:
                raise DomainError("invalid_proposal_transition")
            audit = ProposalDecisionRow(
                id=uuid4().hex,
                proposal_id=row.id,
                decision=ProposalDecision.SUPERSEDED.value,
                expected_version_id=new_current_version_id,
                resulting_version_id=None,
                created_at=decided_at,
            )
            database.add(audit)
            database.flush()
            database.refresh(row)
            results.append(_proposal(row))
        return tuple(results)


class CreativeSessionRepository(SessionRepository, SessionRepositoryPort):
    """在既有会话仓储上增加卡11评分运行绑定事务。"""

    # 为什么：冻结合同用类自身公开方法核对完整Session端口；显式复用既有实现
    # 既不复制逻辑，也让卡11新增方法仍位于本卡获准修改的仓储文件。
    create = SessionRepository.create
    get_owned = SessionRepository.get_owned
    list_owned = SessionRepository.list_owned
    rename = SessionRepository.rename
    soft_delete = SessionRepository.soft_delete
    save_with_revision = SessionRepository.save_with_revision

    def __init__(self, factory: sessionmaker[Session], clock: ClockPort) -> None:
        """保存会话既有依赖，并保留本卡短事务使用的工厂。"""
        super().__init__(factory, clock)
        self._creative_factory = factory

    def bind_scoring_run(self, command: BindScoringRunCommand) -> ConfirmedDirection:
        """原子绑定同会话评分运行并返回确认方向。

        Args:
            command: 会话所有权、评分运行ID和预期会话修订。

        Returns:
            附带已绑定评分运行ID的确认方向。
        """
        with session_scope(self._creative_factory) as database:
            same_session_run = select(ScoringRunRow.id).where(
                ScoringRunRow.id == command.scoring_run_id,
                ScoringRunRow.session_id == command.session_id,
            )
            changed = database.execute(
                update(ChatSessionRow)
                .where(
                    ChatSessionRow.id == command.session_id,
                    _owner_condition(command.owner),
                    ChatSessionRow.deleted_at.is_(None),
                    ChatSessionRow.revision == command.expected_revision,
                    ChatSessionRow.confirmed_direction_json.is_not(None),
                    same_session_run.exists(),
                )
                .values(
                    selected_scoring_run_id=command.scoring_run_id,
                    revision=command.expected_revision + 1,
                )
            )
            if changed.rowcount != 1:
                owned = database.scalar(
                    select(ChatSessionRow.id).where(
                        ChatSessionRow.id == command.session_id,
                        _owner_condition(command.owner),
                        ChatSessionRow.deleted_at.is_(None),
                    )
                )
                if owned is None:
                    raise DomainError("not_found")
                raise DomainError("invalid_analysis_payload")
            row = database.get(ChatSessionRow, command.session_id)
            if row is None or not row.confirmed_direction_json:
                raise DomainError("invalid_analysis_payload")
            return _confirmed_direction(row.confirmed_direction_json, command.scoring_run_id)
