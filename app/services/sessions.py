"""卡05会话编排与纯文本Diff服务。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from difflib import SequenceMatcher, unified_diff
from hashlib import sha256

from app.domain.entities import (
    AIProposal,
    AppendUserEditCommand,
    ChatSession,
    CreateInitialScriptCommand,
    DecideProposalCommand,
    DiffResult,
    DomainError,
    InlineChange,
    LineChange,
    ProposalDecisionResult,
    ProposalTerminalDecision,
    ScriptMutationResult,
    ScriptVersion,
    SessionOwner,
)
from app.domain.ports import ScriptRepositoryPort, SessionRepositoryPort


def _normalize_newlines(text: str) -> str:
    """只把CRLF和单独CR统一为LF，不改变其他字符。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _logical_lines(text: str) -> list[str]:
    """把非空全文拆成保留尾空行的逻辑行序列。"""
    return [] if text == "" else text.split("\n")


class DiffService:
    """按冻结规则生成稳定unified、行级与行内差异。"""

    def compare(self, before: str, after: str) -> DiffResult:
        """比较两份文本并返回0基半开、不可变的结构化差异。

        Args:
            before: 修改前原文，仅换行编码会先规范为LF。
            after: 修改后原文，仅换行编码会先规范为LF。

        Returns:
            逐字段稳定的DiffResult。
        """
        normalized_before = _normalize_newlines(before)
        normalized_after = _normalize_newlines(after)
        old_lines = _logical_lines(normalized_before)
        new_lines = _logical_lines(normalized_after)
        if normalized_before == normalized_after:
            return DiffResult(
                unified_diff="",
                line_changes=(),
                inline_changes=(),
                before_ends_with_newline=normalized_before.endswith("\n"),
                after_ends_with_newline=normalized_after.endswith("\n"),
            )

        unified_items = list(
            unified_diff(
                old_lines,
                new_lines,
                fromfile="before",
                tofile="after",
                n=3,
                lineterm="",
            )
        )
        serialized = "\n".join(unified_items)
        if serialized:
            serialized += "\n"

        line_changes: list[LineChange] = []
        inline_changes: list[InlineChange] = []
        matcher = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag == "equal":
                continue
            line_changes.append(
                LineChange(
                    tag=tag,
                    old_start=old_start,
                    old_end=old_end,
                    new_start=new_start,
                    new_end=new_end,
                    old_lines=tuple(old_lines[old_start:old_end]),
                    new_lines=tuple(new_lines[new_start:new_end]),
                )
            )
            if tag == "replace":
                pair_count = min(old_end - old_start, new_end - new_start)
                for offset in range(pair_count):
                    inline_changes.extend(
                        self._compare_line(
                            old_lines[old_start + offset],
                            new_lines[new_start + offset],
                            old_start + offset,
                            new_start + offset,
                        )
                    )
                for old_line in range(old_start + pair_count, old_end):
                    self._append_deleted_line(inline_changes, old_lines[old_line], old_line)
                for new_line in range(new_start + pair_count, new_end):
                    self._append_inserted_line(inline_changes, new_lines[new_line], new_line)
            elif tag == "delete":
                for old_line in range(old_start, old_end):
                    self._append_deleted_line(inline_changes, old_lines[old_line], old_line)
            else:
                for new_line in range(new_start, new_end):
                    self._append_inserted_line(inline_changes, new_lines[new_line], new_line)

        return DiffResult(
            unified_diff=serialized,
            line_changes=tuple(line_changes),
            inline_changes=tuple(inline_changes),
            before_ends_with_newline=normalized_before.endswith("\n"),
            after_ends_with_newline=normalized_after.endswith("\n"),
        )

    def _compare_line(
        self, old_text: str, new_text: str, old_line: int, new_line: int
    ) -> list[InlineChange]:
        """按Unicode code point比较一对替换行。"""
        changes: list[InlineChange] = []
        matcher = SequenceMatcher(None, old_text, new_text, autojunk=False)
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag == "equal":
                continue
            changes.append(
                InlineChange(
                    tag=tag,
                    old_line=old_line,
                    new_line=new_line,
                    old_start=old_start,
                    old_end=old_end,
                    new_start=new_start,
                    new_end=new_end,
                    old_text=old_text[old_start:old_end],
                    new_text=new_text[new_start:new_end],
                )
            )
        return changes

    @staticmethod
    def _append_deleted_line(changes: list[InlineChange], text: str, line: int) -> None:
        """为非空的未配对旧行追加delete字符片段。"""
        if text:
            changes.append(
                InlineChange(
                    tag="delete",
                    old_line=line,
                    new_line=None,
                    old_start=0,
                    old_end=len(text),
                    new_start=None,
                    new_end=None,
                    old_text=text,
                    new_text="",
                )
            )

    @staticmethod
    def _append_inserted_line(changes: list[InlineChange], text: str, line: int) -> None:
        """为非空的未配对新行追加insert字符片段。"""
        if text:
            changes.append(
                InlineChange(
                    tag="insert",
                    old_line=None,
                    new_line=line,
                    old_start=None,
                    old_end=None,
                    new_start=0,
                    new_end=len(text),
                    old_text="",
                    new_text=text,
                )
            )


class SessionService:
    """编排会话CRUD、用户版本追加与提案终决。"""

    def __init__(
        self,
        session_repository: SessionRepositoryPort,
        script_repository: ScriptRepositoryPort | None = None,
        diff_service: DiffService | None = None,
    ) -> None:
        """保存端口；服务层不持有ORM或数据库会话。"""
        self._sessions = session_repository
        self._scripts = script_repository
        self._diff = diff_service or DiffService()

    def create(self, session_id: str, owner: SessionOwner, title: str) -> ChatSession:
        """规范标题后创建revision=1的单一所有者会话。"""
        normalized = self._valid_title(title)
        return self._sessions.create(ChatSession(id=session_id, owner=owner, title=normalized))

    def get(self, session_id: str, owner: SessionOwner) -> ChatSession:
        """读取自有未删会话，其他情况统一not_found。"""
        result = self._sessions.get_owned(session_id, owner)
        if result is None:
            raise DomainError("not_found")
        return result

    def list(self, owner: SessionOwner) -> Sequence[ChatSession]:
        """列出注册用户的自有未删会话，游客无列表能力。"""
        self._require_registered(owner)
        return self._sessions.list_owned(owner)

    def rename(
        self,
        session_id: str,
        owner: SessionOwner,
        title: str,
        expected_revision: int,
    ) -> ChatSession:
        """规范标题并按expected revision重命名注册用户会话。"""
        self._require_registered(owner)
        self.get(session_id, owner)
        try:
            return self._sessions.rename(
                session_id, owner, self._valid_title(title), expected_revision
            )
        except DomainError as error:
            if error.code == "revision_conflict":
                raise DomainError("session_revision_conflict") from error
            raise

    def soft_delete(
        self, session_id: str, owner: SessionOwner, expected_revision: int
    ) -> ChatSession:
        """按expected revision软删注册用户会话。"""
        self._require_registered(owner)
        self.get(session_id, owner)
        try:
            return self._sessions.soft_delete(session_id, owner, expected_revision)
        except DomainError as error:
            if error.code == "revision_conflict":
                raise DomainError("session_revision_conflict") from error
            raise

    def create_initial_script(
        self,
        script_id: str,
        session_id: str,
        owner: SessionOwner,
        title: str,
        version_id: str,
        content: str,
        created_at: datetime,
    ) -> ScriptMutationResult:
        """构造原文hash并调用聚合端口原子初始化剧本。"""
        return self._script_repository().create_initial(
            CreateInitialScriptCommand(
                script_id=script_id,
                session_id=session_id,
                owner=owner,
                title=title,
                version_id=version_id,
                content=content,
                content_hash=self._content_hash(content),
                created_at=created_at,
            )
        )

    def append_user_edit(
        self,
        script_id: str,
        owner: SessionOwner,
        expected_version_id: str,
        new_version_id: str,
        content: str,
        created_at: datetime,
    ) -> ScriptMutationResult:
        """基于expected正文计算diff和原文hash后追加用户版本。"""
        scripts = self._script_repository()
        current = scripts.get_version_owned(expected_version_id, owner)
        document = scripts.get_document_owned(script_id, owner)
        if current is None or document is None or current.script_id != script_id:
            raise DomainError("not_found")
        difference = self._diff.compare(current.content, content)
        return scripts.append_user_edit(
            AppendUserEditCommand(
                script_id=script_id,
                owner=owner,
                expected_version_id=expected_version_id,
                new_version_id=new_version_id,
                content=content,
                unified_diff=difference.unified_diff,
                content_hash=self._content_hash(content),
                created_at=created_at,
            )
        )

    def list_versions(self, script_id: str, owner: SessionOwner) -> Sequence[ScriptVersion]:
        """返回自有剧本的稳定版本历史，不可见时抛not_found。"""
        scripts = self._script_repository()
        if scripts.get_document_owned(script_id, owner) is None:
            raise DomainError("not_found")
        return scripts.list_versions_owned(script_id, owner)

    def list_proposals(self, script_id: str, owner: SessionOwner) -> Sequence[AIProposal]:
        """返回自有剧本的稳定提案历史，不可见时抛not_found。"""
        scripts = self._script_repository()
        if scripts.get_document_owned(script_id, owner) is None:
            raise DomainError("not_found")
        return scripts.list_proposals_owned(script_id, owner)

    def decide_proposal(
        self,
        proposal_id: str,
        owner: SessionOwner,
        target: ProposalTerminalDecision,
        expected_version_id: str,
        new_version_id: str | None,
        decided_at: datetime,
    ) -> ProposalDecisionResult:
        """提交用户接受或拒绝；SUPERSEDED只允许仓储内部系统触发。"""
        if target is ProposalTerminalDecision.SUPERSEDED:
            raise DomainError("invalid_proposal_transition")
        scripts = self._script_repository()
        proposal = scripts.get_proposal_owned(proposal_id, owner)
        if proposal is None:
            raise DomainError("not_found")
        unified: str | None = None
        content_hash: str | None = None
        if target is ProposalTerminalDecision.ACCEPTED:
            current = scripts.get_version_owned(expected_version_id, owner)
            if current is None or current.script_id != proposal.script_id:
                raise DomainError("proposal_version_conflict")
            unified = self._diff.compare(current.content, proposal.content).unified_diff
            content_hash = self._content_hash(proposal.content)
        return scripts.decide_proposal(
            DecideProposalCommand(
                proposal_id=proposal_id,
                owner=owner,
                target=target,
                expected_version_id=expected_version_id,
                new_version_id=new_version_id,
                unified_diff=unified,
                content_hash=content_hash,
                decided_at=decided_at,
            )
        )

    @staticmethod
    def _valid_title(title: str) -> str:
        """Unicode strip后强制标题为1到100个code point。"""
        normalized = title.strip()
        if not 1 <= len(normalized) <= 100:
            raise DomainError("invalid_session_title")
        return normalized

    @staticmethod
    def _require_registered(owner: SessionOwner) -> None:
        """拒绝游客列表、重命名与软删入口。"""
        if owner.guest_device_id is not None:
            raise DomainError("permission_denied")

    def _script_repository(self) -> ScriptRepositoryPort:
        """返回已配置聚合端口，缺失表示组装错误。"""
        if self._scripts is None:
            raise RuntimeError("script_repository_required")
        return self._scripts

    @staticmethod
    def _content_hash(content: str) -> str:
        """对未经换行归一的UTF-8全文计算SHA-256小写十六进制。"""
        return sha256(content.encode("utf-8")).hexdigest()
