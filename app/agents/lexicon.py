"""卡09周词库Agent：冻结输入、确定性归一并生成四周候选。"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from app.core.config import LexiconWeeklyConfig
from app.domain.entities import (
    AppendContributionSetCommand,
    ContributionItem,
    DomainError,
    JobState,
    JobStepResult,
    LexiconCandidateCreate,
    LexiconCandidateStatus,
    Message,
    MessageRole,
    PipelineStep,
    PublishStatisticsSetCommand,
    StatisticsSetCaseInput,
    StatisticsSnapshotInput,
    TermClusterMemberUpsert,
    TermClusterUpsert,
    WeeklyExtractionBatch,
    WeeklyExtractionItem,
    WeeklyExtractionResponse,
    WeeklyInputManifest,
    WeeklyLexiconCommand,
    WeeklyLexiconResult,
    WeeklyLexiconRunRecord,
    WeeklyNormalizationBatch,
)
from app.domain.ports import ClockPort, LLMPort, WeeklyLexiconRepositoryPort

_ALLOWED_ERRORS = {
    "datetime_must_be_utc",
    "invalid_week_window",
    "invalid_collection_config",
    "immutable_history",
    "lease_conflict",
    "invalid_analysis_payload",
    "analysis_generation_failed",
    "analysis_persistence_failed",
    "statistics_publish_conflict",
    "candidate_not_reviewable",
    "published_statistics_not_found",
    "not_found",
}


def _canonical_json(value: object) -> str:
    """生成规则、manifest和持久化证据共用的规范JSON。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _stable_id(prefix: str, *parts: object) -> str:
    """由不可变输入生成可重放的短ID。"""
    digest = hashlib.sha256(_canonical_json(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def canonical_manifest_hash(items: Sequence[Mapping[str, object]]) -> str:
    """对按内容稳定排序的输入摘要计算小写SHA-256。"""
    ordered = sorted((dict(item) for item in items), key=_canonical_json)
    return hashlib.sha256(_canonical_json(ordered).encode("utf-8")).hexdigest()


def normalize_surface_form(value: str) -> str:
    """执行NFKC、casefold、删除Unicode P/Z并去除首尾空白。"""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return "".join(
        char for char in folded if unicodedata.category(char)[0] not in {"P", "Z"}
    ).strip()


def edit_ratio(left: str, right: str) -> Decimal:
    """返回两个字符串的Levenshtein距离占较长长度比例。"""
    if left == right:
        return Decimal(0)
    if not left or not right:
        return Decimal(1)
    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, start=1):
        current = [left_index]
        for right_index, right_char in enumerate(right, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[right_index] + 1,
                    previous[right_index - 1] + (left_char != right_char),
                )
            )
        previous = current
    return Decimal(previous[-1]) / Decimal(max(len(left), len(right)))


def bigram_jaccard(left: str, right: str) -> Decimal:
    """返回字符bigram集合的Jaccard相似度。"""
    left_pairs = {left[index : index + 2] for index in range(max(0, len(left) - 1))}
    right_pairs = {right[index : index + 2] for index in range(max(0, len(right) - 1))}
    if not left_pairs and not right_pairs:
        return Decimal(1 if left == right else 0)
    union = left_pairs | right_pairs
    return Decimal(len(left_pairs & right_pairs)) / Decimal(len(union))


def passes_merge_prefilter(
    surface_document_count: int,
    surface_active_weeks: int,
    config: LexiconWeeklyConfig,
) -> bool:
    """按方案A的3 OR 2弱门槛决定是否进入精细合并。"""
    return (
        surface_document_count >= config.merge_prefilter_document_count_min
        or surface_active_weeks >= config.merge_prefilter_active_weeks_min
    )


def complete_link_clusters(
    values: Sequence[str], approved_edges: Iterable[tuple[str, str]]
) -> tuple[tuple[str, ...], ...]:
    """按稳定顺序做complete-link成簇，禁止相似链吞并。"""
    edges = {tuple(sorted(edge)) for edge in approved_edges}
    clusters: list[list[str]] = []
    for value in sorted(set(values)):
        target = next(
            (
                cluster
                for cluster in clusters
                if all(tuple(sorted((value, member))) in edges for member in cluster)
            ),
            None,
        )
        if target is None:
            clusters.append([value])
        else:
            target.append(value)
    return tuple(tuple(cluster) for cluster in clusters)


def build_rules_report(config: LexiconWeeklyConfig) -> dict[str, object]:
    """返回进入rules_hash和阈值报告的固定19项规则。"""
    return {
        "window_days": config.window_days,
        "hot_window_weeks": config.hot_window_weeks,
        "active_weeks_min": config.active_weeks_min,
        "documents_floor": config.documents_floor,
        "documents_percentile": config.documents_percentile,
        "percentile_method": config.percentile_method,
        "min_merge_chars": config.min_merge_chars,
        "edit_ratio_max": config.edit_ratio_max,
        "bigram_jaccard_min": config.bigram_jaccard_min,
        "llm_merge_confidence_min": config.llm_merge_confidence_min,
        "llm_semantic_merge_confidence_min": config.llm_semantic_merge_confidence_min,
        "pipeline_version": config.pipeline_version,
        "normalization_version": config.normalization_version,
        "extraction_prompt_version": config.extraction_prompt_version,
        "cluster_method": "complete_link",
        "merge_prefilter_document_count_min": config.merge_prefilter_document_count_min,
        "merge_prefilter_active_weeks_min": config.merge_prefilter_active_weeks_min,
        "merge_prefilter_logic": "OR",
        "merge_prefilter_scope": "surface_form_four_week",
    }


def candidate_status(
    active_weeks: int,
    four_week_documents: int,
    documents_threshold: int,
    *,
    complete_weeks: bool,
) -> LexiconCandidateStatus:
    """在概念频次聚合后判定PENDING或OBSERVING。"""
    if complete_weeks and active_weeks >= 3 and four_week_documents >= documents_threshold:
        return LexiconCandidateStatus.PENDING
    return LexiconCandidateStatus.OBSERVING


def stability_score(active_weeks: int, documents: int, threshold: int) -> float:
    """计算并按6位ROUND_HALF_EVEN一次量化稳定分。"""
    if threshold <= 0:
        raise DomainError("invalid_collection_config")
    score = (Decimal(active_weeks) / Decimal(4)) * min(
        Decimal(1), Decimal(documents) / Decimal(threshold)
    )
    return float(score.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN))


def aggregate_four_week_cluster(
    rows: Sequence[Mapping[str, Any]], window_end: datetime
) -> dict[str, object]:
    """汇总精确四桶并按四级键选择代表词，W-4仅排除不删除。"""
    window_start = window_end - timedelta(days=28)
    weeks = tuple(window_start + timedelta(days=7 * offset) for offset in range(4))
    eligible = [row for row in rows if row["week_start"] in weeks]
    buckets = tuple(
        sum(int(row["count"]) for row in eligible if row["week_start"] == week) for week in weeks
    )
    documents = len({row["case_id"] for row in eligible})
    per_surface: defaultdict[str, dict[str, object]] = defaultdict(
        lambda: {"occurrences": 0, "cases": set()}
    )
    for row in eligible:
        data = per_surface[str(row["surface_form"])]
        data["occurrences"] = int(data["occurrences"]) + int(row["count"])
        cast_cases = data["cases"]
        if isinstance(cast_cases, set):
            cast_cases.add(row["case_id"])
    representative = min(
        per_surface,
        key=lambda surface: (
            -int(per_surface[surface]["occurrences"]),
            -len(per_surface[surface]["cases"]),  # type: ignore[arg-type]
            normalize_surface_form(surface),
            surface,
        ),
        default="",
    )
    return {
        "occurrences": sum(buckets),
        "documents": documents,
        "active_weeks": sum(value > 0 for value in buckets),
        "buckets": buckets,
        "representative_name": representative,
    }


class WeeklyLexiconAgent:
    """编排周输入冻结、LLM提取、确定性归一、统计发布和候选生成。"""

    def __init__(
        self,
        repository: WeeklyLexiconRepositoryPort,
        llm: LLMPort,
        clock: ClockPort,
        config: LexiconWeeklyConfig,
    ) -> None:
        """保存周批仓储、结构化LLM、UTC时钟与冻结配置。"""
        self._repository = repository
        self._llm = llm
        self._clock = clock
        self._config = config

    def run(self, command: WeeklyLexiconCommand) -> WeeklyLexiconResult:
        """执行一个已闭合UTC整周，同键重放直接返回原任务。"""
        now = self._clock.now()
        self._validate(command, now)
        report = build_rules_report(self._config)
        rules_hash = hashlib.sha256(_canonical_json(report).encode("utf-8")).hexdigest()
        key = f"weekly-lexicon:{command.week_start.date().isoformat()}:{command.pipeline_version}"
        run = self._repository.start_or_get_run(command, key, rules_hash)
        if run.state is JobState.SUCCESS or (
            run.state is JobState.FAILED and not command.force_retry_failed
        ):
            return self._result(run, (), (), report)

        manifest = self._repository.lock_or_load_inputs(
            run.run_id, command.week_start, command.week_end, now
        )
        batches, failed_count = self._extract(run, manifest)
        self._step(run.job_id, PipelineStep.EXTRACT)
        normalization = self._normalize(run, command, batches, manifest)
        self._repository.save_normalization_batch(normalization)
        self._step(run.job_id, PipelineStep.NORMALIZE)
        statistics = self._publish(run, command, manifest, normalization, now, report)
        self._step(run.job_id, PipelineStep.AGGREGATE)
        candidates = self._candidate_commands(run, statistics.id, normalization, now)
        self._repository.create_candidates(candidates)
        self._step(run.job_id, PipelineStep.CANDIDATE_GEN)
        finished = self._repository.finish_run(
            run.run_id, JobState.SUCCESS, None, statistics_set_id=statistics.id
        ).model_copy(update={"input_failed_count": failed_count})
        pending = tuple(
            item.id for item in candidates if item.status is LexiconCandidateStatus.PENDING
        )
        observing = tuple(
            item.id for item in candidates if item.status is LexiconCandidateStatus.OBSERVING
        )
        return self._result(finished, pending, observing, report)

    def _validate(self, command: WeeklyLexiconCommand, now: datetime) -> None:
        """拒绝非UTC、非周一、非7天、未闭窗或规则版本漂移。"""
        for value in (command.week_start, command.week_end, now):
            if value.tzinfo is None or value.utcoffset() != timedelta(0):
                raise DomainError("datetime_must_be_utc")
        if (
            command.week_start.weekday() != 0
            or command.week_start.time() != datetime.min.time()
            or command.week_end - command.week_start != timedelta(days=self._config.window_days)
            or command.week_end > now
        ):
            raise DomainError("invalid_week_window")
        if (
            command.pipeline_version != self._config.pipeline_version
            or len(build_rules_report(self._config)) != 19
        ):
            raise DomainError("invalid_collection_config")

    def _extract(
        self, run: WeeklyLexiconRunRecord, manifest: WeeklyInputManifest
    ) -> tuple[tuple[WeeklyExtractionBatch, ...], int]:
        """逐输入调用LLM且不持有仓储事务，失败项不从manifest消失。"""
        batches: list[WeeklyExtractionBatch] = []
        failures = 0
        for item in sorted(manifest.items, key=lambda value: (value.case_id, value.id)):
            try:
                payload = json.loads(item.input_json)
                # 为什么改走generate_metered：真实Provider的每次HTTP尝试都要落model_calls，
                # 且批次必须引用真实存在的审计行；请求号按run与输入项派生，重放不会重复建事件。
                generation = self._llm.generate_metered(
                    (
                        Message(role=MessageRole.SYSTEM, content="只提取心理词并返回证据定位。"),
                        Message(role=MessageRole.USER, content=_canonical_json(payload)),
                    ),
                    WeeklyExtractionResponse,
                    "WEEKLY_LEXICON_EXTRACT",
                    _stable_id("usage", run.run_id, item.id),
                )
                response = generation.output
                if not isinstance(response, WeeklyExtractionResponse):
                    raise DomainError("invalid_analysis_payload")
                allowed = {
                    (source["source_type"], source["source_id"], source["field"])
                    for source in payload.get("sources", [])
                }
                if any(
                    (evidence.source_type, evidence.source_id, evidence.field) not in allowed
                    for extracted in response.items
                    for evidence in extracted.evidence
                ):
                    raise DomainError("invalid_analysis_payload")
                batch = WeeklyExtractionBatch(
                    run_id=run.run_id,
                    input_item_id=item.id,
                    case_id=item.case_id,
                    # 引用最后一次成功attempt的call id，避免另造与审计表脱节的悬空外键。
                    model_call_id=generation.attempts[-1].model_call_id,
                    items=tuple(
                        sorted(
                            response.items,
                            key=lambda value: normalize_surface_form(value.surface_form),
                        )
                    ),
                )
                self._repository.save_extraction_batch(batch)
                batches.append(batch)
            except DomainError:
                failures += 1
            except Exception:
                failures += 1
        return tuple(batches), failures

    def _normalize(
        self,
        run: WeeklyLexiconRunRecord,
        command: WeeklyLexiconCommand,
        batches: Sequence[WeeklyExtractionBatch],
        manifest: WeeklyInputManifest,
    ) -> WeeklyNormalizationBatch:
        """先按相同规范词精确归组，并生成每案例完整贡献。"""
        grouped: defaultdict[str, list[tuple[WeeklyExtractionBatch, WeeklyExtractionItem]]] = (
            defaultdict(list)
        )
        for batch in batches:
            for item in batch.items:
                normalized = normalize_surface_form(item.surface_form)
                if normalized:
                    grouped[normalized].append((batch, item))
        clusters: list[TermClusterUpsert] = []
        cluster_ids: dict[str, str] = {}
        for normalized, members in sorted(grouped.items()):
            cluster_id = _stable_id("cluster", normalized)
            cluster_ids[normalized] = cluster_id
            representative = min(
                (item.surface_form.strip() for _, item in members),
                key=lambda surface: (
                    -sum(item.count for _, item in members if item.surface_form.strip() == surface),
                    -len(
                        {
                            batch.case_id
                            for batch, item in members
                            if item.surface_form.strip() == surface
                        }
                    ),
                    normalize_surface_form(surface),
                    surface,
                ),
            )
            unique_members = {
                (item.surface_form.strip(), normalize_surface_form(item.surface_form)): item
                for _, item in members
            }
            clusters.append(
                TermClusterUpsert(
                    id=cluster_id,
                    representative_name=representative,
                    normalized_key=normalized,
                    linked_term_id=None,
                    members=tuple(
                        TermClusterMemberUpsert(
                            surface_form=surface,
                            normalized_form=normalized_form,
                            merge_method="EXACT_NORMALIZED",
                            merge_confidence=1.0,
                            evidence_json=_canonical_json(
                                [evidence.model_dump() for evidence in item.evidence]
                            ),
                        )
                        for (surface, normalized_form), item in sorted(unique_members.items())
                    ),
                )
            )
        commands: list[AppendContributionSetCommand] = []
        # 输入行ID标识本次周批输入，分析ID才是贡献的依据；按ID关联以免乱序时串错分析。
        analysis_ids = {item.id: item.analysis_id for item in manifest.items}
        for batch in batches:
            per_cluster: defaultdict[str, int] = defaultdict(int)
            for item in batch.items:
                normalized = normalize_surface_form(item.surface_form)
                if normalized in cluster_ids:
                    per_cluster[cluster_ids[normalized]] += item.count
            commands.append(
                AppendContributionSetCommand(
                    id=_stable_id("contrib", run.run_id, batch.input_item_id),
                    case_id=batch.case_id,
                    week_start=command.week_start,
                    revision_no=1,
                    input_item_id=batch.input_item_id,
                    source_analysis_id=analysis_ids[batch.input_item_id],
                    normalization_json=_canonical_json(
                        {"version": self._config.normalization_version}
                    ),
                    supersedes_set_id=None,
                    contributions=tuple(
                        ContributionItem(
                            id=_stable_id("frequency", run.run_id, batch.input_item_id, cluster_id),
                            cluster_id=cluster_id,
                            occurrence_count=count,
                            document_present=1,
                        )
                        for cluster_id, count in sorted(per_cluster.items())
                    ),
                )
            )
        return WeeklyNormalizationBatch(
            run_id=run.run_id,
            clusters=tuple(clusters),
            contribution_commands=tuple(commands),
        )

    def _publish(
        self,
        run: WeeklyLexiconRunRecord,
        command: WeeklyLexiconCommand,
        manifest: WeeklyInputManifest,
        normalization: WeeklyNormalizationBatch,
        now: datetime,
        report: dict[str, object],
    ) -> Any:
        """发布含四个显式周桶的确定性统计集合。"""
        window_end = now - timedelta(
            days=now.weekday(),
            hours=now.hour,
            minutes=now.minute,
            seconds=now.second,
            microseconds=now.microsecond,
        )
        window_start = window_end - timedelta(days=28)
        snapshots: list[StatisticsSnapshotInput] = []
        counts: defaultdict[str, tuple[int, int]] = defaultdict(lambda: (0, 0))
        for contribution in normalization.contribution_commands:
            for item in contribution.contributions:
                occurrences, documents = counts[item.cluster_id]
                counts[item.cluster_id] = (
                    occurrences + item.occurrence_count,
                    documents + item.document_present,
                )
        names = {cluster.id: cluster.representative_name for cluster in normalization.clusters}
        for cluster_id in sorted(names):
            for offset in range(4):
                week_start = window_start + timedelta(days=7 * offset)
                occurrences, documents = (
                    counts[cluster_id] if week_start == command.week_start else (0, 0)
                )
                snapshots.append(
                    StatisticsSnapshotInput(
                        id=_stable_id("snapshot", cluster_id, week_start.isoformat()),
                        cluster_id=cluster_id,
                        week_start=week_start,
                        occurrence_count=occurrences,
                        document_count=documents,
                        representative_name=names[cluster_id],
                        computed_at=now,
                        stats_revision=1,
                        eligibility_revision=1,
                    )
                )
        # 仓库会按案例和归属周重算清单哈希，发布命令和清单须使用同一批成员。
        cases = tuple(
            StatisticsSetCaseInput(
                case_id=cmd.case_id,
                week_start=cmd.week_start,
                contribution_set_id=cmd.id,
                eligible=True,
                exclusion_reason=None,
            )
            for cmd in sorted(
                normalization.contribution_commands, key=lambda cmd: (cmd.case_id, cmd.week_start)
            )
        )
        manifest_payload = {
            "cases": [
                {
                    "case_id": item.case_id,
                    "week_start": item.week_start.isoformat().replace("+00:00", "Z"),
                    "contribution_set_id": item.contribution_set_id,
                    "eligible": item.eligible,
                    "exclusion_reason": item.exclusion_reason,
                }
                for item in cases
            ],
            "snapshots": [
                {
                    "cluster_id": item.cluster_id,
                    "week_start": item.week_start.isoformat().replace("+00:00", "Z"),
                    "snapshot_id": item.id,
                }
                for item in sorted(
                    snapshots, key=lambda value: (value.cluster_id, value.week_start, value.id)
                )
            ],
        }
        publish = PublishStatisticsSetCommand(
            id=_stable_id("stats", run.run_id, window_end.isoformat()),
            run_id=run.run_id,
            window_start=window_start,
            window_end=window_end,
            stats_revision=1,
            eligibility_revision=1,
            rules_json=_canonical_json(
                {**report, "input_manifest_hash": manifest.input_manifest_hash}
            ),
            manifest_hash=hashlib.sha256(
                _canonical_json(manifest_payload).encode("utf-8")
            ).hexdigest(),
            cases=cases,
            snapshots=tuple(snapshots),
        )
        return self._repository.publish_statistics_set(publish)

    def _candidate_commands(
        self,
        run: WeeklyLexiconRunRecord,
        statistics_set_id: str,
        normalization: WeeklyNormalizationBatch,
        now: datetime,
    ) -> tuple[LexiconCandidateCreate, ...]:
        """为当前不足四周的簇生成保留完整趋势的OBSERVING候选。"""
        counts: defaultdict[str, tuple[int, int]] = defaultdict(lambda: (0, 0))
        for command in normalization.contribution_commands:
            for item in command.contributions:
                occurrences, documents = counts[item.cluster_id]
                counts[item.cluster_id] = (
                    occurrences + item.occurrence_count,
                    documents + item.document_present,
                )
        return tuple(
            LexiconCandidateCreate(
                id=_stable_id("candidate", run.run_id, cluster.id),
                run_id=run.run_id,
                cluster_id=cluster.id,
                proposed_name=cluster.representative_name,
                four_week_occurrences=counts[cluster.id][0],
                four_week_documents=counts[cluster.id][1],
                active_weeks=1 if counts[cluster.id][0] else 0,
                stability_score=stability_score(
                    1 if counts[cluster.id][0] else 0,
                    counts[cluster.id][1],
                    self._config.documents_floor,
                ),
                statistics_set_id=statistics_set_id,
                supersedes_candidate_id=None,
                status=LexiconCandidateStatus.OBSERVING,
            )
            for cluster in normalization.clusters
        )

    def _step(self, job_id: str, step: PipelineStep) -> None:
        """记录一个允许步骤成功，供失败续跑定位。"""
        self._repository.record_weekly_step(
            JobStepResult(job_id=job_id, step=step, state=JobState.SUCCESS)
        )

    @staticmethod
    def _result(
        run: WeeklyLexiconRunRecord,
        pending: tuple[str, ...],
        observing: tuple[str, ...],
        report: dict[str, object],
    ) -> WeeklyLexiconResult:
        """把任务记录投影为公开结果，未知字段保持None。"""
        return WeeklyLexiconResult(
            **run.model_dump(),
            pending_candidate_ids=pending,
            observing_candidate_ids=observing,
            threshold_report=report,
        )
