"""确定性心理词评分：计算可复现的 C/H/R、排序、证据与幂等结果。"""

from __future__ import annotations

import json
import math
import unicodedata
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from hashlib import sha256
from typing import Any

from app.core.config import ScoringConfig
from app.domain.entities import (
    CategoryWeightEvidence,
    DomainError,
    ScoredTerm,
    ScoringContext,
    ScoringEvidence,
    ScoringItemCreate,
    ScoringRequest,
    ScoringResult,
    ScoringRunCreate,
    ScoringTermInput,
    StatisticsSet,
    SupportCaseEvidence,
    TermStatus,
)
from app.domain.ports import ClockPort, ScoringRepositoryPort

_DECIMAL_ZERO = Decimal("0")
_DECIMAL_ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class _Candidate:
    """保存完成量化但尚未按词簇去重和排名的内部候选。"""

    source: ScoringTermInput
    category_numerator: Decimal
    category_denominator: Decimal
    category_score: Decimal
    heat_score: Decimal
    relevance_score: Decimal
    total_score: Decimal
    keywords: tuple[str, ...]
    matched_keywords: tuple[str, ...]
    keyword_hit_rate: Decimal
    character_ngram_similarity: Decimal
    support_cases: tuple[SupportCaseEvidence, ...]
    category_max_four_week_documents: int


def _utf8(value: str) -> bytes:
    return value.encode("utf-8")


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _fixed(value: float | Decimal, places: int = 12) -> str:
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    return f"{decimal_value:.{places}f}"


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _quantize(value: Decimal, config: ScoringConfig) -> Decimal:
    quantum = Decimal(1).scaleb(-config.score_decimal_places)
    try:
        with localcontext() as context:
            context.prec = 28
            result = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    except (InvalidOperation, ValueError) as error:
        raise DomainError("invalid_score_value") from error
    _validate_score(result)
    return result


def _validate_score(value: Decimal) -> None:
    if not value.is_finite() or not _DECIMAL_ZERO <= value <= _DECIMAL_ONE:
        raise DomainError("invalid_score_value")


def _heat_score(term_documents: int, maximum_documents: int, config: ScoringConfig) -> float:
    """按卡06 log1p 规则计算并量化热度，零分母返回零。"""
    if term_documents < 0 or maximum_documents < 0:
        raise DomainError("invalid_score_value")
    if term_documents == 0 or maximum_documents == 0:
        return 0.0
    value = Decimal(str(math.log1p(term_documents) / math.log1p(maximum_documents)))
    _validate_score(value)
    return float(_quantize(value, config))


def _weighted_total(
    category_score: float,
    heat_score: float,
    relevance_score: float,
    config: ScoringConfig,
) -> float:
    """只用已量化 C/H/R 计算并量化总分。"""
    components = tuple(
        Decimal(str(value)) for value in (category_score, heat_score, relevance_score)
    )
    for component in components:
        _validate_score(component)
    total = (
        components[0] * Decimal(str(config.category_weight))
        + components[1] * Decimal(str(config.heat_weight))
        + components[2] * Decimal(str(config.relevance_weight))
    )
    return float(_quantize(total, config))


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    characters = (
        " "
        if unicodedata.category(character)[0] in {"P", "Z"} or character.isspace()
        else character
        for character in normalized
    )
    return " ".join("".join(characters).split())


def _trigrams(value: str, size: int) -> set[str]:
    if len(value) < size:
        return set()
    return {value[index : index + size] for index in range(len(value) - size + 1)}


def _category_values(
    evidence: tuple[CategoryWeightEvidence, ...], category_id: str
) -> tuple[Decimal, Decimal]:
    seen: dict[tuple[str, str, str], tuple[Decimal, Decimal]] = {}
    for item in sorted(
        evidence,
        key=lambda value: (
            _utf8(value.case_id),
            _utf8(value.analysis_id),
            _utf8(value.category_id),
        ),
    ):
        values = (Decimal(str(item.category_confidence)), Decimal(str(item.term_confidence)))
        if any(
            not value.is_finite() or not _DECIMAL_ZERO <= value <= _DECIMAL_ONE for value in values
        ):
            raise DomainError("invalid_score_value")
        key = (item.case_id, item.analysis_id, item.category_id)
        previous = seen.get(key)
        if previous is not None and previous != values:
            raise DomainError("invalid_score_value")
        seen[key] = values
    numerator = _DECIMAL_ZERO
    denominator = _DECIMAL_ZERO
    with localcontext() as context:
        context.prec = 28
        for key, values in seen.items():
            contribution = values[0] * values[1]
            denominator += contribution
            if key[2] == category_id:
                numerator += contribution
    if not numerator.is_finite() or not denominator.is_finite() or numerator > denominator:
        raise DomainError("invalid_score_value")
    return numerator, denominator


def _formal(term_input: ScoringTermInput) -> bool:
    term = term_input.term
    return (
        term.status is TermStatus.ACTIVE
        and term.approved_at is not None
        and term.approved_by is not None
    )


def _validate_context(
    context: ScoringContext, category_id: str
) -> dict[str, tuple[Decimal, Decimal]]:
    if context.statistics_set.manifest_hash is None or not context.statistics_set.manifest_hash:
        raise DomainError("published_statistics_not_found")
    values: dict[str, tuple[Decimal, Decimal]] = {}
    for term_input in context.terms:
        if term_input.four_week_documents < 0:
            raise DomainError("invalid_score_value")
        values[term_input.term.id] = _category_values(term_input.category_evidence, category_id)
        support_seen: dict[str, str] = {}
        for support in term_input.support_cases:
            previous = support_seen.get(support.case_id)
            if previous is not None and previous != support.text:
                raise DomainError("invalid_score_value")
            support_seen[support.case_id] = support.text
    return values


def _validate_config(config: ScoringConfig) -> None:
    expected = ScoringConfig()
    if config != expected:
        raise DomainError("invalid_scoring_config")
    weights = (
        config.category_weight,
        config.heat_weight,
        config.relevance_weight,
        config.keyword_weight,
        config.ngram_weight,
    )
    if not config.config_version or any(not math.isfinite(value) for value in weights):
        raise DomainError("invalid_scoring_config")
    if sum((Decimal(str(value)) for value in weights[:3]), _DECIMAL_ZERO) != _DECIMAL_ONE:
        raise DomainError("invalid_scoring_config")


def _window(now: datetime, config: ScoringConfig) -> tuple[datetime, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise DomainError("invalid_score_value")
    utc_now = now.astimezone(UTC)
    end = (utc_now - timedelta(days=utc_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return end - timedelta(weeks=config.hot_window_weeks), end


def _input_hash(
    request: ScoringRequest,
    config: ScoringConfig,
    statistics_set: StatisticsSet,
    terms: tuple[ScoringTermInput, ...],
) -> str:
    term_payloads: list[dict[str, Any]] = []
    for term_input in sorted(terms, key=lambda item: _utf8(item.term.id)):
        aliases = sorted(term_input.aliases, key=lambda value: _utf8(_normalize_text(value)))
        category_evidence = [
            {
                "case_id": item.case_id,
                "analysis_id": item.analysis_id,
                "category_id": item.category_id,
                "category_confidence": _fixed(item.category_confidence),
                "term_confidence": _fixed(item.term_confidence),
            }
            for item in sorted(
                term_input.category_evidence,
                key=lambda value: (
                    _utf8(value.case_id),
                    _utf8(value.analysis_id),
                    _utf8(value.category_id),
                ),
            )
        ]
        support_cases = [
            {"case_id": item.case_id, "text": item.text}
            for item in sorted(term_input.support_cases, key=lambda value: _utf8(value.case_id))
        ]
        term_payloads.append(
            {
                "term_id": term_input.term.id,
                "canonical_name": term_input.term.canonical_name,
                "normalized_name": term_input.term.normalized_name,
                "cluster_id": term_input.term.cluster_id,
                "aliases": aliases,
                "four_week_documents": term_input.four_week_documents,
                "category_evidence": category_evidence,
                "support_cases": support_cases,
            }
        )
    payload = {
        "schema_version": "scoring-input-v1",
        "session_id": request.session_id,
        "category_id": request.category_id,
        "content": request.content,
        "config": asdict(config),
        "statistics_set": {
            "id": statistics_set.id,
            "window_start": _iso_utc(statistics_set.window_start),
            "window_end": _iso_utc(statistics_set.window_end),
            "stats_revision": statistics_set.stats_revision,
            "eligibility_revision": statistics_set.eligibility_revision,
            "manifest_hash": statistics_set.manifest_hash,
        },
        "terms": term_payloads,
    }
    try:
        return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    except (TypeError, ValueError) as error:
        raise DomainError("scoring_persistence_failed") from error


def _relevance(
    term_input: ScoringTermInput, content: str, config: ScoringConfig
) -> tuple[
    Decimal, tuple[str, ...], tuple[str, ...], Decimal, Decimal, tuple[SupportCaseEvidence, ...]
]:
    normalized_content = _normalize_text(content)
    keywords = tuple(
        sorted(
            {
                normalized
                for raw in (term_input.term.canonical_name, *term_input.aliases)
                if (normalized := _normalize_text(raw))
            },
            key=_utf8,
        )
    )
    matched = tuple(keyword for keyword in keywords if keyword in normalized_content)
    hit_rate = Decimal(len(matched)) / Decimal(len(keywords)) if keywords else _DECIMAL_ZERO
    content_trigrams = _trigrams(normalized_content, config.character_ngram_n)
    by_case: dict[str, str] = {}
    for case in term_input.support_cases:
        by_case.setdefault(case.case_id, case.text)
    scored_cases: list[tuple[Decimal, SupportCaseEvidence]] = []
    for case_id, text_value in by_case.items():
        case_trigrams = _trigrams(_normalize_text(text_value), config.character_ngram_n)
        intersection = len(content_trigrams & case_trigrams)
        union = len(content_trigrams | case_trigrams)
        similarity = Decimal(intersection) / Decimal(union) if union else _DECIMAL_ZERO
        scored_cases.append(
            (
                similarity,
                SupportCaseEvidence(
                    case_id=case_id,
                    intersection_count=intersection,
                    union_count=union,
                    similarity=float(_quantize(similarity, config)),
                    case_text_hash=sha256(text_value.encode("utf-8")).hexdigest(),
                ),
            )
        )
    scored_cases.sort(key=lambda pair: (-pair[0], _utf8(pair[1].case_id)))
    selected = tuple(item for _, item in scored_cases[: config.support_case_limit])
    average = (
        sum((value for value, _ in scored_cases[: config.support_case_limit]), _DECIMAL_ZERO)
        / Decimal(len(selected))
        if selected
        else _DECIMAL_ZERO
    )
    with localcontext() as context:
        context.prec = 28
        score = hit_rate * Decimal(str(config.keyword_weight)) + average * Decimal(
            str(config.ngram_weight)
        )
    _validate_score(score)
    return score, keywords, matched, hit_rate, average, selected


def _candidate_sort_key(candidate: _Candidate) -> tuple[Decimal, Decimal, Decimal, bytes]:
    return (
        -candidate.total_score,
        -candidate.relevance_score,
        -candidate.heat_score,
        _utf8(candidate.source.term.id),
    )


def _evidence(
    candidate: _Candidate, context: ScoringContext, config: ScoringConfig
) -> ScoringEvidence:
    manifest = context.statistics_set.manifest_hash
    if manifest is None:
        raise DomainError("published_statistics_not_found")
    return ScoringEvidence(
        schema_version="scoring-explanation-v1",
        config_version=config.config_version,
        statistics_set_id=context.statistics_set.id,
        statistics_manifest_hash=manifest,
        category_numerator=float(candidate.category_numerator),
        category_denominator=float(candidate.category_denominator),
        term_four_week_documents=candidate.source.four_week_documents,
        category_max_four_week_documents=candidate.category_max_four_week_documents,
        keyword_count=len(candidate.keywords),
        matched_keywords=candidate.matched_keywords,
        keyword_hit_rate=float(_quantize(candidate.keyword_hit_rate, config)),
        character_ngram_n=config.character_ngram_n,
        character_ngram_similarity=float(_quantize(candidate.character_ngram_similarity, config)),
        support_cases=candidate.support_cases,
        rounding_decimal_places=config.score_decimal_places,
    )


def _explanation(
    item: ScoredTerm,
    candidate: _Candidate,
    cluster_key: str,
    config: ScoringConfig,
) -> str:
    evidence = item.evidence
    payload = {
        "schema_version": evidence.schema_version,
        "config_version": evidence.config_version,
        "statistics_set_id": evidence.statistics_set_id,
        "statistics_manifest_hash": evidence.statistics_manifest_hash,
        "category": {
            "numerator": evidence.category_numerator,
            "denominator": evidence.category_denominator,
            "score": item.category_score,
        },
        "heat": {
            "term_four_week_documents": evidence.term_four_week_documents,
            "category_max_four_week_documents": evidence.category_max_four_week_documents,
            "score": item.heat_score,
        },
        "relevance": {
            "normalization_version": config.text_normalization_version,
            "keywords": list(candidate.keywords),
            "matched_keywords": list(evidence.matched_keywords),
            "keyword_count": evidence.keyword_count,
            "keyword_hit_rate": evidence.keyword_hit_rate,
            "character_ngram_n": evidence.character_ngram_n,
            "support_case_limit": config.support_case_limit,
            "support_cases": [case.model_dump(mode="json") for case in evidence.support_cases],
            "character_ngram_similarity": evidence.character_ngram_similarity,
            "score": item.relevance_score,
        },
        "scores": {
            "category_score": item.category_score,
            "heat_score": item.heat_score,
            "relevance_score": item.relevance_score,
            "total_score": item.total_score,
            "rounding_decimal_places": config.score_decimal_places,
            "rounding_mode": "ROUND_HALF_EVEN",
        },
        "ranking": {
            "keys": ["total_score", "relevance_score", "heat_score", "term_id"],
            "directions": ["DESC", "DESC", "DESC", "ASC"],
            "rank": item.rank,
            "cluster_key": cluster_key,
        },
    }
    try:
        return _canonical_json(payload)
    except (TypeError, ValueError) as error:
        raise DomainError("scoring_persistence_failed") from error


class PsychologyScorer:
    """从冻结统计集计算、排序并持久化可复现的心理词评分。"""

    def __init__(
        self,
        repository: ScoringRepositoryPort,
        clock: ClockPort,
        config: ScoringConfig,
    ) -> None:
        """保存评分仓储、UTC时钟和版本化配置。"""
        self._repository = repository
        self._clock = clock
        self._config = config

    def score(self, request: ScoringRequest) -> ScoringResult:
        """按固定验证顺序评分，并以一次事务保存头和全部主词明细。"""
        _validate_config(self._config)
        if not request.content.strip():
            raise DomainError("empty_scoring_content")
        if not self._repository.session_is_usable(request.session_id):
            raise DomainError("session_not_found")
        if not self._repository.category_is_active(request.category_id):
            raise DomainError("content_category_not_found")
        window_start, window_end = _window(self._clock.now(), self._config)
        statistics_set = self._repository.get_published_statistics_set(window_start, window_end)
        # 空统计集或全部案例被排除时，凑出的 0 分 Top-3 无法为共创提供案例证据。
        if (
            statistics_set is None
            or not statistics_set.manifest_hash
            or not any(case.eligible for case in statistics_set.cases)
        ):
            raise DomainError("published_statistics_not_found")
        context = self._repository.load_scoring_context(statistics_set.id, request.category_id)
        formal_terms = tuple(term for term in context.terms if _formal(term))
        category_values = _validate_context(
            context.model_copy(update={"terms": formal_terms}), request.category_id
        )
        input_hash = _input_hash(request, self._config, statistics_set, formal_terms)
        existing = self._repository.get_scoring_result(request.run_id)
        if existing is not None:
            if existing.input_hash != input_hash:
                raise DomainError("scoring_run_conflict")
            return existing

        eligible_documents = [
            term.four_week_documents
            for term in formal_terms
            if term.term.cluster_id is not None and category_values[term.term.id][0] > _DECIMAL_ZERO
        ]
        maximum_documents = max(eligible_documents, default=0)
        candidates: list[_Candidate] = []
        for term_input in formal_terms:
            numerator, denominator = category_values[term_input.term.id]
            category_raw = numerator / denominator if denominator else _DECIMAL_ZERO
            category_score = _quantize(category_raw, self._config)
            heat_score = Decimal(
                str(
                    _heat_score(
                        term_input.four_week_documents,
                        maximum_documents,
                        self._config,
                    )
                    if term_input.term.cluster_id is not None and numerator > _DECIMAL_ZERO
                    else 0.0
                )
            )
            relevance = _relevance(term_input, request.content, self._config)
            relevance_score = _quantize(relevance[0], self._config)
            total_score = Decimal(
                str(
                    _weighted_total(
                        float(category_score),
                        float(heat_score),
                        float(relevance_score),
                        self._config,
                    )
                )
            )
            candidates.append(
                _Candidate(
                    source=term_input,
                    category_numerator=numerator,
                    category_denominator=denominator,
                    category_score=category_score,
                    heat_score=heat_score,
                    relevance_score=relevance_score,
                    total_score=total_score,
                    keywords=relevance[1],
                    matched_keywords=relevance[2],
                    keyword_hit_rate=relevance[3],
                    character_ngram_similarity=relevance[4],
                    support_cases=relevance[5],
                    category_max_four_week_documents=maximum_documents,
                )
            )

        # 为什么：先以最终落库值选簇主词，才能避免同簇输入顺序改变Top-3。
        candidates.sort(key=_candidate_sort_key)
        selected: dict[str, _Candidate] = {}
        for candidate in candidates:
            cluster_key = candidate.source.term.cluster_id or f"term:{candidate.source.term.id}"
            selected.setdefault(cluster_key, candidate)
        ranked = sorted(selected.values(), key=_candidate_sort_key)

        scored: list[ScoredTerm] = []
        creates: list[ScoringItemCreate] = []
        for rank, candidate in enumerate(ranked, start=1):
            item = ScoredTerm(
                term_id=candidate.source.term.id,
                canonical_name=candidate.source.term.canonical_name,
                category_score=float(candidate.category_score),
                heat_score=float(candidate.heat_score),
                relevance_score=float(candidate.relevance_score),
                total_score=float(candidate.total_score),
                rank=rank,
                evidence=_evidence(candidate, context, self._config),
            )
            cluster_key = candidate.source.term.cluster_id or f"term:{item.term_id}"
            scored.append(item)
            creates.append(
                ScoringItemCreate(
                    run_id=request.run_id,
                    term_id=item.term_id,
                    category_score=item.category_score,
                    heat_score=item.heat_score,
                    relevance_score=item.relevance_score,
                    total_score=item.total_score,
                    rank=item.rank,
                    explanation_json=_explanation(item, candidate, cluster_key, self._config),
                )
            )
        created_at = self._clock.now().astimezone(UTC)
        top_items = tuple(scored[: self._config.top_n])
        result = ScoringResult(
            run_id=request.run_id,
            session_id=request.session_id,
            input_hash=input_hash,
            category_id=request.category_id,
            config_version=self._config.config_version,
            statistics_set_id=statistics_set.id,
            requested_count=self._config.top_n,
            returned_count=len(top_items),
            is_shortage=len(top_items) < self._config.top_n,
            all_items=tuple(scored),
            top_items=top_items,
            created_at=created_at,
        )
        run = ScoringRunCreate(
            id=request.run_id,
            session_id=request.session_id,
            input_hash=input_hash,
            category_id=request.category_id,
            config_version=self._config.config_version,
            statistics_set_id=statistics_set.id,
            created_at=created_at,
        )
        try:
            self._repository.save_scoring_run(run, tuple(creates))
        except DomainError:
            raise
        except Exception as error:
            raise DomainError("scoring_persistence_failed") from error
        return result
