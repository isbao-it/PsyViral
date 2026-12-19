"""单次调度验收命令入口。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from app.core.config import Settings
from app.domain.entities import DomainError

_SWEEP_LIMIT = 20  # 与 poll_due_jobs 每轮默认上限相同，防止单次触发运行时间失控。


class _SchedulerParser(argparse.ArgumentParser):
    """允许单独 sweep，同时要求其它调用显式选择执行模式。"""

    def parse_args(
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        parsed = super().parse_args(args, namespace)
        if not parsed.sweep and not parsed.enqueue_today and parsed.job_id is None:
            self.error("必须指定 --enqueue-today、--job-id 或 --sweep")
        return parsed


def build_parser() -> argparse.ArgumentParser:
    """创建要求显式指定受理今日任务或指定任务ID的参数解析器。"""
    parser = _SchedulerParser(prog="python -m app.devtools.run_scheduler_once")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--enqueue-today", action="store_true")
    mode.add_argument("--job-id")
    parser.add_argument(
        "--sweep", action="store_true", help="先接手最多20个到期采集任务，再执行所选模式"
    )
    parser.add_argument(
        "--source",
        choices=("popular", "weekly", "keyword"),
        help="单次真跑指定来源；省略时保留 AUTO 日任务",
    )
    parser.add_argument(
        "--keyword", action="append", metavar="词", help="仅 source=keyword 可重复指定搜索词"
    )
    return parser


def run_once(
    settings: Settings,
    *,
    enqueue_today: bool = False,
    job_id: str | None = None,
    lease_token: datetime | None = None,
    source: str | None = None,
    keywords: Sequence[str] = (),
    sweep: bool = False,
) -> dict[str, object]:
    """复用手动采集装配，在显式任务上领租并运行；返回任务终态摘要。"""
    from app.adapters.asr import FasterWhisperAsrAdapter
    from app.adapters.bilibili_http import BilibiliHttpAdapter
    from app.agents.collection import CollectBilibiliLinkCommand, collect_bilibili_link
    from app.application.pipelines import execute_daily_collection, execute_linear_pipeline
    from app.db.session import create_db_engine, create_session_factory
    from app.devtools.collect_by_keyword import _SystemClock, _upgrade_database
    from app.domain.entities import (
        AnalyzeCaseCommand,
        CaseAnalysisInput,
        CaseAnalysisResult,
        JobState,
        JobStepResult,
        PipelineStep,
        StructuredCaseAnalysis,
    )
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import AnalysisRepository, CaseDuplicateQuery, CaseRepository
    from app.repositories.jobs import JobRepository
    from app.scheduler.main import DAILY_KEYWORDS, enqueue_daily_if_enabled

    sweep_result = {"swept": 0, "succeeded": 0, "failed": 0, "skipped": 0}
    if sweep and settings.bilibili_http_enabled and settings.bilibili_daily_enabled:
        # 双开关关闭时在数据库及 HTTP 装配前跳过 sweep，保持 fail-closed。
        sweep_secret = settings.bilibili_author_hmac_secret
        try:
            if sweep_secret is None or len(sweep_secret.get_secret_value().encode("utf-8")) < 32:
                raise DomainError("invalid_collection_config")
            sweep_result = _sweep_due_jobs(settings)
        except DomainError as error:
            print(f"sweep failed: {error.code}", file=sys.stderr)
            sweep_result["failed"] = 1
        except Exception:
            print("sweep failed: internal_error", file=sys.stderr)
            sweep_result["failed"] = 1
    if sweep and not enqueue_today and job_id is None:
        return {**sweep_result, "sweep_limit": _SWEEP_LIMIT}

    if not settings.bilibili_http_enabled or not settings.bilibili_daily_enabled:
        raise DomainError("invalid_collection_config")
    secret = settings.bilibili_author_hmac_secret
    if secret is None or len(secret.get_secret_value().encode("utf-8")) < 32:
        raise DomainError("invalid_collection_config")
    data_path = Path(settings.data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{(data_path / 'cases.sqlite3').as_posix()}"
    _upgrade_database(database_url)
    engine = create_db_engine(database_url)
    try:
        factory = create_session_factory(engine)
        clock = _SystemClock()
        api = ApiReadRepository(factory)
        jobs = JobRepository(factory, clock)
        cases = CaseRepository(factory, clock)
        asr = FasterWhisperAsrAdapter(settings) if settings.bilibili_asr_enabled else None
        crawler = BilibiliHttpAdapter(settings, asr=asr)
        reused_daily = False
        if enqueue_today:

            def accept_daily(payload: object, key: str) -> object:
                """保存稳定受理载荷，同日重放复用原父任务。"""
                nonlocal reused_daily
                payload = dict(payload)
                if source is not None:
                    payload["sources"] = (source,)
                    payload["keywords"] = tuple(keywords) if source == "keyword" else ()
                    suffix = (
                        hashlib.sha256("\0".join(keywords).encode()).hexdigest()[:12]
                        if source == "keyword"
                        else "all"
                    )
                    key = f"{key}:{source}:{suffix}"
                accepted, reused_daily = api.accept_job(
                    job_type="DAILY_COLLECTION",
                    step_name="COLLECT",
                    idempotency_key=key,
                    payload_hash=hashlib.sha256(
                        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest(),
                    payload=payload,
                    scheduled_for=clock.now(),
                )
                return accepted

            accepted = enqueue_daily_if_enabled(
                clock.now(), settings=settings, accept_daily=accept_daily
            )
            if accepted is None:
                raise DomainError("invalid_collection_config")
            job_id = str(accepted["job_id"])
        if job_id is None:
            raise DomainError("invalid_collection_config")
        header = api.get_job(job_id)
        if header is None or header["job_type"] not in {"DAILY_COLLECTION", "COLLECTION"}:
            raise DomainError("invalid_collection_config")
        if reused_daily:
            result = {"job_id": job_id, "state": header["state"]}
            if sweep:
                result.update(sweep_result, sweep_limit=_SWEEP_LIMIT)
            return result
        if header["job_type"] == "DAILY_COLLECTION" and not enqueue_today:
            saved = jobs.read_step_checkpoint(job_id, "COLLECT") or {}
            payload = saved.get("api_payload") or {}
            sources = payload.get("sources", ())
            # 指定任务重入须复用受理时冻结的来源，避免手动榜单任务误跑默认关键词。
            if len(sources) == 1:
                source = sources[0]
                keywords = tuple(payload.get("keywords", ())) if source == "keyword" else ()
        now = clock.now()
        lease_until = now + timedelta(seconds=settings.scheduler_lease_seconds)
        if lease_token is None:
            lease_attempt_limit = settings.scheduler_max_attempts
            if header["job_type"] == "DAILY_COLLECTION":
                saved = jobs.read_step_checkpoint(job_id, "COLLECT") or {}
                # 父任务为每个候选排队；领租总量须容纳各 BVID 独立的重试预算。
                lease_attempt_limit = max(
                    lease_attempt_limit,
                    1 + len(saved.get("candidates", ())) * (lease_attempt_limit - 1),
                )
            claim = (
                jobs.resume_due_retry(job_id, now, lease_until, lease_attempt_limit)
                if header["state"] == "FAILED"
                else jobs.acquire_due_lease(job_id, now, lease_until, lease_attempt_limit)
            )
            if claim is None or claim.lease_until is None:
                raise DomainError("lease_conflict")
            lease_token = claim.lease_until
            attempt = claim.attempt
        else:
            attempt = int(header["attempt"])

        analysis_llm = None

        def analyze_step(
            target_job_id: str, step: PipelineStep, target_lease_token: datetime
        ) -> None:
            """复用08生成与保存；保存及失败记账必须受执行该子链的原租约约束。"""
            from app.agents.analysis import PsychologyAnalysisAgent

            nonlocal analysis_llm
            if step is not PipelineStep.ANALYZE:
                return
            checkpoint = jobs.read_step_checkpoint(target_job_id, "COLLECT") or {}
            case_id = checkpoint.get("case_id")
            if not case_id:
                payload = checkpoint.get("api_payload") or {}
                key = str(payload.get("url", ""))
                bvid = key.rstrip("/").split("/")[-1]
                if not bvid.startswith("BV1"):
                    raise DomainError("invalid_collection_config")
                candidates = cases.find_duplicate_candidates(
                    CaseDuplicateQuery(
                        platform="bilibili",
                        external_id=bvid,
                        canonical_url=f"https://www.bilibili.com/video/{bvid}",
                    )
                )
                case_id = candidates[0].id if candidates else None
            if not case_id:
                raise DomainError("not_found")
            case = api.get_case(str(case_id), include_hidden=True)
            if case is None:
                raise DomainError("not_found")
            revision = int(case["revision"])
            if case.get("current_analysis_id") and not case.get("analysis_stale"):
                return
            if analysis_llm is None:
                from app.adapters.openai_compatible_llm import OpenAICompatibleLLM
                from app.main import _AuditedOpenAICompatibleLLM, _RecordingDevLLMStub

                if settings.llm_provider == "openai_compatible":
                    llm = _AuditedOpenAICompatibleLLM(
                        OpenAICompatibleLLM(settings), factory, clock, settings
                    )
                elif settings.llm_provider == "dev_stub":
                    from app.adapters.dev_llm_stub import DevLLMStub

                    llm = _RecordingDevLLMStub(DevLLMStub(), factory, clock)
                else:
                    raise DomainError("invalid_collection_config")
                analysis_llm = llm
            repository = AnalysisRepository(factory)
            save_analysis = repository.save_case_analysis

            def save_if_leased(
                command: AnalyzeCaseCommand,
                analysis_input: CaseAnalysisInput,
                analysis: StructuredCaseAnalysis,
                input_hash: str,
                scope_key: str,
                created_at: datetime,
            ) -> CaseAnalysisResult:
                """生成后才进入短写事务；租约失效则回滚分析、指针和步骤写入。"""
                # 为什么复用并临时绑定本次 run_once 的工厂：08 仓储自行提交 Session，
                # 必须让它与租约条件写共享外层 Connection 事务，消除先查后写的竞态。
                # 此闭包只在 LLM 返回后调用，外部生成期间没有写事务或数据库锁。
                with engine.begin() as connection:
                    factory.configure(bind=connection)
                    try:
                        leased_step = JobStepResult(
                            job_id=target_job_id, step=step, state=JobState.RUNNING
                        )
                        if (
                            jobs.record_step_result_if_leased(
                                leased_step, target_lease_token, clock.now()
                            )
                            is None
                        ):
                            raise DomainError("lease_conflict")
                        result = save_analysis(
                            command, analysis_input, analysis, input_hash, scope_key, created_at
                        )
                        # 写锁阻止其它持有者换租；再次读钟拦截保存期间自然到期的租约。
                        if (
                            jobs.record_step_result_if_leased(
                                leased_step, target_lease_token, clock.now()
                            )
                            is None
                        ):
                            raise DomainError("lease_conflict")
                        return result
                    finally:
                        factory.configure(bind=engine)

            # 仅装配本次调用的仓储实例，不改08类、全局方法或分析算法。
            repository.save_case_analysis = save_if_leased
            analysis_agent = PsychologyAnalysisAgent(repository, analysis_llm, clock)
            analysis_key = f"collection-{target_job_id}"
            scope_key = f"case-analysis:{case_id}:r{revision}:{analysis_key}"
            accepted, _ = api.accept_job(
                job_type="CASE_ANALYSIS",
                step_name="ANALYZE",
                idempotency_key=scope_key,
                payload_hash=hashlib.sha256(
                    f"{case_id}:{revision}:{analysis_key}".encode()
                ).hexdigest(),
                scheduled_for=clock.now(),
                payload={"case_id": str(case_id), "expected_revision": revision},
            )
            analysis_job_id = str(accepted["job_id"])
            try:
                result = analysis_agent.analyze(
                    AnalyzeCaseCommand(
                        case_id=str(case_id),
                        expected_revision=revision,
                        job_id=analysis_job_id,
                        idempotency_key=analysis_key,
                    )
                )
            except DomainError as error:
                if error.code == "lease_conflict":
                    raise
                # 失败记账也不能绕过采集租约；所有内部 Session 提交均由外层事务收口。
                with engine.begin() as connection:
                    factory.configure(bind=connection)
                    try:
                        if (
                            jobs.record_step_result_if_leased(
                                JobStepResult(
                                    job_id=target_job_id, step=step, state=JobState.RUNNING
                                ),
                                target_lease_token,
                                clock.now(),
                            )
                            is None
                        ):
                            raise DomainError("lease_conflict") from error
                        jobs.finish(analysis_job_id, JobState.FAILED, error.code, "案例分析失败")
                    finally:
                        factory.configure(bind=engine)
                raise
            if (
                result.source_case_revision != revision
                or result.current_analysis_id != result.analysis_id
                or result.analysis_stale
            ):
                raise DomainError("revision_conflict")

        if header["job_type"] == "DAILY_COLLECTION":
            execute_daily_collection(
                job_id,
                jobs=jobs,
                api=api,
                cases=cases,
                crawler=crawler,
                clock=clock,
                lease_token=lease_token,
                now=now,
                max_attempts=settings.scheduler_max_attempts,
                attempt=attempt,
                daily_limit=settings.bilibili_daily_video_limit,
                batch_max_minutes=settings.bilibili_batch_max_minutes,
                lease_seconds=settings.scheduler_lease_seconds,
                keywords=keywords if source == "keyword" else (() if source else DAILY_KEYWORDS),
                source=source,
                propagate_failure=True,
                analysis_handler=analyze_step,
            )
        else:

            def step_handler(target_job_id: str, step: PipelineStep) -> None:
                """在收集作业的COLLECT步采集，其余步由既有链继续推进。"""
                if step is PipelineStep.COLLECT:
                    payload = jobs.read_step_checkpoint(target_job_id, "COLLECT") or {}
                    source_url = str((payload.get("api_payload") or {}).get("url", ""))
                    bvid = source_url.rstrip("/").split("/")[-1]
                    if not bvid.startswith("BV1"):
                        raise DomainError("invalid_collection_config")
                    result = collect_bilibili_link(
                        CollectBilibiliLinkCommand(
                            url=bvid, comment_limit=20, job_id=target_job_id
                        ),
                        api=api,
                        jobs=jobs,
                        cases=cases,
                        crawler=crawler,
                        clock=clock,
                        daily_limit=settings.bilibili_daily_video_limit,
                        lease_token=lease_token,
                    )
                    if (
                        result["duplicate"]
                        and jobs.record_step_result_if_leased(
                            JobStepResult(
                                job_id=target_job_id,
                                step=PipelineStep.COLLECT,
                                state=JobState.SUCCESS,
                                checkpoint={"case_id": result["case_id"]},
                            ),
                            lease_token,
                            clock.now(),
                        )
                        is None
                    ):
                        raise DomainError("lease_conflict")
                elif step is PipelineStep.ANALYZE:
                    analyze_step(target_job_id, step, lease_token)

            completed = execute_linear_pipeline(
                job_id,
                "COLLECTION",
                jobs=jobs,
                handler=step_handler,
                clock=clock,
                lease_token=lease_token,
                now=now,
                attempt=attempt,
                max_attempts=settings.scheduler_max_attempts,
            )
            if completed is None:
                raise DomainError("lease_conflict")
            if completed.state is JobState.FAILED:
                failed_header = api.get_job(job_id)
                error = (failed_header or {}).get("error") or {}
                raise DomainError(str(error.get("code") or "internal_error"))
        final_header = api.get_job(job_id)
        if final_header is None:
            raise DomainError("internal_error")
        result = {"job_id": job_id, "state": final_header["state"]}
        if sweep:
            result.update(sweep_result, sweep_limit=_SWEEP_LIMIT)
        return result
    finally:
        engine.dispose()


def _sweep_due_jobs(settings: Settings) -> dict[str, int]:
    """最多接手一轮到期任务，逐条隔离失败并返回处理计数。"""
    from app.db.session import create_db_engine, create_session_factory
    from app.devtools.collect_by_keyword import _SystemClock, _upgrade_database
    from app.domain.entities import JobState
    from app.repositories.api import ApiReadRepository
    from app.repositories.jobs import JobRepository

    data_path = Path(settings.data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{(data_path / 'cases.sqlite3').as_posix()}"
    _upgrade_database(database_url)
    engine = create_db_engine(database_url)
    try:
        clock = _SystemClock()
        factory = create_session_factory(engine)
        jobs = JobRepository(factory, clock)
        api = ApiReadRepository(factory)
        now = clock.now()
        result = {"swept": 0, "succeeded": 0, "failed": 0, "skipped": 0}
        # 明确限制为一轮20条，沿用 poll_due_jobs 默认批量上限，避免不可领任务造成空转。
        for job_id in jobs.scan_due_job_ids(now, _SWEEP_LIMIT):
            header = api.get_job(job_id)
            if header is None or header.get("job_type") not in {"DAILY_COLLECTION", "COLLECTION"}:
                result["skipped"] += 1
                continue
            lease_attempt_limit = settings.scheduler_max_attempts
            if header["job_type"] == "DAILY_COLLECTION":
                saved = jobs.read_step_checkpoint(job_id, "COLLECT") or {}
                lease_attempt_limit = max(
                    lease_attempt_limit,
                    1 + len(saved.get("candidates", ())) * (lease_attempt_limit - 1),
                )
            lease_until = now + timedelta(seconds=settings.scheduler_lease_seconds)
            try:
                claim = (
                    jobs.resume_due_retry(job_id, now, lease_until, lease_attempt_limit)
                    if header["state"] == "FAILED"
                    else jobs.acquire_due_lease(job_id, now, lease_until, lease_attempt_limit)
                )
            except Exception:
                result["failed"] += 1
                print("sweep claim failed: internal_error", file=sys.stderr)
                continue
            if claim is None or claim.lease_until is None:
                result["skipped"] += 1
                continue
            result["swept"] += 1
            # 使用既有 --job-id 执行路径恢复 checkpoint；领取已由上方完成，传入精确租约令牌。
            try:
                run_once(settings, job_id=job_id, lease_token=claim.lease_until)
            except DomainError as error:
                jobs.finish_if_leased(
                    job_id,
                    claim.lease_until,
                    now,
                    JobState.FAILED,
                    error.code,
                    None,
                    None,
                )
                result["failed"] += 1
                print(f"sweep job failed: {error.code}", file=sys.stderr)
                continue
            except Exception:
                retry_at = now + timedelta(seconds=min(30 * (2 ** max(claim.attempt - 1, 0)), 300))
                jobs.finish_if_leased(
                    job_id,
                    claim.lease_until,
                    now,
                    JobState.FAILED,
                    "internal_error",
                    None,
                    retry_at,
                )
                result["failed"] += 1
                print("sweep job failed: internal_error", file=sys.stderr)
                continue
            final_header = api.get_job(job_id)
            if final_header is not None and final_header.get("state") == "SUCCESS":
                result["succeeded"] += 1
            elif final_header is not None and final_header.get("state") == "FAILED":
                result["failed"] += 1
            else:
                result["skipped"] += 1
        print(json.dumps(result, separators=(",", ":")), file=sys.stderr)
        return result
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """显式受理今日或执行指定任务；错误仅输出稳定错误码。"""
    args = build_parser().parse_args(argv)
    try:
        if (
            (args.keyword and args.source != "keyword")
            or (args.source == "keyword" and not args.keyword)
            or (args.job_id and (args.source or args.keyword))
        ):
            raise DomainError("invalid_collection_config")
        result = run_once(
            Settings() if settings is None else settings,
            enqueue_today=args.enqueue_today,
            job_id=args.job_id,
            source=args.source,
            keywords=tuple(args.keyword or ()),
            sweep=args.sweep,
        )
    except ValidationError as error:
        for item in error.errors():
            embedded = item.get("ctx", {}).get("error")
            if isinstance(embedded, DomainError):
                print(embedded.code, file=sys.stderr)
                return 2
        print("internal_error", file=sys.stderr)
        return 2
    except DomainError as error:
        print(error.code, file=sys.stderr)
        return 2
    except Exception:
        print("internal_error", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 2 if result.get("failed", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
