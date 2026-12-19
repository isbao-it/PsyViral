"""卡18同步手动采集应用命令。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from app.adapters.bilibili import (
    DAILY_VIDEO_CEILING,
    build_idempotency_key,
    canonical_url,
    normalize_keyword,
    normalize_video_ref,
    validate_limit,
)
from app.domain.entities import (
    CaseCreateCommand,
    CaseDuplicateQuery,
    DomainError,
    JobState,
    JobStepResult,
    PipelineStep,
)
from app.domain.ports import (
    ApiReadRepositoryPort,
    CaseRepositoryPort,
    ClockPort,
    CrawlerPort,
    JobRepositoryPort,
)

_TRANSCRIPT_ERRORS = {
    "invalid_subtitle_payload",
    "invalid_asr_payload",
    "asr_input_too_large",
    "asr_input_too_long",
    "asr_timeout",
    "asr_unavailable",
}


class CollectBilibiliLinkCommand(BaseModel):
    """携带一次B站手动采集请求；不把外部文本放入任务载荷。"""

    model_config = ConfigDict(frozen=True)

    url: str
    comment_limit: int
    job_id: str | None


def collect_bilibili_link(
    command: CollectBilibiliLinkCommand,
    *,
    api: ApiReadRepositoryPort,
    jobs: JobRepositoryPort,
    cases: CaseRepositoryPort,
    crawler: CrawlerPort,
    clock: ClockPort,
    daily_limit: int = 100,
    lease_token: datetime | None = None,
) -> dict[str, object]:
    """同步受理并保存一个视频及其采集证据，返回固定六字段安全结果。

    Args:
        command: 视频地址、评论上限和可选任务ID。
        api: 既有幂等任务受理仓储。
        jobs: 既有租约、步骤和任务收口仓储。
        cases: 原子保存案例及四类采集证据的仓储。
        crawler: 返回清洗后视频、评论和字幕的采集端口。
        clock: 提供UTC当前时间的时钟端口。
        daily_limit: 卡19批准的UTC日新增上限，旧单条入口沿用默认100。

    Returns:
        仅含任务ID、案例ID、重复标记、状态、字幕来源和评论数的结果。
    """
    if isinstance(command.comment_limit, bool) or not 0 <= command.comment_limit <= 100:
        raise DomainError("invalid_limit")
    limit = command.comment_limit
    validate_limit(daily_limit, ceiling=DAILY_VIDEO_CEILING)
    # 为什么：URL 需先取数拿已校验 ID（L1/L2/L3 在适配器内）再受理；裸 ID 短路不取数。
    video = crawler.fetch_video(command.url) if "://" in command.url else None
    external_id = video.external_id if video is not None else normalize_video_ref(command.url)
    # 为什么：已存在的自然键无需再次排队或取证，避免终态幂等任务被误判为租约冲突。
    candidates = cases.find_duplicate_candidates(
        CaseDuplicateQuery(
            platform="bilibili",
            external_id=external_id,
            canonical_url=canonical_url(external_id),
        )
    )
    # 为什么：查询已用平台、外部ID和规范链接锁定自然键，返回值是最小 VideoCase 投影。
    duplicate = candidates[0] if candidates else None
    if duplicate is not None:
        return {
            "job_id": None,
            "case_id": duplicate.id,
            "duplicate": True,
            "status": JobState.SUCCESS.value,
            "transcript_source": None,
            "comment_count": None,
        }
    _, idempotency_key = build_idempotency_key(external_id)
    scheduled_for = clock.now().astimezone(UTC)
    payload_hash = hashlib.sha256(f"{external_id}:{limit}".encode()).hexdigest()
    if lease_token is None:
        accepted, _ = api.accept_job(
            job_type="COLLECTION",
            step_name="COLLECT",
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            scheduled_for=scheduled_for,
        )
        job_id = command.job_id or str(accepted["job_id"])
        jobs.acquire_lease(job_id, scheduled_for + timedelta(minutes=5))
    else:
        if command.job_id is None:
            raise DomainError("invalid_collection_config")
        job_id = command.job_id
    active_step = PipelineStep.COLLECT
    try:
        if video is None:
            video = crawler.fetch_video(external_id)
        comments = tuple(crawler.fetch_comments(video.external_id))[:limit] if limit else ()
        transcript = video.transcript
        persist = cases.store_collection(
            CaseCreateCommand(
                id=str(uuid4()),
                platform=video.platform,
                external_id=video.external_id,
                canonical_url=video.canonical_url,
                title=video.title,
                author=video.author,
                description=video.description,
                transcript=transcript.text,
                transcript_source=transcript.source,
                collected_at=video.collected_at,
                published_at=video.published_at,
                views=video.views,
                likes=video.likes,
                content_hash=video.content_hash,
                raw_metadata_json=video.raw_metadata_json,
                retention=video.retention,
            ),
            video.tags,
            comments,
            transcript.segments,
            daily_window_start=scheduled_for.replace(hour=0, minute=0, second=0, microsecond=0),
            daily_window_end=scheduled_for.replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1),
            daily_limit=daily_limit,
        )
        collect_result = JobStepResult(
            job_id=job_id,
            step=PipelineStep.COLLECT,
            state=JobState.SUCCESS,
            checkpoint={"case_id": persist.case_id},
        )
        if lease_token is None:
            jobs.record_step_result(collect_result)
        elif jobs.record_step_result_if_leased(collect_result, lease_token, clock.now()) is None:
            raise DomainError("lease_conflict")
        if lease_token is None:
            active_step = PipelineStep.TRANSCRIPT
            transcript_result = JobStepResult(
                job_id=job_id, step=PipelineStep.TRANSCRIPT, state=JobState.SUCCESS
            )
            jobs.record_step_result(transcript_result)
            jobs.finish(job_id, JobState.SUCCESS, None, None)
        return {
            "job_id": job_id,
            "case_id": persist.case_id,
            "duplicate": persist.duplicate,
            "status": JobState.SUCCESS.value if lease_token is None else JobState.RUNNING.value,
            "transcript_source": transcript.source,
            "comment_count": len(comments),
        }
    except Exception as error:
        code = error.code if isinstance(error, DomainError) else "internal_error"
        step = PipelineStep.TRANSCRIPT if code in _TRANSCRIPT_ERRORS else active_step
        failed_result = JobStepResult(job_id=job_id, step=step, state=JobState.FAILED)
        if lease_token is None:
            jobs.record_step_result(failed_result)
            jobs.finish(job_id, JobState.FAILED, code, "采集任务失败")
        else:
            from app.application.pipelines import is_retryable_error, retry_delay_seconds

            jobs.record_step_result_if_leased(failed_result, lease_token, clock.now())
            delay = (
                retry_delay_seconds(int(api.get_job(job_id)["attempt"]))
                if is_retryable_error(code)
                else None
            )
            retry_at = clock.now() + timedelta(seconds=delay) if delay is not None else None
            jobs.finish_if_leased(
                job_id, lease_token, clock.now(), JobState.FAILED, code, "采集任务失败", retry_at
            )
        if isinstance(error, DomainError):
            raise
        raise DomainError(code) from error


def collect_keyword_batch(
    *,
    keywords: Sequence[str],
    max_videos_per_keyword: int,
    comment_limit: int,
    order: str,
    daily_limit: int,
    batch_max_minutes: int,
    api: ApiReadRepositoryPort,
    jobs: JobRepositoryPort,
    cases: CaseRepositoryPort,
    crawler: CrawlerPort,
    clock: ClockPort,
    monotonic_clock: Callable[[], float],
    candidate_bvids: Sequence[str] | None = None,
    progress_callback: Callable[[Mapping[str, object]], None] | None = None,
    candidate_runner: Callable[[str], dict[str, object]] | None = None,
) -> dict[str, object]:
    """把关键词搜索候选串行交给卡18 URL 链并输出脱敏批次报告。

    Args:
        keywords: 可重复输入的用户关键词，先 NFKC 规范并按首见去重。
        max_videos_per_keyword: 每词候选上限，不超过配置日额。
        comment_limit: 每视频评论上限，0 表示不取评论。
        order: 搜索排序值。
        daily_limit: UTC 日内新入库上限。
        batch_max_minutes: 单批运行时长上限。
        api: 既有任务受理仓储。
        jobs: 既有视频级任务账本仓储。
        cases: 自然键预查、计数和四表事务仓储。
        crawler: 搜索及卡18视频取数端口。
        clock: 生成 UTC 日窗的时钟。
        monotonic_clock: 单调时钟，控制本批时限。
        candidate_runner: 调度场景的带租约候选执行器；为空时沿用同步采集入口。

    Returns:
        仅含 ID、状态、数量、关键词和稳定码的批次报告。
    """
    validate_limit(daily_limit, ceiling=DAILY_VIDEO_CEILING)
    validate_limit(max_videos_per_keyword, ceiling=min(daily_limit, DAILY_VIDEO_CEILING))
    if (
        isinstance(comment_limit, bool)
        or not isinstance(comment_limit, int)
        or not 0 <= comment_limit <= 100
    ):
        raise DomainError("invalid_limit")
    if (
        isinstance(batch_max_minutes, bool)
        or not isinstance(batch_max_minutes, int)
        or not 1 <= batch_max_minutes <= 120
    ):
        raise DomainError("invalid_collection_config")
    if order not in {"pubdate", "click", "dm", "scores"}:
        raise DomainError("invalid_collection_config")
    normalized_keywords = list(dict.fromkeys(normalize_keyword(value) for value in keywords))
    if not normalized_keywords:
        raise DomainError("invalid_keyword")

    started = monotonic_clock()
    deadline = started + batch_max_minutes * 60
    now = clock.now().astimezone(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    used_before = cases.count_daily_collections("bilibili", day_start, day_end)
    occurrences: list[tuple[str, str]] = []
    matches: dict[str, list[str]] = {}
    keyword_errors: list[dict[str, str]] = []
    reason = "completed"
    for keyword in normalized_keywords:
        if monotonic_clock() >= deadline:
            reason = "time_limit_reached"
            break
        try:
            candidates = (
                tuple(candidate_bvids)
                if candidate_bvids is not None
                else crawler.search_by_keyword(keyword, max_videos_per_keyword, order=order)
            )
        except DomainError as error:
            keyword_errors.append({"keyword": keyword, "error_code": error.code})
            if error.code == "bilibili_action_required":
                reason = "action_required"
                break
            continue
        except Exception:
            keyword_errors.append({"keyword": keyword, "error_code": "internal_error"})
            continue
        for bvid in candidates[:max_videos_per_keyword]:
            # 为什么：端口只承诺已校验ID；批内仍按首见构造唯一URL，后续命中保留在报告中。
            external_id = normalize_video_ref(bvid)
            if not external_id.startswith("BV"):
                raise DomainError("invalid_external_content")
            occurrences.append((external_id, keyword))
            matched = matches.setdefault(external_id, [])
            if keyword not in matched:
                matched.append(keyword)

    items: list[dict[str, object]] = []
    handled: dict[str, str | None] = {}
    success = skipped = failed = 0
    for bvid, _keyword in occurrences:
        if reason == "action_required":
            break
        item: dict[str, object] = {
            "external_id": bvid,
            "status": None,
            "job_id": None,
            "case_id": None,
            "error_code": None,
            "matched_keywords": matches[bvid],
        }
        if bvid in handled:
            item.update(status="SKIPPED_DUPLICATE", case_id=handled[bvid])
            skipped += 1
        elif monotonic_clock() >= deadline:
            reason = "time_limit_reached"
            break
        else:
            duplicate = cases.find_duplicate_candidates(
                CaseDuplicateQuery(
                    platform="bilibili", external_id=bvid, canonical_url=canonical_url(bvid)
                )
            )
            if duplicate and candidate_runner is None:
                item.update(status="SKIPPED_DUPLICATE", case_id=duplicate[0].id)
                handled[bvid] = duplicate[0].id
                skipped += 1
            elif cases.count_daily_collections("bilibili", day_start, day_end) >= daily_limit:
                reason = "quota_exhausted"
                item.update(status="NOT_RUN_QUOTA")
                handled[bvid] = None
            else:
                try:
                    result = (
                        candidate_runner(bvid)
                        if candidate_runner is not None
                        else collect_bilibili_link(
                            CollectBilibiliLinkCommand(
                                url=canonical_url(bvid),
                                comment_limit=comment_limit,
                                job_id=None,
                            ),
                            api=api,
                            jobs=jobs,
                            cases=cases,
                            crawler=crawler,
                            clock=clock,
                            daily_limit=daily_limit,
                        )
                    )
                    item.update(
                        status="SKIPPED_DUPLICATE" if result["duplicate"] else "SUCCESS",
                        job_id=result["job_id"],
                        case_id=result["case_id"],
                    )
                    handled[bvid] = str(result["case_id"])
                    if result["duplicate"]:
                        skipped += 1
                    else:
                        success += 1
                except DomainError as error:
                    if error.code == "daily_collection_limit_reached":
                        reason = "quota_exhausted"
                        item.update(status="NOT_RUN_QUOTA", error_code=error.code)
                    else:
                        item.update(status="FAILED", error_code=error.code)
                        failed += 1
                        if error.code == "bilibili_action_required":
                            reason = "action_required"
                    handled[bvid] = None
                except Exception:
                    item.update(status="FAILED", error_code="internal_error")
                    failed += 1
                    handled[bvid] = None
        items.append(item)
        if progress_callback is not None:
            progress_callback({"external_id": bvid, "status": item["status"]})
    if reason == "quota_exhausted":
        for bvid, _keyword in occurrences[len(items) :]:
            items.append(
                {
                    "external_id": bvid,
                    "status": "NOT_RUN_QUOTA",
                    "job_id": None,
                    "case_id": None,
                    "error_code": None,
                    "matched_keywords": matches[bvid],
                }
            )
    used_after = cases.count_daily_collections("bilibili", day_start, day_end)
    return {
        "batch_id": str(uuid4()),
        "batch_status": "PARTIAL" if failed or keyword_errors else "SUCCESS",
        "keywords": normalized_keywords,
        "max_videos_per_keyword": max_videos_per_keyword,
        "candidate_count": len(occurrences),
        "unique_candidate_count": len(matches),
        "success_count": success,
        "skipped_count": skipped,
        "failed_count": failed,
        "quota": {
            "daily_limit": daily_limit,
            "used_before": used_before,
            "used_after": used_after,
            "remaining": max(0, daily_limit - used_after),
        },
        "items": items,
        "keyword_errors": keyword_errors,
        "stopped_reason": reason,
    }
