"""卡05定向性能基线。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from alembic import command

from app.db.session import create_session_factory
from app.domain.entities import ProposalTerminalDecision, SessionOwner
from app.repositories.scripts import ScriptRepository
from app.repositories.sessions import SessionRepository
from app.services.sessions import DiffService, SessionService
from tests.integration.repositories.conftest import FixedClock, RepositoryRows

NOW = datetime(2026, 9, 17, tzinfo=UTC)


def _summary(name: str, samples: list[float]) -> str:
    """把30个毫秒样本及nearest-rank p95格式化为原始证据。"""
    ordered = sorted(samples)
    return f"{name}_ms={samples}; median={median(samples):.3f}; p95={ordered[28]:.3f}"


def test_sessions_diff_directed_performance(tmp_db, migration_config) -> None:
    """记录Diff、会话CAS与提案采纳各30次真实耗时，不设置SLA。"""
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    factory = create_session_factory(tmp_db)
    rows = RepositoryRows(tmp_db)
    rows.user("perf-user")
    owner = SessionOwner(user_id="perf-user")
    service = DiffService()
    before = "\n".join(f"第{index}行" for index in range(2000))
    after_lines = before.split("\n")
    after_lines[995:1005] = [f"修改{index}" for index in range(10)]
    after = "\n".join(after_lines)
    for _ in range(3):
        service.compare(before, after)
    diff_samples = []
    for _ in range(30):
        started = perf_counter_ns()
        result = service.compare(before, after)
        diff_samples.append((perf_counter_ns() - started) / 1_000_000)
        assert result.line_changes

    session_service = SessionService(SessionRepository(factory, FixedClock()))
    rename_samples = []
    for index in range(33):
        session_id = f"rename-{index}"
        session_service.create(session_id, owner, "初始")
        started = perf_counter_ns()
        renamed = session_service.rename(session_id, owner, "改名", 1)
        elapsed = (perf_counter_ns() - started) / 1_000_000
        assert renamed.revision == 2
        if index >= 3:
            rename_samples.append(elapsed)

    script_service = SessionService(
        SessionRepository(factory, FixedClock()), ScriptRepository(factory)
    )
    proposal_samples = []
    for index in range(33):
        session_id, script_id = f"proposal-session-{index}", f"script-{index}"
        version_id, proposal_id = f"initial-{index}", f"proposal-{index}"
        session_service.create(session_id, owner, "提案")
        script_service.create_initial_script(
            script_id, session_id, owner, "剧本", version_id, "初稿", NOW
        )
        rows.insert(
            "ai_proposals",
            id=proposal_id,
            script_id=script_id,
            session_id=session_id,
            based_on_version_id=version_id,
            content="采纳稿",
            unified_diff="diff",
            status="PENDING",
            created_at=NOW,
        )
        started = perf_counter_ns()
        decided = script_service.decide_proposal(
            proposal_id,
            owner,
            ProposalTerminalDecision.ACCEPTED,
            version_id,
            f"accepted-{index}",
            NOW,
        )
        elapsed = (perf_counter_ns() - started) / 1_000_000
        assert decided.resulting_version is not None
        if index >= 3:
            proposal_samples.append(elapsed)

    database_path = Path(str(tmp_db.url.database))
    print(_summary("diff", diff_samples))
    print(_summary("rename", rename_samples))
    print(_summary("proposal_accept", proposal_samples))
    print(
        f"python=3.11; db_bytes={database_path.stat().st_size}; "
        f"wal={rows.scalar('PRAGMA journal_mode')}; "
        f"busy_timeout={rows.scalar('PRAGMA busy_timeout')}"
    )
