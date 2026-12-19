"""GWT-06～08：提案终决、历史只读与并发。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from alembic import command

from app.db.session import create_session_factory
from app.domain.entities import DomainError, ProposalTerminalDecision, SessionOwner
from app.repositories.scripts import ScriptRepository
from app.repositories.sessions import SessionRepository
from app.services.sessions import SessionService
from tests.integration.repositories.conftest import FixedClock, RepositoryRows

NOW = datetime(2026, 9, 17, tzinfo=UTC)


def _setup(tmp_db, migration_config):
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    factory = create_session_factory(tmp_db)
    rows = RepositoryRows(tmp_db)
    rows.user("u1")
    owner = SessionOwner(user_id="u1")
    from app.domain.entities import ChatSession

    SessionRepository(factory, FixedClock()).create(ChatSession(id="s1", owner=owner, title="会话"))
    service = SessionService(SessionRepository(factory, FixedClock()), ScriptRepository(factory))
    service.create_initial_script("script1", "s1", owner, "剧本", "v1", "初稿", NOW)
    return factory, rows, owner, service


def _proposal(rows: RepositoryRows, proposal_id: str, content: str = "提案") -> None:
    rows.insert(
        "ai_proposals",
        id=proposal_id,
        script_id="script1",
        session_id="s1",
        based_on_version_id="v1",
        content=content,
        unified_diff="diff",
        status="PENDING",
        created_at=NOW,
    )


def test_pending_proposals_reach_each_allowed_terminal_state(tmp_db, migration_config) -> None:
    """用户A/R与current推进触发的S必须各有唯一审计。"""
    _, rows, owner, service = _setup(tmp_db, migration_config)
    _proposal(rows, "p-accept", "采纳")
    _proposal(rows, "p-stale", "过期")
    accepted = service.decide_proposal(
        "p-accept", owner, ProposalTerminalDecision.ACCEPTED, "v1", "v2", NOW
    )
    assert accepted.proposal.decision.value == "ACCEPTED"
    assert accepted.resulting_version is not None
    assert accepted.document.current_version_id == accepted.document.last_ai_version_id == "v2"
    assert [item.decision.value for item in accepted.superseded_proposals] == ["SUPERSEDED"]
    assert rows.count("proposal_decisions") == 2
    rows.insert(
        "ai_proposals",
        id="p-reject",
        script_id="script1",
        session_id="s1",
        based_on_version_id="v2",
        content="拒绝",
        unified_diff="diff",
        status="PENDING",
        created_at=NOW,
    )
    rejected = service.decide_proposal(
        "p-reject", owner, ProposalTerminalDecision.REJECTED, "v2", None, NOW
    )
    assert rejected.proposal.decision.value == "REJECTED"
    assert rejected.resulting_version is None


def test_terminal_proposals_and_version_history_are_read_only(tmp_db, migration_config) -> None:
    """终态不能二次决定且端口不提供历史改写方法。"""
    _, rows, owner, service = _setup(tmp_db, migration_config)
    _proposal(rows, "p1")
    service.decide_proposal("p1", owner, ProposalTerminalDecision.REJECTED, "v1", None, NOW)
    before_versions = rows.rows("SELECT * FROM script_versions ORDER BY id")
    before_decisions = rows.rows("SELECT * FROM proposal_decisions ORDER BY id")
    with pytest.raises(DomainError, match="invalid_proposal_transition"):
        service.decide_proposal("p1", owner, ProposalTerminalDecision.ACCEPTED, "v1", "v2", NOW)
    assert rows.rows("SELECT * FROM script_versions ORDER BY id") == before_versions
    assert rows.rows("SELECT * FROM proposal_decisions ORDER BY id") == before_decisions
    assert not (
        {"update_version", "delete_version", "update_decision", "delete_decision"}
        & set(dir(ScriptRepository))
    )


def test_proposal_version_conflicts_and_concurrent_decisions_are_atomic(
    tmp_db, migration_config
) -> None:
    """过期采纳零写；并发A/R必须一胜一非法迁移。"""
    factory, rows, owner, service = _setup(tmp_db, migration_config)
    _proposal(rows, "stale")
    baseline = {
        table: rows.rows(f"SELECT * FROM {table} ORDER BY id")
        for table in (
            "chat_sessions",
            "script_documents",
            "script_versions",
            "ai_proposals",
            "proposal_decisions",
        )
    }
    with pytest.raises(DomainError, match="proposal_version_conflict"):
        service.decide_proposal(
            "stale", owner, ProposalTerminalDecision.ACCEPTED, "wrong", "vx", NOW
        )
    assert {
        table: rows.rows(f"SELECT * FROM {table} ORDER BY id") for table in baseline
    } == baseline

    _proposal(rows, "race")
    barrier = Barrier(2)

    def decide(target: ProposalTerminalDecision) -> str:
        contender = SessionService(
            SessionRepository(factory, FixedClock()), ScriptRepository(factory)
        )
        barrier.wait(timeout=30)
        try:
            contender.decide_proposal(
                "race", owner, target, "v1", "v2-race" if target.value == "ACCEPTED" else None, NOW
            )
            return "success"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(
            executor.map(
                decide,
                (
                    ProposalTerminalDecision.ACCEPTED,
                    ProposalTerminalDecision.REJECTED,
                ),
            )
        )
    assert outcomes.count("success") == 1
    assert outcomes.count("invalid_proposal_transition") == 1
