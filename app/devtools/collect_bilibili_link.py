"""卡18手动B站采集CLI：配置闸门、迁移与依赖装配入口。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from pydantic import ValidationError

from app.adapters.asr import FasterWhisperAsrAdapter
from app.adapters.bilibili_http import BilibiliHttpAdapter
from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import DomainError
from app.domain.ports import ClockPort
from app.repositories.api import ApiReadRepository
from app.repositories.cases import CaseRepository
from app.repositories.jobs import JobRepository


class _SystemClock(ClockPort):
    """为手动CLI仓储提供UTC墙钟。"""

    def now(self) -> datetime:
        """返回当前UTC时间。"""
        return datetime.now(UTC)


def _upgrade_database(database_url: str) -> None:
    """在显式目标SQLite库应用现有Alembic head。"""
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")


def _run_collection(settings: Settings, url: str, comment_limit: int) -> dict[str, object]:
    """在配置闸门通过后迁移目标库、装配端口并执行一次采集。"""
    data_path = Path(settings.data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    database_path = data_path / "cases.sqlite3"
    database_url = f"sqlite:///{database_path.as_posix()}"
    _upgrade_database(database_url)
    engine = create_db_engine(database_url)
    try:
        factory = create_session_factory(engine)
        clock = _SystemClock()
        asr = FasterWhisperAsrAdapter(settings) if settings.bilibili_asr_enabled else None
        crawler = BilibiliHttpAdapter(settings, asr=asr)
        from app.agents.collection import CollectBilibiliLinkCommand, collect_bilibili_link

        return collect_bilibili_link(
            CollectBilibiliLinkCommand(url=url, comment_limit=comment_limit, job_id=None),
            api=ApiReadRepository(factory),
            jobs=JobRepository(factory, clock),
            cases=CaseRepository(factory, clock),
            crawler=crawler,
            clock=clock,
        )
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    """验证显式HTTP开关后执行手动采集，输出固定六字段或稳定错误码。

    Args:
        argv: 命令行参数序列，默认使用进程参数。
        settings: 可注入配置；未提供时读取环境配置。

    Returns:
        成功返回0，参数、配置或采集错误返回2。
    """
    parser = argparse.ArgumentParser(
        prog="python -m app.devtools.collect_bilibili_link", add_help=False
    )
    parser.add_argument("--url")
    parser.add_argument("--comment-limit")
    args, unknown = parser.parse_known_args(argv)
    if unknown or not args.url or args.comment_limit is None:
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
        try:
            comment_limit = int(args.comment_limit)
        except ValueError:
            raise DomainError("invalid_limit") from None
        from app.adapters.bilibili import COMMENT_LIMIT_CEILING, validate_limit

        validate_limit(comment_limit, ceiling=COMMENT_LIMIT_CEILING)
        result = _run_collection(active, args.url, comment_limit)
    except DomainError as error:
        print(error.code, file=sys.stderr)
        return 2
    except ValidationError:
        print("invalid_collection_config", file=sys.stderr)
        return 2
    except (ValueError, OSError):
        print("invalid_collection_config", file=sys.stderr)
        return 2
    except Exception:
        print("invalid_external_content", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
