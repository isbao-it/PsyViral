"""卡05剧本仓储所有权查询与排序分支。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from alembic import command

from app.db.session import create_session_factory
from app.domain.entities import (
    ChatSession,
    ProposalTerminalDecision,
    SessionOwner,
)
from app.repositories.scripts import ScriptRepository
from app.repositories.sessions import SessionRepository
from app.services.sessions import SessionService
from tests.integration.repositories.conftest import FixedClock, RepositoryRows

NOW = datetime(2026, 9, 17, tzinfo=UTC)


def test_proposal_queries_enforce_ownership_sorting_and_optional_decision(
    tmp_db, migration_config
) -> None:
    """跨主体不得看到提案；自有提案和终决审计按稳定契约返回。"""
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    factory = create_session_factory(tmp_db)
    rows = RepositoryRows(tmp_db)
    rows.user("u1")
    rows.user("u2")
    owner = SessionOwner(user_id="u1")
    foreign_owner = SessionOwner(user_id="u2")
    SessionRepository(factory, FixedClock()).create(ChatSession(id="s1", owner=owner, title="会话"))
    repository = ScriptRepository(factory)
    service = SessionService(SessionRepository(factory, FixedClock()), repository)
    service.create_initial_script("script1", "s1", owner, "剧本", "v1", "初稿", NOW)

    for proposal_id, created_at in (
        ("p-late", NOW + timedelta(seconds=1)),
        ("p-b", NOW),
        ("p-a", NOW),
    ):
        rows.insert(
            "ai_proposals",
            id=proposal_id,
            script_id="script1",
            session_id="s1",
            based_on_version_id="v1",
            content=proposal_id,
            unified_diff="diff",
            status="PENDING",
            created_at=created_at,
        )

    assert repository.list_proposals_owned("script1", foreign_owner) == []
    assert [item.id for item in repository.list_proposals_owned("script1", owner)] == [
        "p-a",
        "p-b",
        "p-late",
    ]
    assert repository.get_decision_owned("p-a", owner) is None

    service.decide_proposal("p-a", owner, ProposalTerminalDecision.REJECTED, "v1", None, NOW)
    assert repository.get_decision_owned("p-a", foreign_owner) is None
    decision = repository.get_decision_owned("p-a", owner)
    assert decision is not None
    assert decision.proposal_id == "p-a"
    assert decision.decision.value == "REJECTED"
    assert decision.expected_version_id == "v1"
    assert decision.resulting_version_id is None
