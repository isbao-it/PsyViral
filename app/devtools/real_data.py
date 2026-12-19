"""正式案例库的安全初始化与四表只读来源导入命令行入口。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.openai_compatible_llm import OpenAICompatibleLLM
from app.agents.analysis import PsychologyAnalysisAgent
from app.agents.lexicon import WeeklyLexiconAgent
from app.core.config import LexiconWeeklyConfig, Settings
from app.db.models import Base
from app.db.models import CaseAnalysis as CaseAnalysisRow
from app.db.models import JobRun as JobRunRow
from app.db.models import VideoCase as VideoCaseRow
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import AnalyzeCaseCommand, DomainError, JobState, WeeklyLexiconCommand
from app.repositories.baseline_seeding import ensure_system_actor, seed_baseline
from app.repositories.cases import AnalysisRepository, _audit_snapshot
from app.repositories.weekly_lexicon import WeeklyLexiconRepository

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATABASE_RELATIVE = Path("data") / "cases.sqlite3"
TABLES = ("video_cases", "video_tags", "video_comments", "transcript_segments")
COUNT_KEYS = ("inserted", "duplicate", "conflict", "analyzed", "skipped", "failed")
HEAD = "0003_usage_event_idempotency_scope"
KNOWN_REVISIONS = {"0001_init", "0002_lexicon_statistics", HEAD}


class _Parser(argparse.ArgumentParser):
    """参数错误时保持标准输出为空的解析器。"""

    def error(self, message: str) -> None:
        """将参数错误写入标准错误，并以约定退出码结束。"""
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {message}\n")


def _envelope(command_name: str, status: str = "FAILED") -> dict[str, Any]:
    """建立键顺序固定且字段完整的命令结果信封。"""
    return {
        "command": command_name,
        "status": status,
        "database_path": "data/cases.sqlite3",
        "replayed": False,
        "counts": dict.fromkeys(COUNT_KEYS),
        "result": None,
        "error": None,
    }


def _emit(payload: dict[str, Any]) -> None:
    """将唯一JSON结果行写入标准输出。"""
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(line.encode("utf-8"))
    else:
        sys.stdout.write(line)


def _reject_links(path: Path, *, allow_missing: bool = True) -> None:
    """拒绝链接、联接与硬链接，避免固定路径被重定向。"""
    current = path
    while current != current.parent:
        if current.is_symlink():
            raise ValueError("invalid_config_value")
        if current.exists() and getattr(current.stat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("invalid_config_value")
        current = current.parent
    if path.exists():
        if path.is_symlink() or (path.is_file() and path.stat().st_nlink > 1):
            raise ValueError("invalid_config_value")
    elif not allow_missing:
        raise ValueError("invalid_config_value")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_nlink > 1):
            raise ValueError("invalid_config_value")


def _target(root: Path) -> Path:
    """解析唯一允许的正式库路径并验证父目录链。"""
    data_root = root / "data"
    _reject_links(data_root)
    data_root.mkdir(parents=True, exist_ok=True)
    target = data_root / "cases.sqlite3"
    _reject_links(target)
    return target


def _online_backup_and_validate(target: Path) -> None:
    """对已存在数据库在线备份，再验证完整性与既有结构。"""
    backup = target.with_name(f"cases.pre-init-backup-{time.time_ns()}.sqlite3")
    _reject_links(backup)
    if backup.exists():
        raise ValueError("invalid_config_value")
    source = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
    destination = sqlite3.connect(backup)
    try:
        source.backup(destination)
        if source.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("invalid_config_value")
        names = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        expected_tables = set(Base.metadata.tables) | {"alembic_version"}
        if not names.issubset(expected_tables) or "alembic_version" not in names:
            raise ValueError("invalid_config_value")
        version = source.execute("SELECT version_num FROM alembic_version").fetchone()
        if version is None or version[0] not in KNOWN_REVISIONS:
            raise ValueError("invalid_config_value")
        if source.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("invalid_config_value")
    finally:
        destination.close()
        source.close()


def _upgrade(target: Path, root: Path) -> str:
    """仅执行仓库内现有迁移到冻结head。"""
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{target.as_posix()}")
    command.upgrade(config, "head")
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        if version != HEAD or connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("invalid_config_value")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("invalid_config_value")
    return version


def _init(root: Path) -> str:
    """仅执行现有迁移到既有head，不写入种子数据。"""
    target = _target(root)
    if target.exists():
        try:
            _online_backup_and_validate(target)
        except sqlite3.DatabaseError as exc:
            raise ValueError("invalid_config_value") from exc
    return _upgrade(target, root)


def _assert_initialized(target: Path) -> None:
    """确认导入目标已处于既有head且结构、完整性均有效。"""
    if not target.exists():
        raise ValueError("invalid_config_value")
    connection = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        names = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        expected = set(Base.metadata.tables) | {"alembic_version"}
        if names != expected:
            raise ValueError("invalid_config_value")
        if connection.execute("SELECT version_num FROM alembic_version").fetchone() != (HEAD,):
            raise ValueError("invalid_config_value")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("invalid_config_value")
        if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("invalid_config_value")
    finally:
        connection.close()


def _source_path(value: str, root: Path, target: Path) -> Path:
    """验证导入目录位于项目data下且不指向正式库或开发桩。"""
    source = Path(value).expanduser()
    if not source.is_absolute():
        source = root / source
    _reject_links(source)
    try:
        source = source.resolve(strict=True)
    except OSError as exc:
        raise ValueError("invalid_config_value") from exc
    data = (root / "data").resolve()
    if not source.is_dir() or not source.is_relative_to(data):
        raise ValueError("invalid_config_value")
    if "dev-llm-stub" in source.parts or (source / "DEV_STUB_ONLY").exists():
        raise ValueError("invalid_config_value")
    if any(path.name == "DEV_STUB_ONLY" for path in source.iterdir()):
        raise ValueError("invalid_config_value")
    if source == target.resolve(strict=False):
        raise ValueError("invalid_config_value")
    _reject_links(source, allow_missing=False)
    database = source / "cases.sqlite3"
    _reject_links(database, allow_missing=False)
    if not database.is_file() or database.resolve() == target.resolve(strict=False):
        raise ValueError("invalid_config_value")
    return database


def _fingerprint(source: Path) -> str:
    """计算只读来源数据库及现存SQLite sidecar的稳定SHA-256指纹。"""
    digest = hashlib.sha256()
    for path in (source, Path(f"{source}-wal"), Path(f"{source}-shm")):
        if path.exists():
            digest.update(path.name.encode("utf-8"))
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
    return digest.hexdigest()


def _rows(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """读取来源表的原始列值，保留数据库字段与值。"""
    connection.row_factory = sqlite3.Row
    return [dict(row) for row in connection.execute(f'SELECT * FROM "{table}"')]


def _insert_initial_revision(
    connection: sqlite3.Connection, case_id: str, reason: str, now: datetime
) -> None:
    """从目标库已写入的案例和标签生成首版，提交权留给导入或补录事务。"""
    # SQLite 原始行的时间为文本、布尔值为整数，直接序列化会改变仓储审计格式。
    cursor = connection.execute("SELECT * FROM video_cases WHERE id=?", (case_id,))
    cursor.row_factory = sqlite3.Row
    fields = dict(cursor.fetchone())
    for name in ("published_at", "deleted_at"):
        if fields[name] is not None:
            value = datetime.fromisoformat(fields[name])
            fields[name] = (
                value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
            )
    for name in ("visible", "analysis_stale"):
        fields[name] = bool(fields[name])
    tags = tuple(
        row[0]
        for row in connection.execute(
            "SELECT tag FROM video_tags WHERE case_id=? ORDER BY normalized_tag", (case_id,)
        )
    )
    snapshot = _audit_snapshot(VideoCaseRow(**fields), tags)
    actor_id = ensure_system_actor(connection, created_at=now)
    # 21g 首版从无到有；补录只证明当前快照，创建时间不能回填成采集时间。
    connection.execute(
        "INSERT INTO case_revisions(id,case_id,revision_no,before_json,after_json,"
        "reason,actor_user_id,created_at) VALUES(?,?,1,'{}',?,?,?,?)",
        (uuid4().hex, case_id, snapshot, reason, actor_id, now.isoformat()),
    )


def _insert_source(
    target: Path, source: Path, apply: bool
) -> tuple[dict[str, Any], dict[str, int | None], bool, str | None]:
    """校验来源闭包并按来源事务导入四张表。"""
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    # WAL只读连接可能创建配对sidecar；先触发只读访问再快照，避免自建文件被当成并发写。
    src.execute("PRAGMA schema_version").fetchone()
    fingerprint = _fingerprint(source)
    if apply:
        dst = sqlite3.connect(target)
    elif target.exists():
        dst = sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)
    else:
        dst = sqlite3.connect(":memory:")
    src.execute("PRAGMA query_only=ON")
    dst.execute("PRAGMA foreign_keys=ON")
    statuses: list[dict[str, str | None]] = []
    delta = {table: 0 for table in TABLES}
    conflict_case_id: str | None = None
    try:
        source_tables = {
            r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not set(TABLES).issubset(source_tables):
            raise ValueError("invalid_config_value")
        source_rows = {table: _rows(src, table) for table in TABLES}
        case_ids = {row["id"] for row in source_rows["video_cases"]}
        for row in source_rows["video_cases"]:
            if (
                row.get("current_analysis_id")
                or row.get("duplicate_of_id")
                or row.get("revision", 1) != 1
            ):
                raise ValueError("invalid_config_value")
            if any(
                isinstance(value, str) and value.startswith("dev-stub-")
                for table in TABLES
                for item in source_rows[table]
                if item.get("case_id") in case_ids or item.get("id") in case_ids
                for value in item.values()
            ):
                raise ValueError("invalid_config_value")
        for table in TABLES[1:]:
            if any(row.get("case_id") not in case_ids for row in source_rows[table]):
                raise ValueError("invalid_config_value")
        for row in source_rows["video_comments"]:
            parent = row.get("parent_id")
            if parent and not any(
                c["id"] == parent and c["case_id"] == row["case_id"]
                for c in source_rows["video_comments"]
            ):
                raise ValueError("invalid_config_value")
        if _fingerprint(source) != fingerprint:
            raise ValueError("invalid_config_value")
        if not apply:
            for row in source_rows["video_cases"]:
                statuses.append({"case_id": row["id"], "status": "INSERTED", "error_code": None})
            result = {"source_fingerprint": fingerprint, "case_results": statuses, "delta": delta}
            preview_counts = {key: None for key in COUNT_KEYS}
            preview_counts.update(inserted=0, duplicate=0, conflict=0, skipped=0, failed=0)
            return result, preview_counts, False, None
        dst.execute("BEGIN IMMEDIATE")
        for case in source_rows["video_cases"]:
            cid = case["id"]
            conflict_case_id = cid
            case_insertions = 0
            case_duplicate = False
            for table in TABLES:
                rowset = (
                    [r for r in source_rows[table] if r.get("id") == cid]
                    if table == "video_cases"
                    else [r for r in source_rows[table] if r["case_id"] == cid]
                )
                for row in rowset:
                    columns = list(row)
                    where = " AND ".join(f'"{col}" IS ?' for col in columns)
                    found = dst.execute(
                        f'SELECT * FROM "{table}" WHERE {where}', tuple(row[c] for c in columns)
                    ).fetchone()
                    if found is not None:
                        case_duplicate = True
                        continue
                    unique_keys = {
                        "video_cases": (("id",), ("platform", "external_id"), ("canonical_url",)),
                        "video_tags": (("case_id", "normalized_tag"),),
                        "video_comments": (("id",), ("case_id", "external_comment_id")),
                        "transcript_segments": (("id",), ("case_id", "seq")),
                    }[table]
                    for keys in unique_keys:
                        predicate = " AND ".join(f'"{key}" IS ?' for key in keys)
                        values = tuple(row[key] for key in keys)
                        if dst.execute(
                            f'SELECT 1 FROM "{table}" WHERE {predicate}', values
                        ).fetchone():
                            raise ValueError("invalid_config_value")
                    cols = ",".join(f'"{c}"' for c in columns)
                    vals = ",".join("?" for _ in columns)
                    dst.execute(
                        f'INSERT INTO "{table}" ({cols}) VALUES ({vals})',
                        tuple(row[c] for c in columns),
                    )
                    delta[table] += 1
                    case_insertions += 1
            if case_duplicate and case_insertions:
                raise ValueError("invalid_config_value")
            if not case_duplicate:
                _insert_initial_revision(dst, cid, "首次入库", datetime.now(UTC))
            statuses.append(
                {
                    "case_id": cid,
                    "status": "EXACT_DUPLICATE" if case_duplicate else "INSERTED",
                    "error_code": None,
                }
            )
        if (
            dst.execute("PRAGMA foreign_key_check").fetchall()
            or dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        ):
            raise ValueError("internal_error")
        dst.commit()
        result = {"source_fingerprint": fingerprint, "case_results": statuses, "delta": delta}
        counts = {key: None for key in COUNT_KEYS}
        counts.update(
            inserted=sum(1 for r in statuses if r["status"] == "INSERTED"),
            duplicate=sum(1 for r in statuses if r["status"] == "EXACT_DUPLICATE"),
            conflict=0,
            failed=0,
        )
        return (
            result,
            counts,
            bool(statuses) and all(r["status"] == "EXACT_DUPLICATE" for r in statuses),
            None,
        )
    except ValueError as exc:
        dst.rollback()
        if str(exc) != "invalid_config_value":
            raise
        case_results = [
            {
                "case_id": row["id"],
                "status": (
                    "CONFLICT"
                    if conflict_case_id is not None and row["id"] == conflict_case_id
                    else "FAILED"
                ),
                "error_code": "invalid_config_value",
            }
            for row in source_rows["video_cases"]
        ]
        failed_result = {
            "source_fingerprint": fingerprint,
            "case_results": case_results,
            "delta": {table: 0 for table in TABLES},
        }
        failed_counts = {key: None for key in COUNT_KEYS}
        case_conflicts = sum(result["status"] == "CONFLICT" for result in case_results)
        failed_counts.update(
            inserted=0,
            duplicate=0,
            conflict=case_conflicts,
            skipped=0,
            failed=len(case_results) - case_conflicts,
        )
        return failed_result, failed_counts, False, "invalid_config_value"
    except sqlite3.IntegrityError as exc:
        dst.rollback()
        raise ValueError("invalid_config_value") from exc
    except sqlite3.DatabaseError as exc:
        dst.rollback()
        raise ValueError("invalid_config_value") from exc
    except Exception:
        dst.rollback()
        raise
    finally:
        src.close()
        dst.close()


def _analysis_cases(factory: sessionmaker[Session]) -> list[tuple[str, int, bool]]:
    """只读列出可见案例及current有效性，返回按case_id排序的脱离会话快照。"""
    with factory() as database:
        rows = database.execute(
            select(VideoCaseRow, CaseAnalysisRow)
            .outerjoin(CaseAnalysisRow, CaseAnalysisRow.id == VideoCaseRow.current_analysis_id)
            .where(VideoCaseRow.visible.is_(True), VideoCaseRow.deleted_at.is_(None))
            .order_by(VideoCaseRow.id)
        ).all()
        return [
            (
                case.id,
                case.revision,
                analysis is not None
                and analysis.case_id == case.id
                and analysis.status == JobState.SUCCESS.value
                and analysis.source_case_revision == case.revision,
            )
            for case, analysis in rows
        ]


def _analyze_pending(
    factory: sessionmaker[Session], agent: PsychologyAnalysisAgent, payload: dict[str, Any]
) -> int:
    """逐例等待08保存完成；失败保留成功别例，结果只输出ID与稳定错误码。"""
    counts = dict.fromkeys(COUNT_KEYS)
    counts.update(analyzed=0, skipped=0, failed=0)
    results: list[dict[str, Any]] = []
    payload.update(counts=counts, result={"case_results": results})
    return_code = 0
    for case_id, revision, valid in _analysis_cases(factory):
        error_code = None
        status = "SKIPPED" if valid else "SUCCESS"
        if valid:
            counts["skipped"] += 1
        else:
            try:
                # 固定键只由案例与revision派生；08仍负责原有作用域及输入hash冲突校验。
                key = "rd-analysis-" + hashlib.sha256(f"{case_id}:{revision}".encode()).hexdigest()
                result = agent.analyze(
                    AnalyzeCaseCommand(
                        case_id=case_id,
                        expected_revision=revision,
                        job_id=uuid4().hex,
                        idempotency_key=key,
                    )
                )
                # 生成途中修订可能变化，08会保存历史但不激活；不能把这类结果报为完成。
                if (
                    result.case_id != case_id
                    or result.source_case_revision != revision
                    or result.current_analysis_id != result.analysis_id
                    or result.analysis_stale
                ):
                    raise DomainError("revision_conflict")
                with factory() as database:
                    case = database.get(VideoCaseRow, case_id)
                    current = database.get(CaseAnalysisRow, result.analysis_id)
                    if (
                        case is None
                        or current is None
                        or case.revision != revision
                        or case.current_analysis_id != current.id
                        or current.case_id != case_id
                        or current.status != JobState.SUCCESS.value
                        or current.source_case_revision != case.revision
                    ):
                        raise DomainError("revision_conflict")
                counts["analyzed"] += 1
            except DomainError as exc:
                error_code = exc.code
                if return_code != 1:
                    return_code = 2
            except Exception:
                error_code = "internal_error"
                return_code = 1
            if error_code:
                status = "FAILED"
                counts["failed"] += 1
                if payload["error"] is None:
                    payload["error"] = {"code": error_code, "message": "案例分析未完成。"}
        results.append({"case_id": case_id, "status": status, "error_code": error_code})
    payload.update(status="FAILED" if counts["failed"] else "SUCCESS")
    payload["replayed"] = not counts["failed"] and counts["analyzed"] == 0
    return return_code


def _week_command(value: str, force: bool, now: datetime) -> WeeklyLexiconCommand:
    """把严格日期映射为已闭合UTC整周；只构造输入周，不计算发布统计窗。"""
    try:
        start = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        end = start + timedelta(days=7)  # BG-02冻结输入为7天；统计窗完全归09。
    except (ValueError, OverflowError) as exc:
        raise ValueError("invalid_config_value") from exc
    if start.strftime("%Y-%m-%d") != value or start.weekday() != 0 or end > now:
        raise ValueError("invalid_config_value")
    return WeeklyLexiconCommand(
        week_start=start,
        week_end=end,
        pipeline_version=LexiconWeeklyConfig().pipeline_version,
        force_retry_failed=force,
    )


def _weekly(
    factory: sessionmaker[Session],
    agent: WeeklyLexiconAgent,
    weekly_command: WeeklyLexiconCommand,
    payload: dict[str, Any],
) -> int:
    """先SQL核验09目标revision，再同步运行原周批；失败保留冻结输入与步骤。"""
    key = (
        f"weekly-lexicon:{weekly_command.week_start.date().isoformat()}:"
        f"{weekly_command.pipeline_version}"
    )
    with factory() as database:
        existing = database.scalar(
            select(JobRunRow).where(
                JobRunRow.job_type == "WEEKLY_LEXICON", JobRunRow.idempotency_key == key
            )
        )
        replayed = existing is not None and existing.status == JobState.SUCCESS.value
        # SUCCESS必须走09原重放；其他运行先核验09实际筛选的目标，不改仓储筛选算法。
        if not replayed and not (
            existing is not None
            and existing.status == "FAILED"
            and not weekly_command.force_retry_failed
        ):
            mismatch = database.scalar(
                select(VideoCaseRow.id)
                .join(CaseAnalysisRow, CaseAnalysisRow.id == VideoCaseRow.current_analysis_id)
                .where(
                    VideoCaseRow.visible.is_(True),
                    VideoCaseRow.deleted_at.is_(None),
                    VideoCaseRow.collected_at >= weekly_command.week_start,
                    VideoCaseRow.collected_at < weekly_command.week_end,
                    CaseAnalysisRow.status == JobState.SUCCESS.value,
                    (CaseAnalysisRow.case_id != VideoCaseRow.id)
                    | (CaseAnalysisRow.source_case_revision != VideoCaseRow.revision),
                )
                .limit(1)
            )
            if mismatch is not None:
                raise DomainError("revision_conflict")
    repository = WeeklyLexiconRepository(factory)
    try:
        result = agent.run(weekly_command)
    except Exception as exc:
        # 09发布异常不会自动收口；用其已有finish_run记录FAILED，保留原错码/原步骤。
        with factory() as database:
            job = database.scalar(
                select(JobRunRow).where(
                    JobRunRow.job_type == "WEEKLY_LEXICON", JobRunRow.idempotency_key == key
                )
            )
            run_id = (
                database.connection()
                .exec_driver_sql(
                    "SELECT id FROM weekly_lexicon_runs WHERE substr(week_start,1,10)=? "
                    "AND pipeline_version=?",
                    (weekly_command.week_start.date().isoformat(), weekly_command.pipeline_version),
                )
                .scalar()
            )
            job_id = job.id if job is not None else None
            can_finish = job is not None and job.status in {"RUNNING", "RESUMED"}
        if run_id is not None and can_finish:
            repository.finish_run(
                run_id,
                JobState.FAILED,
                exc.code if isinstance(exc, DomainError) else "internal_error",
            )
        if run_id is not None:
            payload["result"] = {
                "run_id": run_id,
                "job_id": job_id,
                "state": "FAILED",
                "statistics_set_id": None,
            }
        raise
    payload["result"] = {
        "run_id": result.run_id,
        "job_id": result.job_id,
        "state": result.state.value,
        "statistics_set_id": result.statistics_set_id,
    }
    if result.state is not JobState.SUCCESS or not result.statistics_set_id:
        with factory() as database:
            job = database.get(JobRunRow, result.job_id)
            code = (
                job.error_code
                if job is not None and job.error_code
                else "statistics_publish_conflict"
            )
        raise DomainError(code)
    if not result.input_count:
        # 09允许零输入完成；CLI的目标要求历史分析成员，不能把空发布当作达成。
        raise DomainError("published_statistics_not_found")
    payload.update(status="SUCCESS", replayed=replayed)
    return 0


def _parser() -> _Parser:
    """构造正式库子命令，不开放目标或运行钟覆盖。"""
    parser = _Parser(prog="python -m app.devtools.real_data")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    importer = commands.add_parser("import")
    importer.add_argument("--source", required=True)
    importer.add_argument("--apply", action="store_true", default=False)
    seeder = commands.add_parser("seed-baseline")
    seeder.add_argument("--manifest", required=True)
    seeder.add_argument("--apply", action="store_true", default=False)
    repair = commands.add_parser("repair-initial-revisions", allow_abbrev=False)
    repair.add_argument("--apply", action="store_true", default=False)
    for name in ("analyze-pending", "weekly"):
        subcommand = commands.add_parser(name)
        if name == "weekly":
            subcommand.add_argument("--week-start", required=True)
            subcommand.add_argument("--force-retry-failed", action="store_true", default=False)
    return parser


def _run_agents(args: argparse.Namespace, payload: dict[str, Any]) -> int:
    """验证固定目标与真实凭证后复用组合根计量及08/09；不受理HTTP任务。"""
    weekly_command = None
    if args.command == "weekly":
        # 参数错误在配置与任何写连接之前拒绝，后续09仍用自己的Clock.now校验与发布。
        weekly_command = _week_command(args.week_start, args.force_retry_failed, datetime.now(UTC))
    try:
        settings = Settings(_env_file=None)
    except (ValidationError, DomainError) as exc:
        raise ValueError("invalid_config_value") from exc
    if (
        settings.llm_provider != "openai_compatible"
        or settings.llm_api_key_source == "none"
        or settings.data_path != "data"
    ):
        raise ValueError("invalid_config_value")
    target = PROJECT_ROOT / DATABASE_RELATIVE
    _reject_links(target)
    _assert_initialized(target)
    if (target.parent / "DEV_STUB_ONLY").exists():
        raise ValueError("invalid_config_value")
    with sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True) as connection:
        if connection.execute(
            "SELECT 1 FROM video_cases WHERE id LIKE 'dev-stub-%' LIMIT 1"
        ).fetchone():
            raise ValueError("invalid_config_value")
    # 组合根的计量装饰器是唯一审计实现；不得在CLI复制SYSTEM事件或model_calls写法。
    from app.main import SystemClock, _AuditedOpenAICompatibleLLM

    clock = SystemClock()
    engine = create_db_engine(f"sqlite:///{target.as_posix()}")
    try:
        factory = create_session_factory(engine)
        llm = _AuditedOpenAICompatibleLLM(OpenAICompatibleLLM(settings), factory, clock, settings)
        if weekly_command is not None:
            agent = WeeklyLexiconAgent(
                WeeklyLexiconRepository(factory), llm, clock, LexiconWeeklyConfig()
            )
            return _weekly(factory, agent, weekly_command, payload)
        analysis_agent = PsychologyAnalysisAgent(AnalysisRepository(factory), llm, clock)
        return _analyze_pending(factory, analysis_agent, payload)
    finally:
        engine.dispose()


def _seed_guard(target: Path, manifest_path: Path | None = None) -> None:
    """复用固定库护栏；仅把已知路径/结构拒绝映射成配置领域错。"""
    # Windows的stat会跟随联接；lstat检查原路径及父链的reparse标志，补齐旧护栏。
    paths = (target,) if manifest_path is None else (target, manifest_path)
    for path in paths:
        for current in (path, *path.parents):
            if current.exists() and getattr(current.lstat(), "st_file_attributes", 0) & 0x400:
                raise DomainError("invalid_config_value")
    try:
        _reject_links(target, allow_missing=False)
        if manifest_path is not None:
            _reject_links(manifest_path, allow_missing=False)
    except ValueError as error:
        if str(error) != "invalid_config_value":
            raise
        raise DomainError("invalid_config_value") from None
    except (FileNotFoundError, NotADirectoryError):
        raise DomainError("invalid_config_value") from None
    if manifest_path is None and (
        not target.is_file()
        or "dev-llm-stub" in target.parts
        or any((parent / "DEV_STUB_ONLY").exists() for parent in target.parents)
    ):
        raise DomainError("invalid_config_value")
    if manifest_path is not None and (
        not manifest_path.is_file()
        or manifest_path.resolve().parent != target.resolve().parent
        or manifest_path.resolve()
        in {
            target.resolve(),
            *(Path(f"{target}{s}").resolve() for s in ("-wal", "-shm", "-journal")),
        }
        or "dev-llm-stub" in manifest_path.parts
        or any(
            (parent / "DEV_STUB_ONLY").exists()
            for parent in (target.parent, *manifest_path.parents)
        )
    ):
        raise DomainError("invalid_config_value")
    try:
        _assert_initialized(target)
    except ValueError as error:
        if str(error) != "invalid_config_value":
            raise
        raise DomainError("invalid_config_value") from None


def _manifest_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复JSON键，避免解析器覆盖已批准内容。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DomainError("invalid_config_value")
        result[key] = value
    return result


def _maintenance_target() -> Path:
    """离线播种与补录只读取环境中的 DATA_PATH，不加载 dotenv 或装配模型。"""
    defaults = {
        name: field.default for name, field in Settings.model_fields.items() if name != "data_path"
    }
    try:
        settings = Settings(_env_file=None, **defaults)
    except (ValidationError, DomainError):
        raise DomainError("invalid_config_value") from None
    if settings.data_path != "data":
        raise DomainError("invalid_config_value")
    return PROJECT_ROOT / DATABASE_RELATIVE


def _run_seed(args: argparse.Namespace, payload: dict[str, Any]) -> int:
    """装配离线播种入口，独立映射未知异常，调用方管理短事务。"""
    try:
        target = _maintenance_target()
        manifest_path = Path(args.manifest)
        if not manifest_path.is_absolute():
            manifest_path = PROJECT_ROOT / manifest_path
        _seed_guard(target, manifest_path)
        raw = manifest_path.read_bytes()
        try:
            manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_manifest_pairs)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise DomainError("invalid_config_value") from None
        file_hash = hashlib.sha256(raw).digest()
        # 与既有SystemClock.now同一UTC口径；不import会立即读取.env的app.main。
        now = datetime.now(UTC)
        connection = sqlite3.connect(
            f"file:{target.as_posix()}?mode={'rw' if args.apply else 'ro'}", uri=True
        )
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            if args.apply:
                connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM video_cases WHERE id LIKE 'dev-stub-%' LIMIT 1"
            ).fetchone():
                raise DomainError("invalid_config_value")
            # 先预校验，锁定写事务后再次核对文件路径和字节哈希，再允许任何业务写。
            result = seed_baseline(connection, manifest, apply=False, now=now)
            if args.apply:
                _seed_guard(target, manifest_path)
                if hashlib.sha256(manifest_path.read_bytes()).digest() != file_hash:
                    raise DomainError("invalid_config_value")
                result = seed_baseline(connection, manifest, apply=True, now=now)
                connection.commit()
            payload.update(
                status="SUCCESS" if args.apply else "PREVIEW",
                result=result,
                replayed=bool(args.apply and not any(result["inserted"].values())),
            )
        except BaseException:
            if args.apply:
                connection.rollback()
            raise
        finally:
            connection.close()
        code = 0
    except DomainError as error:
        payload.update(
            status="FAILED",
            replayed=False,
            error={"code": error.code, "message": "基线播种未完成。"},
        )
        code = 2
    except Exception:
        payload.update(
            status="FAILED",
            replayed=False,
            error={"code": "internal_error", "message": "命令执行失败。"},
        )
        code = 1
    _emit(payload)
    return code


def _repair_initial_revisions(apply: bool) -> dict[str, int]:
    """统计缺失首版；仅在显式应用时，用同一事务补录仍处于首版的案例。"""
    target = _maintenance_target()
    _seed_guard(target)
    connection = sqlite3.connect(
        f"file:{target.as_posix()}?mode={'rw' if apply else 'ro'}", uri=True
    )
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        with connection:
            # 先取写锁再清点，避免两个补录进程同时认领同一缺行。预览只读同一快照。
            connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
            if connection.execute(
                "SELECT 1 FROM video_cases WHERE id LIKE 'dev-stub-%' LIMIT 1"
            ).fetchone():
                raise DomainError("invalid_config_value")
            missing: list[str] = []
            existing = 0
            # 后续版本无法从当前值复原历史。先检查整批，再创建系统人和任何修订。
            for case_id, revision, revision_id in connection.execute(
                "SELECT c.id, c.revision, r.id FROM video_cases AS c "
                "LEFT JOIN case_revisions AS r ON r.case_id=c.id AND r.revision_no=c.revision "
                "ORDER BY c.id"
            ):
                if revision == 1:
                    if revision_id is None:
                        missing.append(case_id)
                    else:
                        existing += 1
                elif revision_id is None:
                    raise DomainError("revision_conflict")
            if apply and missing:
                now = datetime.now(UTC)
                for case_id in missing:
                    _insert_initial_revision(connection, case_id, "历史首版补录", now)
            return {
                "eligible_count": len(missing),
                "inserted_revision_count": len(missing) if apply else 0,
                "existing_revision_count": existing,
            }
    finally:
        connection.close()


def _run_repair(args: argparse.Namespace, payload: dict[str, Any]) -> int:
    """独立输出补录信封，防止未知 ValueError 被旧命令误报为配置错误。"""
    try:
        result = _repair_initial_revisions(args.apply)
        payload.update(
            status="SUCCESS" if args.apply else "PREVIEW",
            result=result,
            replayed=args.apply and not result["eligible_count"],
        )
        code = 0
    except DomainError as error:
        payload["error"] = {"code": error.code, "message": "历史首版补录未完成。"}
        code = 2
    except Exception:
        payload["error"] = {"code": "internal_error", "message": "命令执行失败。"}
        code = 1
    _emit(payload)
    return code


def run_command(argv: list[str] | None = None) -> int:
    """执行子命令并按约定写出信封；返回0、2或1。"""
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    payload = _envelope(args.command)
    if args.command == "seed-baseline":
        return _run_seed(args, payload)
    if args.command == "repair-initial-revisions":
        return _run_repair(args, payload)
    try:
        target = PROJECT_ROOT / DATABASE_RELATIVE
        if args.command == "init":
            was_existing = target.exists()
            head = _init(PROJECT_ROOT)
            payload.update(status="SUCCESS", replayed=was_existing, result={"head": head})
            return_code = 0
        elif args.command == "import":
            source = _source_path(args.source, PROJECT_ROOT, target)
            if target.exists():
                _assert_initialized(target)
            elif args.apply:
                raise ValueError("invalid_config_value")
            result, counts, replayed, error_code = _insert_source(target, source, args.apply)
            if error_code:
                payload.update(
                    status="FAILED",
                    replayed=False,
                    counts=counts,
                    result=result,
                    error={
                        "code": error_code,
                        "message": "来源中存在与正式库不一致的数据。",
                    },
                )
                return_code = 2
            else:
                payload.update(
                    status="SUCCESS" if args.apply else "PREVIEW",
                    replayed=replayed,
                    counts=counts,
                    result=result,
                )
                return_code = 0
        else:
            return_code = _run_agents(args, payload)
        _emit(payload)
        return return_code
    except DomainError as exc:
        payload.update(
            status="FAILED",
            replayed=False,
            error={"code": exc.code, "message": "分析或周批未完成。"},
        )
        _emit(payload)
        return 2
    except ValueError as exc:
        code = (
            str(exc)
            if str(exc) in {"invalid_config_value", "internal_error"}
            else "invalid_config_value"
        )
        payload["error"] = {
            "code": code,
            "message": "命令未完成，请检查路径、数据库结构或导入冲突。",
        }
        payload["status"] = "FAILED"
        if args.command == "import":
            payload["counts"] = {key: None for key in COUNT_KEYS}
        _emit(payload)
        return 2
    except Exception:
        payload["error"] = {"code": "internal_error", "message": "命令执行失败。"}
        _emit(payload)
        return 1


def main() -> None:
    """运行正式库CLI入口。"""
    raise SystemExit(run_command())


if __name__ == "__main__":
    main()
