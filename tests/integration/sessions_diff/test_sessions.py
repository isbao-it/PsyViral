"""GWT-02/03：会话服务归属、标题与并发乐观锁。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import create_session_factory
from app.domain.entities import DomainError, SessionOwner
from app.repositories.sessions import SessionRepository
from app.services.sessions import SessionService
from tests.integration.repositories.conftest import FixedClock, RepositoryRows


def _setup(tmp_db, migration_config) -> tuple[sessionmaker[Session], RepositoryRows]:
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    return create_session_factory(tmp_db), RepositoryRows(tmp_db)


def test_session_crud_hides_cross_owner_and_soft_deleted_resources(
    tmp_db, migration_config
) -> None:
    """标题边界、游客权限与不存在语义必须在服务边界稳定。"""
    factory, rows = _setup(tmp_db, migration_config)
    rows.user("u1")
    rows.user("u2")
    rows.guest("g1")
    service = SessionService(SessionRepository(factory, FixedClock()))
    u1, u2, guest = (
        SessionOwner(user_id="u1"),
        SessionOwner(user_id="u2"),
        SessionOwner(guest_device_id="g1"),
    )

    assert service.create("s1", u1, "  一  ").title == "一"
    assert service.create("s100", u1, "界" * 100).revision == 1
    assert service.create("sg", guest, "游客").owner == guest
    assert service.get("sg", guest).id == "sg"
    for bad in (" \t\n", "界" * 101):
        with pytest.raises(DomainError, match="invalid_session_title"):
            service.create(f"bad-{len(bad)}", u1, bad)
    for action in (
        lambda: service.list(guest),
        lambda: service.rename("sg", guest, "改名", 1),
        lambda: service.soft_delete("sg", guest, 1),
    ):
        with pytest.raises(DomainError, match="permission_denied"):
            action()
    for owner in (u2,):
        with pytest.raises(DomainError, match="not_found"):
            service.get("s1", owner)
    renamed = service.rename("s1", u1, "  内  部  ", 1)
    assert (renamed.title, renamed.revision) == ("内  部", 2)
    deleted = service.soft_delete("s1", u1, 2)
    assert deleted.revision == 3
    with pytest.raises(DomainError, match="not_found"):
        service.get("s1", u1)
    assert {item.id for item in service.list(u1)} == {"s100"}


def test_session_revision_conflict_and_concurrent_writes_are_atomic(
    tmp_db, migration_config
) -> None:
    """同一revision的两个独立连接只能有一个写入胜者。"""
    factory, rows = _setup(tmp_db, migration_config)
    rows.user("u1")
    owner = SessionOwner(user_id="u1")
    SessionService(SessionRepository(factory, FixedClock())).create("s1", owner, "初始")
    barrier = Barrier(2)

    def rename(title: str) -> str:
        service = SessionService(SessionRepository(factory, FixedClock()))
        barrier.wait(timeout=30)
        try:
            service.rename("s1", owner, title, 1)
            return "success"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(rename, ("甲", "乙")))
    assert outcomes.count("success") == 1
    assert outcomes.count("session_revision_conflict") == 1
    assert len(outcomes) == 2
    stored = SessionService(SessionRepository(factory, FixedClock())).get("s1", owner)
    assert stored.revision == 2
    assert stored.title in {"甲", "乙"}
