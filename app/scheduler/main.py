"""独立每日调度及到期任务轮询入口。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import Settings
from app.domain.ports import ApiReadRepositoryPort, JobRepositoryPort

SHANGHAI = ZoneInfo("Asia/Shanghai")
DAILY_KEYWORDS = ("原生家庭", "反内耗", "情绪价值", "心理学")
DAILY_MAX_VIDEOS_PER_KEYWORD = 3


def daily_idempotency_key(now: datetime) -> str:
    """用上海本地日构造每日任务自然键，配额仍由UTC时钟计算。"""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return f"daily-collection:{now.astimezone(SHANGHAI).date().isoformat()}"


def next_scheduled_daily_run(now: datetime) -> datetime:
    """返回当前时刻之后最近的上海03:30调度时刻。"""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local_now = now.astimezone(SHANGHAI)
    candidate = local_now.replace(hour=3, minute=30, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate


def should_enqueue_after_startup(now: datetime) -> bool:
    """判断上海当天03:30已过，进程启动时需补受理当天一次。"""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local_now = now.astimezone(SHANGHAI)
    scheduled_today = local_now.replace(hour=3, minute=30, second=0, microsecond=0)
    return local_now >= scheduled_today


def enqueue_daily_if_enabled(
    now: datetime,
    *,
    settings: Settings,
    accept_daily: Callable[..., object],
) -> object | None:
    """双开关开启时受理当天每日任务；返回受理结果或禁用时的None。"""
    if not settings.bilibili_daily_enabled or not settings.bilibili_http_enabled:
        return None
    payload = {
        "business_date": now.astimezone(SHANGHAI).date().isoformat(),
        "sources": ("popular", "weekly"),
        "keywords": DAILY_KEYWORDS,
        "max_videos_per_keyword": DAILY_MAX_VIDEOS_PER_KEYWORD,
        "trigger": "AUTO",
    }
    return accept_daily(payload, daily_idempotency_key(now))


def poll_due_jobs(
    now: datetime,
    *,
    settings: Settings,
    jobs: JobRepositoryPort,
    api: ApiReadRepositoryPort,
    consume: Callable[[str, str, datetime], object],
    limit: int = 20,
) -> int:
    """扫描并消费到期的每日/普通采集任务，返回本轮成功领租数量。"""
    count = 0
    for job_id in jobs.scan_due_job_ids(now, limit):
        header = api.get_job(job_id)
        if header is None or header.get("job_type") not in {"DAILY_COLLECTION", "COLLECTION"}:
            continue
        lease_until = now + timedelta(seconds=settings.scheduler_lease_seconds)
        state = header.get("state")
        lease_attempt_limit = settings.scheduler_max_attempts
        if header["job_type"] == "DAILY_COLLECTION":
            saved = jobs.read_step_checkpoint(job_id, "COLLECT") or {}
            lease_attempt_limit = max(
                lease_attempt_limit,
                1 + len(saved.get("candidates", ())) * (lease_attempt_limit - 1),
            )
        claim = (
            jobs.resume_due_retry(job_id, now, lease_until, lease_attempt_limit)
            if state == "FAILED"
            else jobs.acquire_due_lease(job_id, now, lease_until, lease_attempt_limit)
        )
        if claim is None or claim.lease_until is None:
            continue
        consume(job_id, str(header["job_type"]), claim.lease_until)
        count += 1
    return count


def build_scheduler(
    settings: Settings,
    *,
    enqueue_today: Callable[[], object],
    poll_once: Callable[[], object],
) -> BlockingScheduler:
    """组装上海03:30 cron与单实例轮询任务。"""
    # 两个调度入口共用单线程，避免每日受理与轮询同时提交同一 SQLite 任务。
    scheduler = BlockingScheduler(
        timezone=SHANGHAI, executors={"default": ThreadPoolExecutor(max_workers=1)}
    )
    if settings.bilibili_daily_enabled and settings.bilibili_http_enabled:
        scheduler.add_job(
            enqueue_today,
            CronTrigger(hour=3, minute=30, timezone=SHANGHAI),
            id="daily-collection",
            max_instances=1,
            coalesce=True,
        )
    scheduler.add_job(
        poll_once,
        "interval",
        seconds=settings.scheduler_poll_seconds,
        id="job-poller",
        max_instances=1,
        coalesce=True,
    )
    return scheduler


def main(*, settings: Settings | None = None) -> int:
    """启动单进程调度器：当日补受理一次，再按配置秒数轮询到期任务。"""
    from pathlib import Path

    from app.db.session import create_db_engine, create_session_factory
    from app.devtools.collect_by_keyword import _SystemClock, _upgrade_database
    from app.devtools.run_scheduler_once import run_once
    from app.repositories.api import ApiReadRepository
    from app.repositories.jobs import JobRepository

    active = Settings() if settings is None else settings
    if not active.bilibili_daily_enabled or not active.bilibili_http_enabled:
        return 2
    secret = active.bilibili_author_hmac_secret
    if secret is None or len(secret.get_secret_value().encode("utf-8")) < 32:
        return 2
    data_path = Path(active.data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{(data_path / 'cases.sqlite3').as_posix()}"
    _upgrade_database(database_url)
    engine = create_db_engine(database_url)
    factory = create_session_factory(engine)
    clock = _SystemClock()
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)

    def enqueue_today() -> object:
        """仅受理上海本地日父任务，由轮询者执行采集。"""
        import hashlib
        import json

        def accept_daily(payload: object, key: str) -> object:
            """沿用既有受理入口，依自然键防止进程重启重复受理。"""
            return api.accept_job(
                job_type="DAILY_COLLECTION",
                step_name="COLLECT",
                idempotency_key=key,
                payload_hash=hashlib.sha256(
                    json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest(),
                payload=payload,
                scheduled_for=clock.now(),
            )[0]

        return enqueue_daily_if_enabled(clock.now(), settings=active, accept_daily=accept_daily)

    def poll_once() -> int:
        """每轮先领单个到期租约，再交给既有单次执行装配。"""
        return poll_due_jobs(
            clock.now(),
            settings=active,
            jobs=jobs,
            api=api,
            consume=lambda job_id, _job_type, token: run_once(
                active, job_id=job_id, lease_token=token
            ),
            limit=1,
        )

    scheduler = build_scheduler(active, enqueue_today=enqueue_today, poll_once=poll_once)
    try:
        if should_enqueue_after_startup(datetime.now(UTC)):
            enqueue_today()
        scheduler.start()
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
