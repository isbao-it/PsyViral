"""卡06评分仓储：读取冻结统计原料并以单事务保存头和全部明细。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import session_scope
from app.domain.entities import (
    CategoryWeightEvidence,
    DomainError,
    PsychTerm,
    ScoredTerm,
    ScoringContext,
    ScoringEvidence,
    ScoringItemCreate,
    ScoringResult,
    ScoringRunCreate,
    ScoringTermInput,
    StatisticsSet,
    StatisticsSetCaseInput,
    StatisticsSetStatus,
    StatisticsSnapshotInput,
    SupportCaseEvidence,
    SupportCaseInput,
    TermStatus,
)
from app.domain.ports import ScoringRepositoryPort


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        parsed = value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _statistics_set(database: Session, row) -> StatisticsSet:
    cases = database.execute(
        text(
            "SELECT case_id, week_start, contribution_set_id, eligible, exclusion_reason "
            "FROM statistics_set_cases WHERE statistics_set_id=:set_id "
            "ORDER BY case_id, week_start"
        ),
        {"set_id": row["id"]},
    ).mappings()
    snapshots = database.execute(
        text(
            "SELECT f.id, f.cluster_id, f.week_start, f.occurrence_count, "
            "f.document_count, f.representative_name, f.computed_at, "
            "f.stats_revision, f.eligibility_revision "
            "FROM statistics_set_snapshots s JOIN term_frequency_snapshots f "
            "ON f.id=s.snapshot_id WHERE s.statistics_set_id=:set_id "
            "ORDER BY f.cluster_id, f.week_start, f.id"
        ),
        {"set_id": row["id"]},
    ).mappings()
    return StatisticsSet(
        id=row["id"],
        run_id=row["run_id"],
        window_start=_utc(row["window_start"]),
        window_end=_utc(row["window_end"]),
        stats_revision=row["stats_revision"],
        eligibility_revision=row["eligibility_revision"],
        rules_json=row["rules_json"],
        manifest_hash=row["manifest_hash"],
        status=StatisticsSetStatus(row["status"]),
        created_at=_utc(row["created_at"]),
        cases=tuple(
            StatisticsSetCaseInput(
                case_id=item["case_id"],
                week_start=_utc(item["week_start"]),
                contribution_set_id=item["contribution_set_id"],
                eligible=bool(item["eligible"]),
                exclusion_reason=item["exclusion_reason"],
            )
            for item in cases
        ),
        snapshots=tuple(
            StatisticsSnapshotInput(
                id=item["id"],
                cluster_id=item["cluster_id"],
                week_start=_utc(item["week_start"]),
                occurrence_count=item["occurrence_count"],
                document_count=item["document_count"],
                representative_name=item["representative_name"],
                computed_at=_utc(item["computed_at"]),
                stats_revision=item["stats_revision"],
                eligibility_revision=item["eligibility_revision"],
            )
            for item in snapshots
        ),
    )


def _case_text(database: Session, case_id: str) -> str:
    case = (
        database.execute(
            text("SELECT title, description FROM video_cases WHERE id=:case_id"),
            {"case_id": case_id},
        )
        .mappings()
        .first()
    )
    if case is None:
        return "\n\n\n"
    transcript = "".join(
        database.scalars(
            text("SELECT text FROM transcript_segments WHERE case_id=:case_id ORDER BY seq, id"),
            {"case_id": case_id},
        ).all()
    )
    tags = database.scalars(
        text(
            "SELECT normalized_tag FROM video_tags WHERE case_id=:case_id "
            "ORDER BY CAST(normalized_tag AS BLOB)"
        ),
        {"case_id": case_id},
    ).all()
    return "\n".join((case["title"] or "", case["description"] or "", transcript, " ".join(tags)))


def _scoring_evidence(payload: dict) -> ScoringEvidence:
    relevance = payload["relevance"]
    category = payload["category"]
    heat = payload["heat"]
    scores = payload["scores"]
    return ScoringEvidence(
        schema_version=payload["schema_version"],
        config_version=payload["config_version"],
        statistics_set_id=payload["statistics_set_id"],
        statistics_manifest_hash=payload["statistics_manifest_hash"],
        category_numerator=category["numerator"],
        category_denominator=category["denominator"],
        term_four_week_documents=heat["term_four_week_documents"],
        category_max_four_week_documents=heat["category_max_four_week_documents"],
        keyword_count=relevance["keyword_count"],
        matched_keywords=tuple(relevance["matched_keywords"]),
        keyword_hit_rate=relevance["keyword_hit_rate"],
        character_ngram_n=relevance["character_ngram_n"],
        character_ngram_similarity=relevance["character_ngram_similarity"],
        support_cases=tuple(SupportCaseEvidence(**item) for item in relevance["support_cases"]),
        rounding_decimal_places=scores["rounding_decimal_places"],
    )


class ScoringRepository(ScoringRepositoryPort):
    """使用独立 SQLAlchemy Session 读取与原子保存卡06评分。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次公开调用创建独立 Session 的工厂。"""
        self._factory = factory

    def session_is_usable(self, session_id: str) -> bool:
        """判断会话存在且未软删除。"""
        with session_scope(self._factory) as database:
            return (
                database.scalar(
                    text("SELECT 1 FROM chat_sessions WHERE id=:session_id AND deleted_at IS NULL"),
                    {"session_id": session_id},
                )
                is not None
            )

    def category_is_active(self, category_id: str) -> bool:
        """判断内容分类存在且启用。"""
        with session_scope(self._factory) as database:
            return (
                database.scalar(
                    text("SELECT 1 FROM content_categories WHERE id=:category_id AND active=1"),
                    {"category_id": category_id},
                )
                is not None
            )

    def get_published_statistics_set(
        self, window_start: datetime, window_end: datetime
    ) -> StatisticsSet | None:
        """按精确半开窗口返回最大修订且 manifest 非空的已发布统计集。"""
        # SQLite 按文本比较时间。ORM 用 T 分隔，开发桩旧数据用空格分隔；
        # 两种写法都按完整 UTC 窗口匹配，避免转换列时丢失微秒精度。
        start, end = _utc(window_start), _utc(window_end)
        with session_scope(self._factory) as database:
            row = (
                database.execute(
                    text(
                        "SELECT * FROM statistics_sets "
                        "WHERE ((window_start=:window_start AND window_end=:window_end) "
                        "OR (window_start=:stub_start AND window_end=:stub_end)) "
                        "AND status='PUBLISHED' "
                        "AND manifest_hash IS NOT NULL AND manifest_hash<>'' "
                        "ORDER BY stats_revision DESC, id ASC LIMIT 1"
                    ),
                    {
                        "window_start": start.isoformat(),
                        "window_end": end.isoformat(),
                        "stub_start": start.isoformat(sep=" "),
                        "stub_end": end.isoformat(sep=" "),
                    },
                )
                .mappings()
                .first()
            )
            return None if row is None else _statistics_set(database, row)

    def load_scoring_context(self, statistics_set_id: str, category_id: str) -> ScoringContext:
        """读取所选统计集内正式词、快照、置信度、同义词和支持案例。"""
        with session_scope(self._factory) as database:
            set_row = (
                database.execute(
                    text("SELECT * FROM statistics_sets WHERE id=:set_id"),
                    {"set_id": statistics_set_id},
                )
                .mappings()
                .one()
            )
            statistics_set = _statistics_set(database, set_row)
            term_rows = (
                database.execute(
                    text(
                        "SELECT * FROM psych_terms WHERE status='ACTIVE' "
                        "AND approved_at IS NOT NULL AND approved_by IS NOT NULL "
                        "ORDER BY CAST(id AS BLOB)"
                    )
                )
                .mappings()
                .all()
            )
            aliases_by_term: dict[str, list[str]] = {}
            for row in database.execute(
                text(
                    "SELECT term_id, alias, normalized_alias FROM psych_synonyms "
                    "ORDER BY CAST(normalized_alias AS BLOB), CAST(alias AS BLOB)"
                )
            ).mappings():
                aliases_by_term.setdefault(row["term_id"], []).append(row["alias"])
            evidence_rows = (
                database.execute(
                    text(
                        "SELECT l.term_id, l.case_id, l.analysis_id, c.category_id, "
                        "c.confidence AS category_confidence, l.confidence AS term_confidence "
                        "FROM statistics_set_cases s "
                        "JOIN contribution_sets x ON x.id=s.contribution_set_id "
                        "JOIN case_term_labels l ON l.case_id=s.case_id "
                        "AND l.analysis_id=x.source_analysis_id "
                        "JOIN case_categories c ON c.case_id=s.case_id "
                        "AND c.analysis_id=x.source_analysis_id "
                        "WHERE s.statistics_set_id=:set_id AND s.eligible=1 "
                        "ORDER BY CAST(l.term_id AS BLOB), CAST(l.case_id AS BLOB), "
                        "CAST(l.analysis_id AS BLOB), CAST(c.category_id AS BLOB)"
                    ),
                    {"set_id": statistics_set_id},
                )
                .mappings()
                .all()
            )
            evidence_by_term: dict[str, list[CategoryWeightEvidence]] = {}
            support_case_ids: dict[str, set[str]] = {}
            for row in evidence_rows:
                evidence_by_term.setdefault(row["term_id"], []).append(
                    CategoryWeightEvidence(
                        case_id=row["case_id"],
                        analysis_id=row["analysis_id"],
                        category_id=row["category_id"],
                        category_confidence=row["category_confidence"],
                        term_confidence=row["term_confidence"],
                    )
                )
                if (
                    row["category_id"] == category_id
                    and row["category_confidence"] > 0
                    and row["term_confidence"] > 0
                ):
                    support_case_ids.setdefault(row["term_id"], set()).add(row["case_id"])
            document_rows = database.execute(
                text(
                    "SELECT s.cluster_id, SUM(f.document_count) AS documents "
                    "FROM statistics_set_snapshots s JOIN term_frequency_snapshots f "
                    "ON f.id=s.snapshot_id WHERE s.statistics_set_id=:set_id "
                    "GROUP BY s.cluster_id"
                ),
                {"set_id": statistics_set_id},
            ).mappings()
            documents = {row["cluster_id"]: int(row["documents"] or 0) for row in document_rows}
            terms: list[ScoringTermInput] = []
            for row in term_rows:
                term_id = row["id"]
                cases = tuple(
                    SupportCaseInput(case_id=case_id, text=_case_text(database, case_id))
                    for case_id in sorted(
                        support_case_ids.get(term_id, ()), key=lambda value: value.encode("utf-8")
                    )
                )
                terms.append(
                    ScoringTermInput(
                        term=PsychTerm(
                            id=term_id,
                            canonical_name=row["canonical_name"],
                            normalized_name=row["normalized_name"],
                            definition=row["definition"],
                            status=TermStatus(row["status"]),
                            source=row["source"],
                            cluster_id=row["cluster_id"],
                            approved_at=_utc(row["approved_at"]),
                            approved_by=row["approved_by"],
                            created_at=_utc(row["created_at"]),
                        ),
                        aliases=tuple(aliases_by_term.get(term_id, ())),
                        four_week_documents=documents.get(row["cluster_id"], 0),
                        category_evidence=tuple(evidence_by_term.get(term_id, ())),
                        support_cases=cases,
                    )
                )
            return ScoringContext(statistics_set=statistics_set, terms=tuple(terms))

    def get_scoring_result(self, run_id: str) -> ScoringResult | None:
        """按运行 ID 回读头、排名明细和规范解释证据。"""
        with session_scope(self._factory) as database:
            run = (
                database.execute(
                    text("SELECT * FROM scoring_runs WHERE id=:run_id"), {"run_id": run_id}
                )
                .mappings()
                .first()
            )
            if run is None:
                return None
            rows = (
                database.execute(
                    text(
                        "SELECT i.*, t.canonical_name FROM scoring_items i "
                        "JOIN psych_terms t ON t.id=i.term_id WHERE i.run_id=:run_id "
                        "ORDER BY i.rank, CAST(i.term_id AS BLOB)"
                    ),
                    {"run_id": run_id},
                )
                .mappings()
                .all()
            )
            items = tuple(
                ScoredTerm(
                    term_id=row["term_id"],
                    canonical_name=row["canonical_name"],
                    category_score=row["category_score"],
                    heat_score=row["heat_score"],
                    relevance_score=row["relevance_score"],
                    total_score=row["total_score"],
                    rank=row["rank"],
                    evidence=_scoring_evidence(json.loads(row["explanation_json"])),
                )
                for row in rows
            )
            top_items = items[:3]
            return ScoringResult(
                run_id=run["id"],
                session_id=run["session_id"],
                input_hash=run["input_hash"],
                category_id=run["category_id"],
                config_version=run["config_version"],
                statistics_set_id=run["statistics_set_id"],
                requested_count=3,
                returned_count=len(top_items),
                is_shortage=len(top_items) < 3,
                all_items=items,
                top_items=top_items,
                created_at=_utc(run["created_at"]),
            )

    def save_scoring_run(self, run: ScoringRunCreate, items: tuple[ScoringItemCreate, ...]) -> None:
        """单事务写头和全部明细；主键竞争按 input_hash 裁决。"""
        try:
            with session_scope(self._factory) as database:
                database.execute(
                    text(
                        "INSERT INTO scoring_runs "
                        "(id,session_id,input_hash,category_id,config_version,"
                        "statistics_set_id,created_at) "
                        "VALUES (:id,:session_id,:input_hash,:category_id,"
                        ":config_version,:statistics_set_id,:created_at)"
                    ),
                    run.model_dump(),
                )
                if items:
                    database.execute(
                        text(
                            "INSERT INTO scoring_items "
                            "(run_id,term_id,category_score,heat_score,relevance_score,"
                            "total_score,rank,explanation_json) "
                            "VALUES (:run_id,:term_id,:category_score,:heat_score,"
                            ":relevance_score,:total_score,:rank,:explanation_json)"
                        ),
                        [item.model_dump() for item in items],
                    )
        except IntegrityError as error:
            existing = self.get_scoring_result(run.id)
            if existing is not None and existing.input_hash == run.input_hash:
                return
            raise DomainError("scoring_run_conflict") from error
        except SQLAlchemyError as error:
            raise DomainError("scoring_persistence_failed") from error
