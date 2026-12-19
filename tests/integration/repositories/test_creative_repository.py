"""卡11热点聚合、方向确认和创作轮次的真SQLite集成测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    AppendCreativeTurnCommand,
    BindScoringRunCommand,
    ChatSession,
    ConfirmDirectionCommand,
    CreateInitialScriptCommand,
    CreativeReplayQuery,
    DomainError,
    SessionOwner,
    TrendContextQuery,
)
from app.repositories.cases import CaseRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.repositories.sessions import SessionRepository
from tests.integration.repositories.conftest import FixedClock, RepositoryRows

NOW = datetime(2026, 9, 18, 8, tzinfo=UTC)
OWNER = SessionOwner(user_id="u1")


def _session_and_script(
    factory: sessionmaker[Session], rows: RepositoryRows
) -> ScriptRepository:
    """建立会话与空正文INITIAL v1。"""
    rows.user("u1")
    SessionRepository(factory, FixedClock()).create(
        ChatSession(id="s1", owner=OWNER, title="首轮会话")
    )
    repository = ScriptRepository(factory)
    repository.create_initial(
        CreateInitialScriptCommand(
            script_id="script1",
            session_id="s1",
            owner=OWNER,
            title="首轮会话",
            version_id="v1",
            content="",
            content_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            created_at=NOW,
        )
    )
    return repository


def _model_call(rows: RepositoryRows, call_id: str = "mc1") -> None:
    """建立助手消息可引用的脱敏模型调用。"""
    rows.insert(
        "usage_events",
        id=f"usage-{call_id}",
        principal_type="USER",
        user_id="u1",
        guest_device_id=None,
        session_id="s1",
        request_id=f"request-{call_id}",
        status="SETTLED",
        counted_requests=1,
        reserved_tokens=0,
        input_tokens=10,
        output_tokens=5,
        estimated_cost=0.01,
        policy_version="test-v1",
        created_at=NOW,
    )
    rows.insert(
        "model_calls",
        id=call_id,
        usage_event_id=f"usage-{call_id}",
        attempt_no=1,
        task_type="SCRIPT_COAUTHOR",
        provider="fake",
        model="fake-v1",
        prompt_version="creative-v1",
        input_hash="input-hash",
        input_tokens=10,
        output_tokens=5,
        cost_estimate=0.01,
        latency_ms=1,
        status="SUCCESS",
        created_at=NOW,
    )


def _scoring_run(
    rows: RepositoryRows, *, session_id: str, run_id: str
) -> None:
    """建立评分运行及其最小真实外键依赖。"""
    if not rows.rows("SELECT id FROM content_categories WHERE id='cat-bind'"):
        rows.insert(
            "content_categories",
            id="cat-bind",
            name="绑定分类",
            definition="评分绑定测试",
            active=1,
        )
        rows.insert(
            "weekly_lexicon_runs",
            id="weekly-bind",
            week_start=NOW - timedelta(days=7),
            week_end=NOW,
            pipeline_version="v1",
            status="SUCCESS",
            source_case_count=0,
            input_manifest_hash="weekly-bind-manifest",
            input_locked_at=NOW,
            started_at=NOW,
            finished_at=NOW,
            error=None,
        )
        rows.insert(
            "statistics_sets",
            id="stats-bind",
            run_id="weekly-bind",
            window_start=NOW - timedelta(days=28),
            window_end=NOW,
            stats_revision=1,
            eligibility_revision=1,
            rules_json="{}",
            manifest_hash="stats-bind-manifest",
            status="PUBLISHED",
            created_at=NOW,
        )
    rows.insert(
        "scoring_runs",
        id=run_id,
        session_id=session_id,
        input_hash=f"hash-{run_id}",
        category_id="cat-bind",
        config_version="cfg1",
        statistics_set_id="stats-bind",
        created_at=NOW,
    )


def test_gwt_11_01_trend_window_filters_and_sorts_current_visible_cases(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    repository_db: Engine,
    fixed_clock: FixedClock,
) -> None:
    """仅窗口内可见且current成功分析的active分类进入稳定聚合。"""
    repository_rows.insert(
        "content_categories", id="cat1", name="反转", definition="反转内容", active=1
    )
    repository_rows.insert(
        "content_categories", id="cat2", name="禁用", definition="禁用分类", active=0
    )
    for case_id, collected_at, visible, deleted_at, views, likes in (
        ("good", NOW - timedelta(days=1), 1, None, 100, 20),
        ("left", NOW - timedelta(days=28), 1, None, None, None),
        ("right", NOW, 1, None, 999, 999),
        ("hidden", NOW - timedelta(days=1), 0, None, 999, 999),
        ("deleted", NOW - timedelta(days=1), 0, NOW, 999, 999),
    ):
        repository_rows.insert(
            "video_cases",
            id=case_id,
            platform="bilibili",
            external_id=f"ext-{case_id}",
            canonical_url=f"https://example.invalid/{case_id}",
            title=case_id,
            collected_at=collected_at,
            views=views,
            likes=likes,
            visible=visible,
            deleted_at=deleted_at,
            revision=1,
            analysis_stale=0,
        )
        repository_rows.insert(
            "job_runs",
            id=f"job-{case_id}",
            job_type="CASE_ANALYSIS",
            idempotency_key=f"job-key-{case_id}",
            status="SUCCESS",
            scheduled_for=NOW,
            attempt=1,
            started_at=NOW,
            finished_at=NOW,
        )
        repository_rows.insert(
            "case_analyses",
            id=f"a-{case_id}",
            case_id=case_id,
            summary="摘要",
            psychology_json="{}",
            evidence_json="{}",
            model_provider="fake",
            model_name="fake",
            prompt_version="v1",
            input_hash=f"hash-{case_id}",
            created_at=NOW,
            version_no=1,
            source_case_revision=1,
            status="SUCCESS",
            job_id=f"job-{case_id}",
        )
        repository_rows.insert(
            "case_categories",
            case_id=case_id,
            category_id="cat1",
            confidence=0.9,
            source="LLM",
            analysis_id=f"a-{case_id}",
        )
        with repository_db.begin() as connection:
            connection.execute(
                text("UPDATE video_cases SET current_analysis_id=:analysis WHERE id=:case"),
                {"analysis": f"a-{case_id}", "case": case_id},
            )

    context = CaseRepository(repository_factory, fixed_clock).load_trend_context(
        TrendContextQuery(
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            user_direction="方向",
            editor_version_id="v1",
            category_ids=(),
            window_start=NOW - timedelta(days=28),
            window_end=NOW,
        )
    )
    assert len(context.categories) == 1
    category = context.categories[0]
    assert category.case_count == 2
    assert category.views_sum == 100
    assert category.likes_sum == 20
    assert [item.case_id for item in category.evidence_cases] == ["good", "left"]


def test_gwt_11_03_confirm_direction_atomically_accepts_exact_proposal(
    repository_factory: sessionmaker[Session], repository_rows: RepositoryRows
) -> None:
    """确认方向冲突0写，成功时同事务推进AI_ACCEPT并写规范JSON。"""
    repository = _session_and_script(repository_factory, repository_rows)
    _model_call(repository_rows)
    repository.append_creative_turn(
        AppendCreativeTurnCommand(
            task_type="TREND_ADVISOR",
            input_hash="trend-hash",
            user_message_id="m-user",
            assistant_message_id="m-assistant",
            proposal_id="p1",
            model_call_id="mc1",
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            expected_current_version_id="v1",
            user_message="方向",
            assistant_text="建议",
            proposal_content="完整方向稿",
            unified_diff="diff",
            created_at=NOW,
        )
    )
    confirm = ConfirmDirectionCommand(
        session_id="s1",
        script_id="script1",
        owner=OWNER,
        proposal_id="p1",
        expected_version_id="v1",
        category_id="cat1",
        category_name="反转",
        user_direction="方向",
        evidence_case_ids=("good",),
        trend_input_hash="trend-hash",
        confirmed_at=NOW,
        expected_revision=1,
    )
    with pytest.raises(DomainError, match="not_found"):
        repository.confirm_direction(confirm.model_copy(update={"proposal_id": "missing"}))
    with pytest.raises(DomainError, match="proposal_version_conflict"):
        repository.confirm_direction(
            confirm.model_copy(update={"expected_version_id": "stale"})
        )
    with pytest.raises(DomainError, match="proposal_version_conflict"):
        repository.confirm_direction(confirm.model_copy(update={"expected_revision": 99}))
    assert repository_rows.scalar("SELECT status FROM ai_proposals WHERE id='p1'") == "PENDING"

    result = repository.confirm_direction(confirm)
    assert result.proposal_decision.proposal_id == "p1"
    assert result.resulting_version.content == "完整方向稿"
    assert result.document.current_version_id == result.document.last_ai_version_id
    assert repository_rows.scalar(
        "SELECT json_extract(confirmed_direction_json,'$.schema_version') "
        "FROM chat_sessions WHERE id='s1'"
    ) == "confirmed-direction-v1"
    with pytest.raises(DomainError, match="invalid_proposal_transition"):
        repository.confirm_direction(confirm)


def test_gwt_11_03_bind_scoring_run_accepts_only_confirmed_same_session(
    repository_factory: sessionmaker[Session], repository_rows: RepositoryRows
) -> None:
    """评分绑定只接受已确认方向、同会话运行和当前revision。"""
    repository = _session_and_script(repository_factory, repository_rows)
    _model_call(repository_rows)
    repository.append_creative_turn(
        AppendCreativeTurnCommand(
            task_type="TREND_ADVISOR",
            input_hash="trend-hash",
            user_message_id="m-user",
            assistant_message_id="m-assistant",
            proposal_id="p1",
            model_call_id="mc1",
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            expected_current_version_id="v1",
            user_message="方向",
            assistant_text="建议",
            proposal_content="完整方向稿",
            unified_diff="diff",
            created_at=NOW,
        )
    )
    repository.confirm_direction(
        ConfirmDirectionCommand(
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            proposal_id="p1",
            expected_version_id="v1",
            category_id="cat1",
            category_name="反转",
            user_direction="方向",
            evidence_case_ids=("good",),
            trend_input_hash="trend-hash",
            confirmed_at=NOW,
            expected_revision=1,
        )
    )
    sessions = CreativeSessionRepository(repository_factory, FixedClock())
    SessionRepository(repository_factory, FixedClock()).create(
        ChatSession(id="s2", owner=OWNER, title="未确认会话")
    )
    _scoring_run(repository_rows, session_id="s1", run_id="score1")
    _scoring_run(repository_rows, session_id="s2", run_id="score2")

    bound = sessions.bind_scoring_run(
        BindScoringRunCommand(
            session_id="s1",
            owner=OWNER,
            scoring_run_id="score1",
            expected_revision=2,
        )
    )
    assert bound.selected_scoring_run_id == "score1"
    assert repository_rows.scalar("SELECT revision FROM chat_sessions WHERE id='s1'") == 3

    with pytest.raises(DomainError, match="invalid_analysis_payload"):
        sessions.bind_scoring_run(
            BindScoringRunCommand(
                session_id="s1",
                owner=OWNER,
                scoring_run_id="score2",
                expected_revision=3,
            )
        )
    with pytest.raises(DomainError, match="invalid_analysis_payload"):
        sessions.bind_scoring_run(
            BindScoringRunCommand(
                session_id="s2",
                owner=OWNER,
                scoring_run_id="score2",
                expected_revision=1,
            )
        )
    with pytest.raises(DomainError, match="invalid_analysis_payload"):
        sessions.bind_scoring_run(
            BindScoringRunCommand(
                session_id="s1",
                owner=OWNER,
                scoring_run_id="score1",
                expected_revision=2,
            )
        )
    with pytest.raises(DomainError, match="not_found"):
        sessions.bind_scoring_run(
            BindScoringRunCommand(
                session_id="s1",
                owner=SessionOwner(user_id="u2"),
                scoring_run_id="score1",
                expected_revision=3,
            )
        )


def test_gwt_11_05_creative_turn_writes_two_messages_and_proposal_or_zero(
    repository_factory: sessionmaker[Session], repository_rows: RepositoryRows
) -> None:
    """USER/ASSISTANT与PENDING提案一次提交，旧基线整次零写。"""
    repository = _session_and_script(repository_factory, repository_rows)
    _model_call(repository_rows)
    command = AppendCreativeTurnCommand(
        task_type="SCRIPT_COAUTHOR",
        input_hash="turn-hash",
        user_message_id="mu",
        assistant_message_id="ma",
        proposal_id="p1",
        model_call_id="mc1",
        session_id="s1",
        script_id="script1",
        owner=OWNER,
        expected_current_version_id="v1",
        user_message="请优化",
        assistant_text="已优化",
        proposal_content="完整剧本",
        unified_diff="diff",
        created_at=NOW,
    )
    with pytest.raises(DomainError, match="analysis_persistence_failed"):
        repository.append_creative_turn(
            command.model_copy(
                update={
                    "input_hash": "rollback-hash",
                    "user_message_id": "duplicate-message",
                    "assistant_message_id": "duplicate-message",
                    "proposal_id": "rollback-proposal",
                }
            )
        )
    assert repository_rows.count("chat_messages") == 0
    assert repository_rows.count("ai_proposals") == 0

    result = repository.append_creative_turn(command)
    assert result.proposal.content == "完整剧本"
    assert repository_rows.count("chat_messages") == 2
    assert repository_rows.count("ai_proposals") == 1
    assert repository_rows.rows(
        "SELECT role,sequence_no,proposal_id,model_call_id FROM chat_messages ORDER BY sequence_no"
    ) == [("USER", 1, "p1", None), ("ASSISTANT", 2, "p1", "mc1")]
    replay = repository.append_creative_turn(command)
    assert replay.replayed is True
    with pytest.raises(DomainError, match="analysis_persistence_failed"):
        repository.get_creative_turn_replay(
            CreativeReplayQuery(
                task_type="SCRIPT_COAUTHOR",
                input_hash="turn-hash",
                session_id="s1",
                script_id="script1",
                owner=OWNER,
                expected_current_version_id="v1",
                user_message_id="missing-message",
                assistant_message_id="ma",
                proposal_id="p1",
            )
        )
    with pytest.raises(DomainError, match="not_found"):
        repository.get_creative_turn_replay(
            CreativeReplayQuery(
                task_type="SCRIPT_COAUTHOR",
                input_hash="turn-hash",
                session_id="s1",
                script_id="missing-script",
                owner=OWNER,
                expected_current_version_id="v1",
                user_message_id="mu",
                assistant_message_id="ma",
                proposal_id="p1",
            )
        )
    before = (repository_rows.count("chat_messages"), repository_rows.count("ai_proposals"))
    with pytest.raises(DomainError, match="proposal_version_conflict"):
        repository.append_creative_turn(
            command.model_copy(
                update={
                    "input_hash": "other",
                    "proposal_id": "p2",
                    "expected_current_version_id": "old",
                }
            )
        )
    assert (repository_rows.count("chat_messages"), repository_rows.count("ai_proposals")) == before


def test_gwt_11_07_same_hash_replays_without_writes(
    repository_factory: sessionmaker[Session], repository_rows: RepositoryRows
) -> None:
    """相同hash派生ID回读唯一赢家且不新增消息或提案。"""
    repository = _session_and_script(repository_factory, repository_rows)
    _model_call(repository_rows)
    command = AppendCreativeTurnCommand(
        task_type="SCRIPT_COAUTHOR",
        input_hash="turn-hash",
        user_message_id="mu",
        assistant_message_id="ma",
        proposal_id="p1",
        model_call_id="mc1",
        session_id="s1",
        script_id="script1",
        owner=OWNER,
        expected_current_version_id="v1",
        user_message="请优化",
        assistant_text="已优化",
        proposal_content="完整剧本",
        unified_diff="diff",
        created_at=NOW,
    )
    first = repository.append_creative_turn(command)
    replay = repository.get_creative_turn_replay(
        CreativeReplayQuery(
            task_type="SCRIPT_COAUTHOR",
            input_hash="turn-hash",
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            expected_current_version_id="v1",
            user_message_id="mu",
            assistant_message_id="ma",
            proposal_id="p1",
        )
    )
    assert replay is not None and replay.replayed is True
    assert replay.proposal == first.proposal
    assert repository_rows.count("chat_messages") == 2
    assert repository_rows.count("ai_proposals") == 1
