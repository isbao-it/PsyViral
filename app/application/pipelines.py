"""线性采集任务编排与有限重试。"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TypeAlias

from app.domain.entities import DomainError, JobRun, JobState, JobStepResult, PipelineStep
from app.domain.ports import ClockPort, JobRepositoryPort

_STEP_CHAINS: dict[str, tuple[PipelineStep, ...]] = {
    "DAILY_COLLECTION": (PipelineStep.COLLECT,),
    "COLLECTION": (PipelineStep.COLLECT, PipelineStep.TRANSCRIPT, PipelineStep.ANALYZE),
}
_RETRYABLE_CODES = frozenset({"network_error", "sqlite_busy", "sqlite_locked", "http_429"})
StepHandler: TypeAlias = Callable[[str, PipelineStep], None]


def discover_daily_candidates(
    *, crawler: object, jobs: JobRepositoryPort, source: str | None = None
) -> tuple[list[str], int | None]:
    """合并热门和新一期已发布周榜，返回稳定去重的 BVID 与待入水位期号。"""
    popular, _no_more = (
        crawler.fetch_popular_bvids(page=1, page_size=20) if source != "weekly" else ((), True)
    )
    if source == "popular":
        return list(dict.fromkeys(popular)), None
    published = [number for number, status in crawler.list_weekly_issues() if status == 2]
    latest = max(published, default=None)
    watermark = jobs.max_ingested_weekly_issue_number()
    weekly_issue = latest if latest is not None and latest > (watermark or 0) else None
    weekly = crawler.fetch_weekly_issue_bvids(weekly_issue) if weekly_issue is not None else ()
    return list(dict.fromkeys([*popular, *weekly])), weekly_issue


def execute_daily_collection(
    job_id: str,
    *,
    jobs: JobRepositoryPort,
    api: object,
    cases: object,
    crawler: object,
    clock: object,
    lease_token: datetime,
    now: datetime,
    max_attempts: int,
    comment_limit: int = 0,
    daily_limit: int = 100,
    candidates: Sequence[tuple[str, str, str]] | None = None,
    keywords: Sequence[str] = (),
    max_videos_per_keyword: int = 3,
    batch_max_minutes: int = 60,
    lease_seconds: int = 300,
    attempt: int = 1,
    source: str | None = None,
    propagate_failure: bool = False,
    analysis_handler: Callable[[str, PipelineStep, datetime], None],
) -> Mapping[str, object] | None:
    """父任务协调榜单子作业与关键词批次，并写入可恢复的采集进度。"""
    from app.agents.collection import (
        CollectBilibiliLinkCommand,
        collect_bilibili_link,
        collect_keyword_batch,
    )

    checkpoint = jobs.read_step_checkpoint(job_id, "COLLECT") or {}
    if candidates is not None:
        items = list(dict.fromkeys(item[0] for item in candidates))
        weekly_issue = checkpoint.get("weekly_issue")
    elif "candidates" in checkpoint:
        items = list(checkpoint["candidates"])
        weekly_issue = checkpoint.get("weekly_issue")
    elif source == "keyword":
        items, weekly_issue = [], None
    else:
        items, weekly_issue = discover_daily_candidates(crawler=crawler, jobs=jobs, source=source)
    processed = list(checkpoint.get("processed", ()))
    retry_attempts = dict(checkpoint.get("retry_attempts", {}))
    counts = dict(checkpoint.get("counts", {}))
    for key in ("success", "skipped", "failed", "not_run_quota"):
        counts.setdefault(key, 0)
    if source is not None:
        checkpoint_source = source.upper()
    else:
        checkpoint_source = (
            "WEEKLY"
            if weekly_issue is not None
            else ("KEYWORD" if not items and keywords else "POPULAR")
        )
    checkpoint = {
        "source": checkpoint.get("source", checkpoint_source),
        "keyword": checkpoint.get("keyword"),
        "weekly_issue": weekly_issue,
        "candidates": items,
        "processed": processed,
        "counts": counts,
        "retry_attempts": retry_attempts,
        "api_payload_hash": checkpoint.get("api_payload_hash"),
        "api_payload": checkpoint.get("api_payload"),
    }
    if (
        jobs.record_step_result_if_leased(
            JobStepResult(
                job_id=job_id,
                step=PipelineStep.COLLECT,
                state=JobState.RUNNING,
                checkpoint=checkpoint,
            ),
            lease_token,
            clock.now(),
        )
        is None
    ):
        return None
    state = JobState.SUCCESS
    error_code = None
    deadline = monotonic() + batch_max_minutes * 60

    def run_candidate(bvid: str, candidate_attempt: int) -> dict[str, object]:
        """用子作业租约执行采集全链，分析步骤复用调用方闭包。"""
        nonlocal lease_token
        current_time = clock.now().astimezone(UTC)
        renewed = jobs.renew_lease(
            job_id,
            lease_token,
            current_time,
            current_time + timedelta(seconds=lease_seconds),
        )
        if renewed is None:
            raise DomainError("lease_conflict")
        lease_token = renewed
        child_key = f"daily:{job_id}:{bvid}"
        if candidate_attempt > 1:
            child_key += f":r{candidate_attempt}"
        accepted, _ = api.accept_job(
            job_type="COLLECTION",
            idempotency_key=child_key,
            payload_hash=hashlib.sha256(child_key.encode()).hexdigest(),
            scheduled_for=current_time,
            step_name="COLLECT",
        )
        child_id = str(accepted["job_id"])
        child_lease = jobs.acquire_due_lease(
            child_id,
            current_time,
            current_time + timedelta(seconds=lease_seconds),
            max_attempts,
        )
        if child_lease is None or child_lease.lease_until is None:
            raise DomainError("lease_conflict")
        collected: dict[str, object] = {}

        def child_handler(_job_id: str, step: PipelineStep) -> None:
            """把采集步骤交给原agent，只将ANALYZE转给调度闭包。"""
            if step is PipelineStep.COLLECT:
                result = collect_bilibili_link(
                    CollectBilibiliLinkCommand(
                        url=f"https://www.bilibili.com/video/{bvid}",
                        comment_limit=comment_limit,
                        job_id=child_id,
                    ),
                    api=api,
                    jobs=jobs,
                    cases=cases,
                    crawler=crawler,
                    clock=clock,
                    daily_limit=daily_limit,
                    lease_token=child_lease.lease_until,
                )
                collected.update(result)
                if (
                    result["duplicate"]
                    and jobs.record_step_result_if_leased(
                        JobStepResult(
                            job_id=child_id,
                            step=PipelineStep.COLLECT,
                            state=JobState.SUCCESS,
                            checkpoint={"case_id": result["case_id"]},
                        ),
                        child_lease.lease_until,
                        clock.now(),
                    )
                    is None
                ):
                    raise DomainError("lease_conflict")
            elif step is PipelineStep.ANALYZE:
                analysis_handler(child_id, step, child_lease.lease_until)

        completed = execute_linear_pipeline(
            child_id,
            "COLLECTION",
            jobs=jobs,
            handler=child_handler,
            clock=clock,
            lease_token=child_lease.lease_until,
            now=current_time,
            attempt=candidate_attempt,
            max_attempts=max_attempts,
        )
        if completed is None:
            raise DomainError("lease_conflict")
        child_header = api.get_job(child_id)
        if child_header is None or child_header["state"] != JobState.SUCCESS.value:
            error = (child_header or {}).get("error") or {}
            raise DomainError(str(error.get("code") or "internal_error"))
        collected.update(job_id=child_id, status=JobState.SUCCESS.value)
        return collected

    for index, bvid in enumerate(items):
        if bvid in processed:
            continue
        current = clock.now().astimezone(UTC)
        day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
        if (
            monotonic() >= deadline
            or cases.count_daily_collections("bilibili", day_start, day_start + timedelta(days=1))
            >= daily_limit
        ):
            counts["not_run_quota"] += sum(value not in processed for value in items[index:])
            break
        bvid_attempt = int(retry_attempts.get(bvid, 0)) + 1
        try:
            result = run_candidate(bvid, bvid_attempt)
            counts["skipped" if result["duplicate"] else "success"] += 1
        except Exception as error:
            code = error.code if isinstance(error, DomainError) else _sqlite_error_code(error)
            if code == "daily_collection_limit_reached":
                counts["not_run_quota"] += sum(value not in processed for value in items[index:])
                break
            if is_retryable_error(code) and bvid_attempt < max_attempts:
                # 父任务退避后用新自然键重建子任务，避免复用旧子任务。
                retry_attempts[bvid] = bvid_attempt
                state, error_code = JobState.FAILED, code
            else:
                counts["failed"] += 1
                processed.append(bvid)
                # 永久错误（包括平台风控）必须终结父任务，否则 RUNNING 租约过期后会重领再请求。
                state, error_code = JobState.FAILED, code
        else:
            processed.append(bvid)
        checkpoint["processed"], checkpoint["counts"] = processed, counts
        renewed = jobs.renew_lease(
            job_id, lease_token, clock.now(), clock.now() + timedelta(seconds=lease_seconds)
        )
        if renewed is None:
            return None
        lease_token = renewed
        if (
            jobs.record_step_result_if_leased(
                JobStepResult(
                    job_id=job_id,
                    step=PipelineStep.COLLECT,
                    state=JobState.RUNNING,
                    checkpoint=checkpoint,
                ),
                lease_token,
                clock.now(),
            )
            is None
        ):
            return None
        if state is JobState.FAILED:
            break
    if state is JobState.SUCCESS and keywords and checkpoint["keyword"] is None:
        report = collect_keyword_batch(
            keywords=keywords,
            max_videos_per_keyword=max_videos_per_keyword,
            comment_limit=comment_limit,
            order="pubdate",
            daily_limit=daily_limit,
            batch_max_minutes=batch_max_minutes,
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
            monotonic_clock=monotonic,
            candidate_runner=lambda candidate: run_candidate(
                candidate, int(retry_attempts.get(candidate, 0)) + 1
            ),
        )
        for key, field in (
            ("success", "success_count"),
            ("skipped", "skipped_count"),
            ("failed", "failed_count"),
        ):
            counts[key] += int(report[field])
        counts["not_run_quota"] += sum(
            item["status"] == "NOT_RUN_QUOTA" for item in report["items"]
        )
        checkpoint["keyword"] = list(keywords)
        if report["stopped_reason"] == "action_required":
            state, error_code = JobState.FAILED, "bilibili_action_required"
        elif report["failed_count"]:
            failed_item = next(item for item in report["items"] if item["status"] == "FAILED")
            state, error_code = JobState.FAILED, str(failed_item["error_code"])
    checkpoint["counts"] = counts
    delay = (
        retry_delay_seconds(retry_attempts.get(bvid, attempt))
        if error_code is not None and is_retryable_error(error_code)
        else None
    )
    retry_at = clock.now() + timedelta(seconds=delay) if delay is not None else None
    if (
        jobs.record_step_result_if_leased(
            JobStepResult(
                job_id=job_id, step=PipelineStep.COLLECT, state=state, checkpoint=checkpoint
            ),
            lease_token,
            clock.now(),
        )
        is None
    ):
        return None
    finished = jobs.finish_if_leased(
        job_id, lease_token, clock.now(), state, error_code, error_code, retry_at
    )
    if propagate_failure and error_code is not None:
        raise DomainError(error_code)
    return finished


def retry_delay_seconds(attempt: int) -> int | None:
    """返回该次失败对应的退避秒数，超过三次后不再安排重试。"""
    return {1: 30, 2: 120}.get(attempt)


def is_retryable_error(error_code: str) -> bool:
    """判断稳定错误码是否属于短暂网络、HTTP服务端或SQLite锁错误。"""
    return error_code in _RETRYABLE_CODES or error_code.startswith("http_5")


def execute_linear_pipeline(
    job_id: str,
    job_type: str,
    *,
    jobs: JobRepositoryPort,
    handler: StepHandler,
    clock: ClockPort,
    lease_token: datetime,
    now: datetime,
    attempt: int,
    max_attempts: int,
) -> JobRun | None:
    """按固定步骤处理；每次提交用 clock 当前钟校验租约，失租返回 None。"""
    steps = _STEP_CHAINS.get(job_type)
    if steps is None:
        now = clock.now()
        return jobs.finish_if_leased(
            job_id,
            lease_token,
            now,
            JobState.FAILED,
            "invalid_collection_config",
            "unsupported job type",
            None,
        )
    next_step = jobs.next_step_after_last_success(job_id)
    start = steps.index(next_step) if next_step in steps else len(steps)
    if start == len(steps):
        now = clock.now()
        return jobs.finish_if_leased(job_id, lease_token, now, JobState.SUCCESS, None, None, None)
    try:
        for step in steps[start:]:
            cursor = jobs.next_step_after_last_success(job_id)
            if cursor is not step:
                if cursor not in steps or steps.index(cursor) > steps.index(step):
                    continue
                raise DomainError("invalid_collection_config")
            handler(job_id, step)
            cursor = jobs.next_step_after_last_success(job_id)
            if cursor is step:
                # handler 可能包含耗时的外部调用，入口时刻不能证明提交时仍持租约。
                now = clock.now()
                result = jobs.record_step_result_if_leased(
                    JobStepResult(job_id=job_id, step=step, state=JobState.SUCCESS),
                    lease_token,
                    now,
                )
                if result is None:
                    return None
        if PipelineStep.COLLECT not in steps:
            raise DomainError("invalid_collection_config")
        now = clock.now()
        return jobs.finish_if_leased(job_id, lease_token, now, JobState.SUCCESS, None, None, None)
    except Exception as error:
        code = error.code if isinstance(error, DomainError) else _sqlite_error_code(error)
        delay = (
            retry_delay_seconds(attempt)
            if is_retryable_error(code) and attempt < max_attempts
            else None
        )
        # 失败也属于条件提交；失租后不能用旧钟写 FAILED 或安排重试。
        now = clock.now()
        retry_at = now + timedelta(seconds=delay) if delay is not None else None
        return jobs.finish_if_leased(
            job_id, lease_token, now, JobState.FAILED, code, code, retry_at
        )


def _sqlite_error_code(error: Exception) -> str:
    """将SQLite锁异常收敛为稳定重试码，其余异常不暴露正文。"""
    if isinstance(error, sqlite3.OperationalError) and any(
        marker in str(error).lower() for marker in ("locked", "busy")
    ):
        return "sqlite_busy"
    return "internal_error"
