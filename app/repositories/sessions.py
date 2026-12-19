"""会话仓储：真实主体所有权、软删除与单语句乐观锁。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import ChatSession as ChatSessionRow
from app.db.session import session_scope
from app.domain.entities import ChatSession, DomainError, SessionOwner
from app.domain.ports import ClockPort, SessionRepositoryPort


def _owner_condition(owner: SessionOwner) -> ColumnElement[bool]:
    """按恰一主体构造不会泄露其他所有者的SQL条件。"""
    if owner.user_id is not None:
        return ChatSessionRow.user_id == owner.user_id
    return ChatSessionRow.guest_device_id == owner.guest_device_id


def _session_projection(row: ChatSessionRow) -> ChatSession:
    """把会话ORM行复制为脱离Session的领域投影。"""
    return ChatSession(
        id=row.id,
        owner=SessionOwner(user_id=row.user_id, guest_device_id=row.guest_device_id),
        title=row.title,
        revision=row.revision,
    )


class SessionRepository(SessionRepositoryPort):
    """以所有权条件和revision共同保护会话读写。"""

    def __init__(self, factory: sessionmaker[Session], clock: ClockPort) -> None:
        """保存Session工厂及更新时间、软删时间所用UTC时钟。

        Args:
            factory: 每个公开调用创建独立Session的工厂。
            clock: 返回显式UTC当前时间的时钟端口。
        """
        self._factory = factory
        self._clock = clock

    def create(self, session: ChatSession) -> ChatSession:
        """创建初始revision固定为1且恰一所有者的会话。

        Args:
            session: 会话ID、可信所有者和标题领域对象。

        Returns:
            新会话的领域投影。
        """
        row = ChatSessionRow(
            id=session.id,
            user_id=session.owner.user_id,
            guest_device_id=session.owner.guest_device_id,
            title=session.title,
            revision=1,
        )
        try:
            with session_scope(self._factory) as database:
                database.add(row)
                database.flush()
                result = _session_projection(row)
        except IntegrityError as error:
            raise DomainError("not_found") from error
        return result

    def get_owned(self, session_id: str, owner: SessionOwner) -> ChatSession | None:
        """按所有者读取未删会话，跨主体与不存在统一返回None。

        Args:
            session_id: 待读取会话ID。
            owner: 可信用户或游客所有者。

        Returns:
            匹配的领域投影；不存在、已删或跨主体时为None。
        """
        statement = select(ChatSessionRow).where(
            ChatSessionRow.id == session_id,
            _owner_condition(owner),
            ChatSessionRow.deleted_at.is_(None),
        )
        with session_scope(self._factory) as database:
            row = database.scalar(statement)
            return None if row is None else _session_projection(row)

    def list_owned(self, owner: SessionOwner) -> Sequence[ChatSession]:
        """返回指定所有者全部未删会话的稳定序列。

        Args:
            owner: 可信用户或游客所有者。

        Returns:
            按更新时间倒序、ID升序排列的领域投影。
        """
        statement = (
            select(ChatSessionRow)
            .where(_owner_condition(owner), ChatSessionRow.deleted_at.is_(None))
            .order_by(ChatSessionRow.updated_at.desc(), ChatSessionRow.id.asc())
        )
        with session_scope(self._factory) as database:
            rows = database.scalars(statement).all()
            return [_session_projection(row) for row in rows]

    def rename(
        self,
        session_id: str,
        owner: SessionOwner,
        title: str,
        expected_revision: int,
    ) -> ChatSession:
        """按所有权和预期revision原子重命名会话。

        Args:
            session_id: 要重命名的会话ID。
            owner: 可信用户或游客所有者。
            title: 要保存的新标题。
            expected_revision: 调用方读取时看到的修订号。

        Returns:
            revision增加一的新领域投影。
        """
        return self._compare_and_swap(
            session_id,
            owner,
            expected_revision,
            {"title": title},
        )

    def soft_delete(
        self,
        session_id: str,
        owner: SessionOwner,
        expected_revision: int,
    ) -> ChatSession:
        """按所有权和预期revision原子软删除会话。

        Args:
            session_id: 要软删除的会话ID。
            owner: 可信用户或游客所有者。
            expected_revision: 调用方读取时看到的修订号。

        Returns:
            revision增加一的已删会话领域投影。
        """
        return self._compare_and_swap(
            session_id,
            owner,
            expected_revision,
            {"deleted_at": self._clock.now()},
        )

    def save_with_revision(
        self,
        session: ChatSession,
        expected_revision: int,
    ) -> ChatSession:
        """按领域对象中的所有权保存标题并递增revision。

        Args:
            session: 携带会话ID、所有者和新标题的领域对象。
            expected_revision: 调用方读取时看到的修订号。

        Returns:
            revision增加一的新领域投影。
        """
        return self._compare_and_swap(
            session.id,
            session.owner,
            expected_revision,
            {"title": session.title},
        )

    def _compare_and_swap(
        self,
        session_id: str,
        owner: SessionOwner,
        expected_revision: int,
        changes: dict[str, Any],
    ) -> ChatSession:
        """用单条条件更新保护所有会话写路径。"""
        next_revision = expected_revision + 1
        # 为什么：所有权、未删状态和旧revision都进入同一UPDATE，失败时不暴露是
        # “不存在”“跨主体”还是“版本过期”，同时避免覆盖并发写。
        with session_scope(self._factory) as database:
            result = database.execute(
                update(ChatSessionRow)
                .where(
                    ChatSessionRow.id == session_id,
                    _owner_condition(owner),
                    ChatSessionRow.deleted_at.is_(None),
                    ChatSessionRow.revision == expected_revision,
                )
                .values(
                    **changes,
                    updated_at=self._clock.now(),
                    revision=next_revision,
                )
            )
            if result.rowcount != 1:
                raise DomainError("revision_conflict")
            row = database.get(ChatSessionRow, session_id)
            if row is None:
                raise DomainError("revision_conflict")
            return _session_projection(row)
