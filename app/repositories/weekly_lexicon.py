"""周词库仓储：完整贡献追加、统计原子发布与候选批次写入。"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import MetaData, Table, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import ContributionSet as ContributionSetRow
from app.db.models import FrequencyContribution as FrequencyContributionRow
from app.db.models import LexiconCandidate as LexiconCandidateRow
from app.db.models import StatisticsSet as StatisticsSetRow
from app.db.models import StatisticsSetCase as StatisticsSetCaseRow
from app.db.models import StatisticsSetSnapshot as StatisticsSetSnapshotRow
from app.db.models import TermFrequencySnapshot as TermFrequencySnapshotRow
from app.db.session import session_scope
from app.domain.entities import (
    AppendContributionSetCommand,
    ContributionItem,
    ContributionSet,
    ContributionSetStatus,
    DomainError,
    JobState,
    JobStepResult,
    LexiconCandidate,
    LexiconCandidateCreate,
    LexiconCandidateStatus,
    PublishStatisticsSetCommand,
    StatisticsSet,
    StatisticsSetCaseInput,
    StatisticsSetStatus,
    StatisticsSnapshotInput,
    WeeklyExtractionBatch,
    WeeklyInputItem,
    WeeklyInputManifest,
    WeeklyLexiconCommand,
    WeeklyLexiconRunRecord,
    WeeklyNormalizationBatch,
)
from app.domain.ports import WeeklyLexiconRepositoryPort


def _reflected_table(database: Session, name: str) -> Table:
    """按物理名反射既有表，卡09不创建或修改任何DDL。"""
    # 为什么：内存SQLite可能让Engine级反射复用当前DBAPI连接并在反射结束时
    # 回滚尚未提交的短事务；绑定Session连接才能保持本次原子写入可见。
    bind = database.connection()
    return Table(name, MetaData(), autoload_with=bind)


def _known_values(table: Table, values: dict[str, object]) -> dict[str, object]:
    """只保留既有列；调用方必须显式提供插入所需的完整字段。"""
    return {name: value for name, value in values.items() if name in table.c}


def _stable_row_id(prefix: str, *parts: object) -> str:
    """为幂等行生成不依赖进程随机状态的ID。"""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return f"{prefix}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def _week_key(value: object) -> str:
    """把反射得到的datetime或SQLite ISO文本统一成幂等键日期。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    return str(value)[:10]


def _normalize_surface_form(value: str) -> str:
    """按卡09冻结规则生成原始提取行的规范词。"""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        character
        for character in normalized
        if unicodedata.category(character)[0] not in {"P", "Z"}
    ).strip()


def _run_projection(database: Session, run_id: str) -> WeeklyLexiconRunRecord:
    """从周运行头与任务头投影冻结端口记录。"""
    weekly = _reflected_table(database, "weekly_lexicon_runs")
    row = database.execute(select(weekly).where(weekly.c.id == run_id)).mappings().one_or_none()
    if row is None:
        raise DomainError("not_found")
    idempotency_key = f"weekly-lexicon:{_week_key(row['week_start'])}:{row['pipeline_version']}"
    job_id = _stable_row_id("job", idempotency_key)
    jobs = _reflected_table(database, "job_runs")
    job = database.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one_or_none()
    state_value = (job or row).get("status", JobState.RUNNING.value)
    inputs = _reflected_table(database, "weekly_run_inputs")
    input_rows = database.execute(select(inputs).where(inputs.c.run_id == run_id)).mappings().all()
    statistics = _reflected_table(database, "statistics_sets")
    statistics_set_id = database.scalar(
        select(statistics.c.id)
        .where(statistics.c.run_id == run_id, statistics.c.status == "PUBLISHED")
        .order_by(statistics.c.stats_revision.desc())
        .limit(1)
    )
    return WeeklyLexiconRunRecord(
        job_id=job_id,
        run_id=str(row["id"]),
        state=JobState(str(state_value)),
        input_manifest_hash=row.get("input_manifest_hash"),
        input_count=row.get("source_case_count"),
        input_failed_count=sum(item["status"] == "FAILED" for item in input_rows),
        statistics_set_id=str(statistics_set_id) if statistics_set_id is not None else None,
    )


def _iso_z(value: datetime) -> str:
    """把已校验UTC时间写成manifest唯一允许的Z结尾形式。"""
    return value.isoformat().replace("+00:00", "Z")


def _manifest(command: PublishStatisticsSetCommand) -> str:
    """按批准字段白名单和排序计算发布manifest。"""
    payload = {
        "cases": [
            {
                "case_id": item.case_id,
                "week_start": _iso_z(item.week_start),
                "contribution_set_id": item.contribution_set_id,
                "eligible": item.eligible,
                "exclusion_reason": item.exclusion_reason,
            }
            for item in sorted(command.cases, key=lambda item: (item.case_id, item.week_start))
        ],
        "snapshots": [
            {
                "cluster_id": item.cluster_id,
                "week_start": _iso_z(item.week_start),
                "snapshot_id": item.id,
            }
            for item in sorted(
                command.snapshots,
                key=lambda item: (item.cluster_id, item.week_start, item.id),
            )
        ],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_week_anchor(value: datetime) -> bool:
    """判断时间是否为UTC周一00:00整点。"""
    return (
        value.utcoffset() == timedelta(0)
        and value.weekday() == 0
        and value.hour == value.minute == value.second == value.microsecond == 0
    )


def _contribution_projection(
    row: ContributionSetRow,
    members: Sequence[FrequencyContributionRow],
) -> ContributionSet:
    """把贡献头和有序成员复制为脱离Session的领域对象。"""
    return ContributionSet(
        id=row.id,
        case_id=row.case_id,
        week_start=row.week_start,
        revision_no=row.revision_no,
        input_item_id=row.input_item_id,
        source_analysis_id=row.source_analysis_id,
        normalization_json=row.normalization_json,
        supersedes_set_id=row.supersedes_set_id,
        status=ContributionSetStatus(row.status),
        created_at=row.created_at,
        contributions=tuple(
            ContributionItem(
                id=member.id,
                cluster_id=member.cluster_id,
                occurrence_count=member.occurrence_count,
                document_present=member.document_present,
            )
            for member in sorted(members, key=lambda item: item.cluster_id)
        ),
    )


def _candidate_projection(row: LexiconCandidateRow) -> LexiconCandidate:
    """把候选ORM行复制为完整领域投影。"""
    return LexiconCandidate(
        id=row.id,
        run_id=row.run_id,
        cluster_id=row.cluster_id,
        proposed_name=row.proposed_name,
        four_week_occurrences=row.four_week_occurrences,
        four_week_documents=row.four_week_documents,
        active_weeks=row.active_weeks,
        stability_score=row.stability_score,
        statistics_set_id=row.statistics_set_id,
        supersedes_candidate_id=row.supersedes_candidate_id,
        status=LexiconCandidateStatus(row.status),
        created_at=row.created_at,
    )


def _statistics_projection(database: Session, row: StatisticsSetRow) -> StatisticsSet:
    """读取一个统计头的全部案例和快照成员并返回稳定顺序。"""
    case_rows = database.scalars(
        select(StatisticsSetCaseRow)
        .where(StatisticsSetCaseRow.statistics_set_id == row.id)
        .order_by(StatisticsSetCaseRow.case_id, StatisticsSetCaseRow.week_start)
    ).all()
    snapshot_rows = database.execute(
        select(StatisticsSetSnapshotRow, TermFrequencySnapshotRow)
        .join(
            TermFrequencySnapshotRow,
            TermFrequencySnapshotRow.id == StatisticsSetSnapshotRow.snapshot_id,
        )
        .where(StatisticsSetSnapshotRow.statistics_set_id == row.id)
        .order_by(
            StatisticsSetSnapshotRow.cluster_id,
            StatisticsSetSnapshotRow.week_start,
            StatisticsSetSnapshotRow.snapshot_id,
        )
    ).all()
    return StatisticsSet(
        id=row.id,
        run_id=row.run_id,
        window_start=row.window_start,
        window_end=row.window_end,
        stats_revision=row.stats_revision,
        eligibility_revision=row.eligibility_revision,
        rules_json=row.rules_json,
        manifest_hash=row.manifest_hash,
        status=StatisticsSetStatus(row.status),
        created_at=row.created_at,
        cases=tuple(
            StatisticsSetCaseInput(
                case_id=item.case_id,
                week_start=item.week_start,
                contribution_set_id=item.contribution_set_id,
                eligible=bool(item.eligible),
                exclusion_reason=item.exclusion_reason,
            )
            for item in case_rows
        ),
        snapshots=tuple(
            StatisticsSnapshotInput(
                id=snapshot.id,
                cluster_id=link.cluster_id,
                week_start=link.week_start,
                occurrence_count=snapshot.occurrence_count,
                document_count=snapshot.document_count,
                representative_name=snapshot.representative_name,
                computed_at=snapshot.computed_at,
                stats_revision=snapshot.stats_revision,
                eligibility_revision=snapshot.eligibility_revision,
            )
            for link, snapshot in snapshot_rows
        ),
    )


def _same_statistics_payload(
    persisted: StatisticsSet,
    command: PublishStatisticsSetCommand,
) -> bool:
    """比较同ID重放是否与已发布头和完整成员逐字段相同。"""
    return persisted.status is StatisticsSetStatus.PUBLISHED and persisted.model_dump(
        exclude={"status", "created_at"}
    ) == StatisticsSet(
        **command.model_dump(),
        status=StatisticsSetStatus.PUBLISHED,
        created_at=persisted.created_at,
    ).model_dump(exclude={"status", "created_at"})


class WeeklyLexiconRepository(WeeklyLexiconRepositoryPort):
    """以短事务实现周统计历史只追加和原子终决。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每次调用创建独立Session的工厂。

        Args:
            factory: 绑定真实SQLite文件库的Session工厂。
        """
        self._factory = factory

    def append_contribution_set(self, command: AppendContributionSetCommand) -> ContributionSet:
        """追加完整贡献版本并切换为READY；同ID同载荷无写返回原版本。

        Args:
            command: 贡献头、来源引用和全部词簇成员。

        Returns:
            含稳定有序成员的READY领域对象。

        Raises:
            DomainError: 周锚点、成员值非法或试图覆盖既有历史。
        """
        cluster_ids = [item.cluster_id for item in command.contributions]
        if (
            not _valid_week_anchor(command.week_start)
            or len(cluster_ids) != len(set(cluster_ids))
            or any(
                item.occurrence_count < 0 or item.document_present not in {0, 1}
                for item in command.contributions
            )
        ):
            raise DomainError("immutable_history")
        row = ContributionSetRow(
            id=command.id,
            case_id=command.case_id,
            week_start=command.week_start,
            revision_no=command.revision_no,
            input_item_id=command.input_item_id,
            source_analysis_id=command.source_analysis_id,
            normalization_json=command.normalization_json,
            supersedes_set_id=command.supersedes_set_id,
            status=ContributionSetStatus.BUILDING.value,
        )
        try:
            with session_scope(self._factory) as database:
                # force续跑仍使用确定ID；先核对完整READY载荷，避免重复插入或计频。
                # JSON必须逐字相同，不能把规则变化或半成品误当成可回放历史。
                existing = database.get(ContributionSetRow, command.id)
                if existing is not None:
                    persisted_members = database.scalars(
                        select(FrequencyContributionRow).where(
                            FrequencyContributionRow.contribution_set_id == command.id
                        )
                    ).all()
                    head_fields = (
                        "case_id",
                        "week_start",
                        "revision_no",
                        "input_item_id",
                        "source_analysis_id",
                        "normalization_json",
                        "supersedes_set_id",
                    )
                    member_fields = (
                        "id",
                        "contribution_set_id",
                        "case_id",
                        "cluster_id",
                        "week_start",
                        "occurrence_count",
                        "document_present",
                        "source_analysis_id",
                    )
                    persisted_payload = sorted(
                        tuple(getattr(member, field) for field in member_fields)
                        for member in persisted_members
                    )
                    expected_payload = sorted(
                        (
                            item.id,
                            command.id,
                            command.case_id,
                            item.cluster_id,
                            command.week_start,
                            item.occurrence_count,
                            item.document_present,
                            command.source_analysis_id,
                        )
                        for item in command.contributions
                    )
                    if (
                        existing.status == ContributionSetStatus.READY.value
                        and all(
                            getattr(existing, field) == getattr(command, field)
                            for field in head_fields
                        )
                        and persisted_payload == expected_payload
                    ):
                        return _contribution_projection(existing, persisted_members)
                    # 异载荷继续原INSERT/UNIQUE异常链；移出身份缓存避免同ID对象警告。
                    database.expunge(existing)
                database.add(row)
                database.flush()
                members = [
                    FrequencyContributionRow(
                        id=item.id,
                        contribution_set_id=command.id,
                        case_id=command.case_id,
                        cluster_id=item.cluster_id,
                        week_start=command.week_start,
                        occurrence_count=item.occurrence_count,
                        document_present=item.document_present,
                        source_analysis_id=command.source_analysis_id,
                    )
                    for item in sorted(command.contributions, key=lambda item: item.cluster_id)
                ]
                database.add_all(members)
                database.flush()
                row.status = ContributionSetStatus.READY.value
                database.flush()
                result = _contribution_projection(row, members)
        except IntegrityError as error:
            raise DomainError("immutable_history") from error
        return result

    def publish_statistics_set(self, command: PublishStatisticsSetCommand) -> StatisticsSet:
        """校验完整载荷后原子发布统计集合，同载荷重放返回原对象。

        Args:
            command: 统计头、案例选择、四桶快照和真实manifest。

        Returns:
            含稳定有序完整成员的PUBLISHED领域对象。

        Raises:
            DomainError: 窗口、四桶、引用、manifest或同ID载荷冲突。
        """
        self._validate_publish_command(command)
        row = StatisticsSetRow(
            id=command.id,
            run_id=command.run_id,
            window_start=command.window_start,
            window_end=command.window_end,
            stats_revision=command.stats_revision,
            eligibility_revision=command.eligibility_revision,
            rules_json=command.rules_json,
            manifest_hash=command.manifest_hash,
            status=StatisticsSetStatus.BUILDING.value,
        )
        try:
            with session_scope(self._factory) as database:
                # 为什么：先插入头取得SQLite写锁，同ID并发会在唯一键处串行，避免两个
                # 读事务同时升级写锁产生database is locked。
                database.add(row)
                database.flush()
                for item in command.cases:
                    contribution = database.get(ContributionSetRow, item.contribution_set_id)
                    if (
                        contribution is None
                        or contribution.status != ContributionSetStatus.READY.value
                        or contribution.case_id != item.case_id
                        or contribution.week_start != item.week_start
                    ):
                        raise DomainError("statistics_publish_conflict")
                    database.add(
                        StatisticsSetCaseRow(
                            statistics_set_id=command.id,
                            case_id=item.case_id,
                            week_start=item.week_start,
                            contribution_set_id=item.contribution_set_id,
                            eligible=int(item.eligible),
                            exclusion_reason=item.exclusion_reason,
                        )
                    )
                for item in command.snapshots:
                    snapshot = database.get(TermFrequencySnapshotRow, item.id)
                    if snapshot is None:
                        snapshot = TermFrequencySnapshotRow(
                            id=item.id,
                            cluster_id=item.cluster_id,
                            week_start=item.week_start,
                            occurrence_count=item.occurrence_count,
                            document_count=item.document_count,
                            representative_name=item.representative_name,
                            computed_at=item.computed_at,
                            stats_revision=item.stats_revision,
                            eligibility_revision=item.eligibility_revision,
                        )
                        database.add(snapshot)
                        # ORM未声明relationship；先刷父快照，避免下一次查询触发的
                        # autoflush把关联行排到父行之前而命中真实复合FK。
                        database.flush([snapshot])
                    elif not self._snapshot_matches(snapshot, item):
                        raise DomainError("immutable_history")
                    database.add(
                        StatisticsSetSnapshotRow(
                            statistics_set_id=command.id,
                            cluster_id=item.cluster_id,
                            week_start=item.week_start,
                            snapshot_id=item.id,
                        )
                    )
                database.flush()
                terminal = database.execute(
                    update(StatisticsSetRow)
                    .where(
                        StatisticsSetRow.id == command.id,
                        StatisticsSetRow.status == StatisticsSetStatus.BUILDING.value,
                    )
                    .values(status=StatisticsSetStatus.PUBLISHED.value)
                )
                if terminal.rowcount != 1:
                    raise DomainError("statistics_publish_conflict")
                database.expire(row)
                published = database.get(StatisticsSetRow, command.id)
                if published is None:
                    raise DomainError("statistics_publish_conflict")
                result = _statistics_projection(database, published)
        except IntegrityError as error:
            replay = self._published_replay(command)
            if replay is not None:
                return replay
            raise DomainError("statistics_publish_conflict") from error
        return result

    def create_candidates(
        self,
        commands: Sequence[LexiconCandidateCreate],
    ) -> Sequence[LexiconCandidate]:
        """在单事务中创建只绑定有效PUBLISHED统计集的候选批次。

        Args:
            commands: 按调用方顺序排列的完整候选命令。

        Returns:
            保持输入顺序的PENDING候选领域对象。

        Raises:
            DomainError: 任一统计集不可用或唯一、外键约束冲突。
        """
        try:
            with session_scope(self._factory) as database:
                rows: list[LexiconCandidateRow] = []
                for command in commands:
                    statistics = database.get(StatisticsSetRow, command.statistics_set_id)
                    if (
                        statistics is None
                        or statistics.status != StatisticsSetStatus.PUBLISHED.value
                        or statistics.manifest_hash is None
                        or not statistics.manifest_hash.strip()
                    ):
                        raise DomainError("candidate_not_reviewable")
                    row = LexiconCandidateRow(
                        **command.model_dump(exclude={"status"}),
                        status=command.status.value,
                    )
                    database.add(row)
                    rows.append(row)
                database.flush()
                result = [_candidate_projection(row) for row in rows]
        except IntegrityError as error:
            raise DomainError("candidate_not_reviewable") from error
        return result

    def start_or_get_run(
        self,
        command: WeeklyLexiconCommand,
        idempotency_key: str,
        rules_hash: str,
    ) -> WeeklyLexiconRunRecord:
        """创建或复用周任务头，同版本规则漂移拒绝覆盖历史。"""
        now = datetime.now(command.week_start.tzinfo)
        run_id = _stable_row_id("weekly", idempotency_key)
        job_id = _stable_row_id("job", idempotency_key)
        try:
            with session_scope(self._factory) as database:
                weekly = _reflected_table(database, "weekly_lexicon_runs")
                jobs = _reflected_table(database, "job_runs")
                # 为什么：SQLite把周起点TEXT反射为字符串，不能再拿datetime回查。
                # job_runs的精确幂等串是任务唯一权威，且可稳定推导周运行ID。
                existing_job = (
                    database.execute(
                        select(jobs).where(
                            jobs.c.job_type == "WEEKLY_LEXICON",
                            jobs.c.idempotency_key == idempotency_key,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing_job is not None:
                    persisted_run_id = _stable_row_id(
                        "weekly", str(existing_job["idempotency_key"])
                    )
                    existing_run_id = database.scalar(
                        select(weekly.c.id).where(weekly.c.id == persisted_run_id)
                    )
                    if existing_run_id is None:
                        raise DomainError("analysis_persistence_failed")
                    projected = _run_projection(database, str(existing_run_id))
                    persisted_rules_hash = existing_job.get("error_detail")
                    if persisted_rules_hash not in {None, f"rules_hash:{rules_hash}"}:
                        raise DomainError("immutable_history")
                    if projected.state is JobState.FAILED and command.force_retry_failed:
                        database.execute(
                            update(jobs)
                            .where(jobs.c.id == existing_job["id"])
                            .values(status=JobState.RESUMED.value)
                        )
                        database.flush()
                        return projected.model_copy(update={"state": JobState.RESUMED})
                    return projected
                database.execute(
                    insert(jobs).values(
                        **_known_values(
                            jobs,
                            {
                                "id": job_id,
                                "job_type": "WEEKLY_LEXICON",
                                "idempotency_key": idempotency_key,
                                "status": JobState.RUNNING.value,
                                "scheduled_for": command.week_start,
                                "attempt": 1,
                                "lease_until": None,
                                "error_code": None,
                                "error_detail": f"rules_hash:{rules_hash}",
                                "started_at": now,
                                "finished_at": None,
                            },
                        )
                    )
                )
                database.execute(
                    insert(weekly).values(
                        **_known_values(
                            weekly,
                            {
                                "id": run_id,
                                "week_start": command.week_start,
                                "week_end": command.week_end,
                                "pipeline_version": command.pipeline_version,
                                "status": JobState.RUNNING.value,
                                "source_case_count": None,
                                "input_manifest_hash": None,
                                "input_locked_at": None,
                                "started_at": now,
                                "finished_at": None,
                                "error": None,
                            },
                        )
                    )
                )
                database.flush()
                return _run_projection(database, run_id)
        except IntegrityError:
            with session_scope(self._factory) as database:
                jobs = _reflected_table(database, "job_runs")
                weekly = _reflected_table(database, "weekly_lexicon_runs")
                persisted_key = database.scalar(
                    select(jobs.c.idempotency_key).where(
                        jobs.c.job_type == "WEEKLY_LEXICON",
                        jobs.c.idempotency_key == idempotency_key,
                    )
                )
                existing_id = None
                if persisted_key is not None:
                    candidate_run_id = _stable_row_id("weekly", str(persisted_key))
                    existing_id = database.scalar(
                        select(weekly.c.id).where(weekly.c.id == candidate_run_id)
                    )
                if existing_id is None:
                    raise DomainError("analysis_persistence_failed") from None
                return _run_projection(database, str(existing_id))

    def lock_or_load_inputs(
        self,
        run_id: str,
        week_start: datetime,
        week_end: datetime,
        locked_at: datetime,
    ) -> WeeklyInputManifest:
        """冻结或读取有效案例/current成功分析，并计算排序manifest。"""
        with session_scope(self._factory) as database:
            weekly = _reflected_table(database, "weekly_lexicon_runs")
            header = (
                database.execute(select(weekly).where(weekly.c.id == run_id))
                .mappings()
                .one_or_none()
            )
            if header is None:
                raise DomainError("not_found")
            inputs = _reflected_table(database, "weekly_run_inputs")
            existing = (
                database.execute(
                    select(inputs)
                    .where(inputs.c.run_id == run_id)
                    .order_by(inputs.c.case_id, inputs.c.id)
                )
                .mappings()
                .all()
            )
            # 空清单也能冻结。重试只读已锁定的清单，不用后来变动的案例重建历史。
            if not existing and header["input_locked_at"] is None:
                cases = _reflected_table(database, "video_cases")
                analyses = _reflected_table(database, "case_analyses")
                revisions = _reflected_table(database, "case_revisions")
                # 外连接保留缺当前修订的样本，才能拒绝整批，避免少算案例却发布成功。
                statement = (
                    select(cases, analyses, revisions.c.id)
                    .select_from(cases)
                    .join(analyses, analyses.c.id == cases.c.current_analysis_id)
                    .outerjoin(
                        revisions,
                        (revisions.c.case_id == cases.c.id)
                        & (revisions.c.revision_no == cases.c.revision),
                    )
                )
                conditions = [cases.c.collected_at >= week_start, cases.c.collected_at < week_end]
                if "visible" in cases.c:
                    conditions.append(cases.c.visible.is_(True))
                if "deleted_at" in cases.c:
                    conditions.append(cases.c.deleted_at.is_(None))
                if "status" in analyses.c:
                    conditions.append(analyses.c.status == "SUCCESS")
                source_rows = (
                    database.execute(statement.where(*conditions).order_by(cases.c.id))
                    .mappings()
                    .all()
                )
                for source in source_rows:
                    revision_id = source[revisions.c.id]
                    if revision_id is None:
                        raise DomainError("revision_conflict")
                    case_id = str(source[cases.c.id])
                    analysis_id = str(source[analyses.c.id])
                    sources = []
                    for column, source_type in (
                        ("title", "METADATA"),
                        ("description", "METADATA"),
                        ("transcript", "TRANSCRIPT"),
                    ):
                        value = source.get(column)
                        if isinstance(value, str) and value.strip():
                            sources.append(
                                {
                                    "source_type": source_type,
                                    "source_id": case_id,
                                    "field": column,
                                    "value": value,
                                }
                            )
                    payload = json.dumps(
                        {"case_id": case_id, "analysis_id": analysis_id, "sources": sources},
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    input_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    input_id = _stable_row_id("weekly_input", run_id, case_id, analysis_id)
                    database.execute(
                        insert(inputs).values(
                            **_known_values(
                                inputs,
                                {
                                    "id": input_id,
                                    "run_id": run_id,
                                    "case_id": case_id,
                                    "case_revision_id": revision_id,
                                    "analysis_id": analysis_id,
                                    "input_json": payload,
                                    "input_hash": input_hash,
                                    "status": "PENDING",
                                    "error": None,
                                    "error_code": None,
                                    "created_at": locked_at,
                                    "updated_at": locked_at,
                                },
                            )
                        )
                    )
                database.flush()
                existing = (
                    database.execute(
                        select(inputs)
                        .where(inputs.c.run_id == run_id)
                        .order_by(inputs.c.case_id, inputs.c.id)
                    )
                    .mappings()
                    .all()
                )
                manifest_hash = hashlib.sha256(
                    json.dumps(
                        [
                            {"case_id": str(row["case_id"]), "input_hash": str(row["input_hash"])}
                            for row in existing
                        ],
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                database.execute(
                    update(weekly)
                    .where(weekly.c.id == run_id)
                    .values(
                        **_known_values(
                            weekly,
                            {
                                "input_manifest_hash": manifest_hash,
                                "input_locked_at": locked_at,
                                "source_case_count": len(existing),
                            },
                        )
                    )
                )
                # 首次返回与重放都用数据库回读的时间形状，避免时区表示差异。
                header = (
                    database.execute(select(weekly).where(weekly.c.id == run_id)).mappings().one()
                )
            manifest_hash = str(
                header.get("input_manifest_hash") or hashlib.sha256(b"[]").hexdigest()
            )
            return WeeklyInputManifest(
                run_id=run_id,
                input_manifest_hash=manifest_hash,
                input_locked_at=header.get("input_locked_at") or locked_at,
                items=tuple(
                    WeeklyInputItem(
                        id=str(row["id"]),
                        run_id=str(row["run_id"]),
                        case_id=str(row["case_id"]),
                        case_revision_id=str(row["case_revision_id"]),
                        analysis_id=str(row["analysis_id"]),
                        input_json=str(row["input_json"]),
                        input_hash=str(row["input_hash"]),
                        status=str(row["status"]),
                        error=row.get("error") or row.get("error_code"),
                    )
                    for row in existing
                ),
            )

    def save_extraction_batch(self, command: WeeklyExtractionBatch) -> None:
        """以逐输入短事务保存原始表面词，零提取仍更新输入状态。"""
        try:
            with session_scope(self._factory) as database:
                extractions = _reflected_table(database, "raw_term_extractions")
                inputs = _reflected_table(database, "weekly_run_inputs")
                existing = (
                    database.execute(
                        select(extractions)
                        .where(
                            extractions.c.run_id == command.run_id,
                            extractions.c.input_item_id == command.input_item_id,
                        )
                        .order_by(extractions.c.id)
                    )
                    .mappings()
                    .all()
                )
                expected = []
                for index, item in enumerate(command.items):
                    values = {
                        "id": _stable_row_id(
                            "extraction", command.run_id, command.input_item_id, index
                        ),
                        "run_id": command.run_id,
                        "input_item_id": command.input_item_id,
                        "case_id": command.case_id,
                        "model_call_id": command.model_call_id,
                        "surface_form": item.surface_form,
                        "normalized_form": _normalize_surface_form(item.surface_form),
                        "occurrence_count": item.count,
                        "count": item.count,
                        "confidence": item.confidence,
                        "evidence_json": json.dumps(
                            [evidence.model_dump() for evidence in item.evidence],
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    }
                    expected.append(_known_values(extractions, values))
                if existing:
                    comparable_columns = tuple(expected[0]) if expected else ()
                    if len(existing) != len(expected) or any(
                        any(row[column] != values[column] for column in comparable_columns)
                        for row, values in zip(existing, expected, strict=True)
                    ):
                        raise DomainError("immutable_history")
                    return
                for values in expected:
                    database.execute(insert(extractions).values(**values))
                database.execute(
                    update(inputs)
                    .where(inputs.c.id == command.input_item_id)
                    .values(
                        **_known_values(
                            inputs, {"status": "SUCCESS", "error": None, "error_code": None}
                        )
                    )
                )
        except IntegrityError as error:
            raise DomainError("analysis_persistence_failed") from error

    def save_normalization_batch(self, command: WeeklyNormalizationBatch) -> None:
        """保存词簇/成员，再逐案例追加完整贡献集合。"""
        try:
            with session_scope(self._factory) as database:
                clusters = _reflected_table(database, "term_clusters")
                members = _reflected_table(database, "term_cluster_members")
                for cluster in command.clusters:
                    existing_cluster = (
                        database.execute(select(clusters).where(clusters.c.id == cluster.id))
                        .mappings()
                        .one_or_none()
                    )
                    if existing_cluster is None:
                        database.execute(
                            insert(clusters).values(
                                **_known_values(
                                    clusters,
                                    {
                                        "id": cluster.id,
                                        "representative_name": cluster.representative_name,
                                        "normalized_key": cluster.normalized_key,
                                        "linked_term_id": cluster.linked_term_id,
                                    },
                                )
                            )
                        )
                    elif any(
                        existing_cluster[column] != value
                        for column, value in {
                            "representative_name": cluster.representative_name,
                            "normalized_key": cluster.normalized_key,
                            "linked_term_id": cluster.linked_term_id,
                        }.items()
                    ):
                        raise DomainError("immutable_history")
                    for member in cluster.members:
                        existing_member = (
                            database.execute(
                                select(members).where(
                                    members.c.cluster_id == cluster.id,
                                    members.c.normalized_form == member.normalized_form,
                                )
                            )
                            .mappings()
                            .one_or_none()
                        )
                        member_values = {
                            "cluster_id": cluster.id,
                            "surface_form": member.surface_form,
                            "normalized_form": member.normalized_form,
                            "merge_method": member.merge_method,
                            "merge_confidence": member.merge_confidence,
                            "evidence_json": member.evidence_json,
                        }
                        if existing_member is None:
                            database.execute(
                                insert(members).values(**_known_values(members, member_values))
                            )
                        elif any(
                            existing_member[column] != value
                            for column, value in member_values.items()
                        ):
                            raise DomainError("immutable_history")
        except IntegrityError as error:
            raise DomainError("analysis_persistence_failed") from error
        for contribution in command.contribution_commands:
            self.append_contribution_set(contribution)

    def record_weekly_step(self, result: JobStepResult) -> JobStepResult:
        """记录周批步骤；只允许卡09四个步骤。"""
        if result.step.value not in {"EXTRACT", "NORMALIZE", "AGGREGATE", "CANDIDATE_GEN"}:
            raise DomainError("immutable_history")
        try:
            with session_scope(self._factory) as database:
                steps = _reflected_table(database, "job_steps")
                existing = (
                    database.execute(
                        select(steps).where(
                            steps.c.job_id == result.job_id,
                            steps.c.step_name == result.step.value,
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing is None:
                    database.execute(
                        insert(steps).values(
                            **_known_values(
                                steps,
                                {
                                    "job_id": result.job_id,
                                    "step_name": result.step.value,
                                    "status": result.state.value,
                                    "attempt": 1,
                                    "started_at": None,
                                    "finished_at": None,
                                },
                            )
                        )
                    )
                elif existing["status"] != result.state.value:
                    database.execute(
                        update(steps)
                        .where(
                            steps.c.job_id == result.job_id,
                            steps.c.step_name == result.step.value,
                        )
                        .values(status=result.state.value)
                    )
            return result
        except IntegrityError as error:
            raise DomainError("immutable_history") from error

    def finish_run(
        self,
        run_id: str,
        state: JobState,
        error_code: str | None,
        statistics_set_id: str | None = None,
    ) -> WeeklyLexiconRunRecord:
        """在短事务同步任务头与周运行头终态。"""
        if state not in {JobState.SUCCESS, JobState.FAILED}:
            raise DomainError("immutable_history")
        with session_scope(self._factory) as database:
            now = datetime.now().astimezone()
            weekly = _reflected_table(database, "weekly_lexicon_runs")
            current = (
                database.execute(select(weekly).where(weekly.c.id == run_id))
                .mappings()
                .one_or_none()
            )
            if current is None:
                raise DomainError("not_found")
            jobs = _reflected_table(database, "job_runs")
            idempotency_key = (
                f"weekly-lexicon:{_week_key(current['week_start'])}:{current['pipeline_version']}"
            )
            job_id = _stable_row_id("job", idempotency_key)
            job_state = database.scalar(select(jobs.c.status).where(jobs.c.id == job_id))
            if current["status"] == state.value and current.get("error") == error_code:
                return _run_projection(database, run_id)
            if current["status"] == JobState.SUCCESS.value or (
                current["status"] == JobState.FAILED.value
                and (state is not JobState.SUCCESS or job_state != JobState.RESUMED.value)
            ):
                raise DomainError("immutable_history")
            database.execute(
                update(weekly)
                .where(weekly.c.id == run_id)
                .values(
                    **_known_values(
                        weekly,
                        {
                            "status": state.value,
                            "finished_at": now,
                            "error": error_code,
                        },
                    )
                )
            )
            database.execute(
                update(jobs)
                .where(jobs.c.id == job_id)
                .values(status=state.value, error_code=error_code, finished_at=now)
            )
            database.flush()
            return _run_projection(database, run_id)

    def _validate_publish_command(self, command: PublishStatisticsSetCommand) -> None:
        """在写事务前拒绝错误窗口、重复成员、缺桶和伪manifest。"""
        if (
            not _valid_week_anchor(command.window_start)
            or not _valid_week_anchor(command.window_end)
            or command.window_end - command.window_start != timedelta(days=28)
            or len(command.manifest_hash) != 64
            or any(character not in "0123456789abcdef" for character in command.manifest_hash)
            or command.manifest_hash != _manifest(command)
        ):
            raise DomainError("statistics_publish_conflict")
        case_keys = [(item.case_id, item.week_start) for item in command.cases]
        snapshot_keys = [(item.cluster_id, item.week_start) for item in command.snapshots]
        if len(case_keys) != len(set(case_keys)) or len(snapshot_keys) != len(set(snapshot_keys)):
            raise DomainError("statistics_publish_conflict")
        expected_weeks = {command.window_start + timedelta(days=7 * offset) for offset in range(4)}
        cluster_weeks: defaultdict[str, set[datetime]] = defaultdict(set)
        for snapshot in command.snapshots:
            if (
                snapshot.stats_revision != command.stats_revision
                or snapshot.eligibility_revision != command.eligibility_revision
            ):
                raise DomainError("statistics_publish_conflict")
            cluster_weeks[snapshot.cluster_id].add(snapshot.week_start)
        if any(weeks != expected_weeks for weeks in cluster_weeks.values()):
            raise DomainError("statistics_publish_conflict")

    @staticmethod
    def _snapshot_matches(
        row: TermFrequencySnapshotRow,
        item: StatisticsSnapshotInput,
    ) -> bool:
        """判断既有不可变快照是否与发布命令逐字段一致。"""
        return (
            row.cluster_id == item.cluster_id
            and row.week_start == item.week_start
            and row.occurrence_count == item.occurrence_count
            and row.document_count == item.document_count
            and row.representative_name == item.representative_name
            and row.computed_at == item.computed_at
            and row.stats_revision == item.stats_revision
            and row.eligibility_revision == item.eligibility_revision
        )

    def _published_replay(self, command: PublishStatisticsSetCommand) -> StatisticsSet | None:
        """唯一键竞争回滚后读取同ID已发布对象并核对完整载荷。"""
        with session_scope(self._factory) as database:
            row = database.get(StatisticsSetRow, command.id)
            if row is None:
                return None
            persisted = _statistics_projection(database, row)
            return persisted if _same_statistics_payload(persisted, command) else None
