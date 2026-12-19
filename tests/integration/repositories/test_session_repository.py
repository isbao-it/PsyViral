"""M-04会话仓储的所有权、软删和乐观锁测试。"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import ChatSession, DomainError, SessionOwner
from app.repositories import SessionRepository
from tests.integration.repositories.conftest import FixedClock, RepositoryRows


def test_session_create_get_list_hide_foreign_owner_and_deleted(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """跨主体与已删会话必须统一表现为不存在且不泄露所有权。"""
    repository_rows.user("u1")
    repository_rows.user("u2")
    repository_rows.guest("g1")
    repository = SessionRepository(repository_factory, fixed_clock)
    user_one = SessionOwner(user_id="u1")
    user_two = SessionOwner(user_id="u2")
    guest = SessionOwner(guest_device_id="g1")

    s1 = repository.create(ChatSession(id="s1", owner=user_one, title="用户一"))
    repository.create(ChatSession(id="s2", owner=user_two, title="用户二"))
    repository.create(ChatSession(id="s3", owner=guest, title="游客"))
    repository.create(ChatSession(id="s4", owner=user_one, title="待删除"))
    repository.soft_delete("s4", user_one, 1)

    assert isinstance(s1, ChatSession)
    assert repository.get_owned("s1", user_one) == s1
    assert repository.get_owned("s1", user_two) is None
    assert repository.get_owned("s1", guest) is None
    assert repository.get_owned("s4", user_one) is None
    assert {session.id for session in repository.list_owned(user_one)} == {"s1"}
    assert {session.id for session in repository.list_owned(user_two)} == {"s2"}
    assert {session.id for session in repository.list_owned(guest)} == {"s3"}
    assert repository_rows.scalar("SELECT count(*) FROM chat_sessions WHERE id='s4'") == 1


def test_session_compare_and_swap_increments_exactly_once(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """重命名、保存与软删每次只加一版，过期写必须零变化。"""
    repository_rows.user("u1")
    repository = SessionRepository(repository_factory, fixed_clock)
    owner = SessionOwner(user_id="u1")
    repository.create(ChatSession(id="s1", owner=owner, title="初始"))

    renamed = repository.rename("s1", owner, "第二版", 1)
    assert renamed.revision == 2
    assert renamed.title == "第二版"

    before = repository_rows.rows(
        "SELECT title, revision, updated_at, deleted_at FROM chat_sessions WHERE id='s1'"
    )
    with pytest.raises(DomainError) as exc_info:
        repository.rename("s1", owner, "过期覆盖", 1)
    assert exc_info.value.code == "revision_conflict"
    assert (
        repository_rows.rows(
            "SELECT title, revision, updated_at, deleted_at FROM chat_sessions WHERE id='s1'"
        )
        == before
    )

    saved = repository.save_with_revision(
        ChatSession(id="s1", owner=owner, title="第三版", revision=2),
        expected_revision=2,
    )
    assert saved.revision == 3
    assert saved.title == "第三版"

    deleted = repository.soft_delete("s1", owner, 3)
    assert deleted.revision == 4
    assert repository.get_owned("s1", owner) is None
    assert repository.list_owned(owner) == []
