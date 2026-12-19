"""卡19手动关键词采集CLI：配置闸门、探针和批次装配入口。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from app.adapters.asr import FasterWhisperAsrAdapter
from app.adapters.bilibili import DAILY_VIDEO_CEILING, normalize_keyword, validate_limit
from app.adapters.bilibili_http import BilibiliHttpAdapter
from app.agents.collection import collect_keyword_batch
from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import DomainError
from app.domain.ports import ClockPort
from app.repositories.api import ApiReadRepository
from app.repositories.cases import CaseRepository
from app.repositories.jobs import JobRepository


class _SystemClock(ClockPort):
    """为批次命令和仓储提供 UTC 墙钟。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间。"""
        return datetime.now(UTC)


def _upgrade_database(database_url: str) -> None:
    """在显式目标 SQLite 库应用已有 Alembic head。"""
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")


def _run_collection(
    settings: Settings, keywords: Sequence[str], max_videos: int, comment_limit: int, order: str
) -> dict[str, object]:
    """迁移显式目标库并装配卡18真适配器与仓储执行批次。

    Args:
        settings: 已验证的运行配置。
        keywords: 规范后的关键词列表。
        max_videos: 每词候选上限。
        comment_limit: 每视频评论上限。
        order: 平台排序值。

    Returns:
        脱敏批次报告；写库由既有采集 agent 和仓储完成。
    """
    data_path = Path(settings.data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    database_url = f"sqlite:///{(data_path / 'cases.sqlite3').as_posix()}"
    _upgrade_database(database_url)
    engine = create_db_engine(database_url)
    try:
        factory = create_session_factory(engine)
        clock = _SystemClock()
        asr = FasterWhisperAsrAdapter(settings) if settings.bilibili_asr_enabled else None
        crawler = BilibiliHttpAdapter(settings, asr=asr)
        return collect_keyword_batch(
            keywords=keywords,
            max_videos_per_keyword=max_videos,
            comment_limit=comment_limit,
            order=order,
            daily_limit=settings.bilibili_daily_video_limit,
            batch_max_minutes=settings.bilibili_batch_max_minutes,
            api=ApiReadRepository(factory),
            jobs=JobRepository(factory, clock),
            cases=CaseRepository(factory, clock),
            crawler=crawler,
            clock=clock,
            monotonic_clock=monotonic,
        )
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """先验证配置和参数，再执行只读探针或关键词批量采集。

    Args:
        argv: 命令行参数，省略时读取进程参数。
        settings: 测试可注入配置；生产省略时读取环境。

    Returns:
        成功为0，配置、输入或平台错误为2；不打印外部正文。
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.devtools.collect_by_keyword", add_help=False
    )
    parser.add_argument("--keyword", action="append")
    parser.add_argument("--max-videos")
    parser.add_argument("--comment-limit", default="20")
    parser.add_argument("--order", default="pubdate")
    parser.add_argument("--probe", action="store_true")
    args, unknown = parser.parse_known_args(argv)
    if unknown or not args.keyword or (not args.probe and args.max_videos is None):
        print("invalid_collection_config", file=sys.stderr)
        return 2
    try:
        active = Settings() if settings is None else settings
        secret = active.bilibili_author_hmac_secret
        if (
            active.bilibili_http_enabled is not True
            or secret is None
            or len(secret.get_secret_value().encode("utf-8")) < 32
        ):
            raise DomainError("invalid_collection_config")
        keywords = list(dict.fromkeys(normalize_keyword(value) for value in args.keyword))
        if args.order not in {"pubdate", "click", "dm", "scores"}:
            raise DomainError("invalid_collection_config")
        if args.probe:
            crawler = BilibiliHttpAdapter(active, asr=None)
            reports = [
                {
                    "keyword": keyword,
                    "general": crawler.probe_search_videos(keyword, pages=2, order=None),
                    "hot": crawler.probe_search_videos(keyword, pages=2, order="click"),
                }
                for keyword in keywords
            ]
            result: object = reports[0] if len(reports) == 1 else reports
        else:
            try:
                max_videos = int(args.max_videos)
                comment_limit = int(args.comment_limit)
            except (TypeError, ValueError):
                raise DomainError("invalid_limit") from None
            validate_limit(
                max_videos, ceiling=min(active.bilibili_daily_video_limit, DAILY_VIDEO_CEILING)
            )
            if not 0 <= comment_limit <= 100:
                raise DomainError("invalid_limit")
            result = _run_collection(active, keywords, max_videos, comment_limit, args.order)
    except DomainError as error:
        print(error.code, file=sys.stderr)
        return 2
    except (ValidationError, ValueError, OSError):
        print("invalid_collection_config", file=sys.stderr)
        return 2
    except Exception:
        print("internal_error", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
