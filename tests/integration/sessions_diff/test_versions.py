"""GWT-05：初始剧本与用户手改只追加事务。"""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from alembic import command

from app.db.session import create_session_factory
from app.domain.entities import DomainError, SessionOwner
from app.repositories.scripts import ScriptRepository
from app.repositories.sessions import SessionRepository
from app.services.sessions import SessionService
from tests.integration.repositories.conftest import FixedClock, RepositoryRows

NOW = datetime(2026, 9, 17, tzinfo=UTC)


def test_user_edit_appends_one_version_or_writes_nothing_on_conflict(
    tmp_db, migration_config
) -> None:
    """初始化、同文重放、显式回退与过期写必须按事务契约执行。"""
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    factory = create_session_factory(tmp_db)
    rows = RepositoryRows(tmp_db)
    rows.user("u1")
    owner = SessionOwner(user_id="u1")
    SessionRepository(factory, FixedClock()).create(
        __import__("app.domain.entities", fromlist=["ChatSession"]).ChatSession(
            id="s1", owner=owner, title="会话"
        )
    )
    service = SessionService(SessionRepository(factory, FixedClock()), ScriptRepository(factory))
    initial = service.create_initial_script("script1", "s1", owner, "剧本", "v1", "A\r\n", NOW)
    assert initial.version.content_hash == sha256(b"A\r\n").hexdigest()
    assert initial.document.current_version_id == "v1"
    assert initial.document.last_ai_version_id is None
    with pytest.raises(DomainError, match="script_already_exists"):
        service.create_initial_script("script2", "s1", owner, "重复", "vx", "X", NOW)
    replay = service.append_user_edit("script1", owner, "v1", "v2", "A\r\n", NOW)
    assert replay.appended is False
    assert len(service.list_versions("script1", owner)) == 1
    edited = service.append_user_edit("script1", owner, "v1", "v2", "B", NOW)
    assert edited.appended is True
    assert (edited.version.origin.value, edited.version.base_version_id) == ("USER_EDIT", "v1")
    assert edited.document.current_version_id == "v2"
    with pytest.raises(DomainError, match="script_version_conflict"):
        service.append_user_edit("script1", owner, "v1", "v3", "C", NOW)
    reverted = service.append_user_edit("script1", owner, "v2", "v3", "A\r\n", NOW)
    assert reverted.appended is True
    assert [version.version_no for version in service.list_versions("script1", owner)] == [1, 2, 3]
