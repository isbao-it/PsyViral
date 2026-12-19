"""卡21h：仅用隔离临时真库模拟人工批准，绝不代表正式审批。"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import shutil
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect

from app.adapters.auth import Argon2PasswordHasher
from app.agents.analysis import PsychologyAnalysisAgent
from app.db.models import Base
from app.db.session import create_db_engine, create_session_factory
from app.devtools import real_data
from app.domain.entities import AnalyzeCaseCommand, DomainError
from app.repositories.cases import AnalysisRepository

NOW = datetime(2026, 10, 13, 7, 16, tzinfo=UTC)
ACTOR = "system-case-ingestion-v1"


def approved_manifest() -> dict[str, Any]:
    """构造明确属于离线夹具的批准模拟记录；不提供正式播种清单。"""
    manifest = {
        "version": "baseline-v1",
        "categories": [
            {
                "id": f"fixture-category-{i}",
                "name": f"夹具类别{i}",
                "definition": f"测试专用类别定义{i}",
                "active": True,
            }
            for i in range(2)
        ],
        "terms": [
            {
                "id": f"fixture-term-{i}",
                "canonical_name": f"夹具词{i}",
                "normalized_name": f"夹具规范词{i}",
                "definition": f"测试专用词义{i}",
                "status": "ACTIVE",
                "source": "SEED",
                "cluster_id": None,
            }
            for i in range(4)
        ],
        "approval": {"approved_by": "fixture-admin", "approved_at": "2026-10-12T00:00:00Z"},
    }
    rehash(manifest)
    return manifest


def rehash(manifest: dict[str, Any]) -> None:
    """独立按卡面序列化参数计算测试清单指纹，保留数组顺序。"""
    content = {key: manifest[key] for key in ("version", "categories", "terms")}
    manifest["approval"]["content_sha256"] = hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """读取全部真实表的逐行原值，用于证明非目标表及旧行未改变。"""
    tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {
        name: sorted(connection.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
        for (name,) in tables
    }


@pytest.fixture
def baseline_db(tmp_path: Path) -> Path:
    """复制现有迁移到临时目录并创建离线模拟审核人，开启真实外键。"""
    root = Path(__file__).resolve().parents[3]
    shutil.copy2(root / "alembic.ini", tmp_path / "alembic.ini")
    shutil.copytree(root / "migrations", tmp_path / "migrations")
    (tmp_path / "data").mkdir()
    target = tmp_path / "data" / "cases.sqlite3"
    real_data._upgrade(target, tmp_path)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO "
            "users(id,normalized_email,password_hash,role,status,created_"
            "at,token_version,quota_enabled,quota_policy_key) "
            "VALUES(?,?,?,?,?,?,0,0,NULL)",
            (
                "fixture-admin",
                "fixture-admin@fixture.invalid",
                "!fixture-no-login!",
                "ADMIN",
                "enabled",
                NOW.isoformat(),
            ),
        )
    return target


@pytest.fixture
def seeding() -> Any:
    """在测试执行期判定缺失功能，避免缺模块变成收集环境错误。"""
    assert importlib.util.find_spec("app.repositories.baseline_seeding") is not None, (
        "功能缺失：正式基线播种模块尚未实现"
    )
    return importlib.import_module("app.repositories.baseline_seeding")


def apply_manifest(target: Path, seeding: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    """调用方开启短写事务并负责提交或回滚，仓储不得替代事务所有者。"""
    connection = sqlite3.connect(target)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        result = seeding.seed_baseline(connection, manifest, apply=True, now=NOW)
        connection.commit()
        return result
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


@pytest.mark.parametrize("connection_kind", ["sqlite3", "sqlalchemy"])
def test_card21h_system_actor_identity_and_transaction(
    baseline_db: Path, seeding: Any, connection_kind: str
) -> None:
    """系统人不可登录、重放无写，回滚证明函数不自行提交。"""
    statements: list[str] = []
    engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")
    if connection_kind == "sqlite3":
        connection = sqlite3.connect(baseline_db)
        connection.execute("BEGIN IMMEDIATE")
        connection.set_trace_callback(statements.append)
    else:
        connection = engine.connect()
        connection.begin()
        event.listen(
            engine, "before_cursor_execute", lambda c, cur, sql, *rest: statements.append(sql)
        )
    try:
        assert seeding.ensure_system_actor(connection, created_at=NOW) == ACTOR
        statements.clear()
        assert seeding.ensure_system_actor(connection, created_at=NOW + timedelta(days=1)) == ACTOR
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements
        )
        columns = (
            "id, normalized_email, password_hash, role, status, token_version, "
            "quota_enabled, quota_policy_key, created_at"
        )
        if connection_kind == "sqlite3":
            connection.row_factory = sqlite3.Row
            row = connection.execute(f"SELECT {columns} FROM users WHERE id=?", (ACTOR,)).fetchone()
            row = dict(row) if row is not None else None
        else:
            row = (
                connection.exec_driver_sql(f"SELECT {columns} FROM users WHERE id=?", (ACTOR,))
                .mappings()
                .one_or_none()
            )
        assert row is not None
        assert row["id"] == ACTOR
        assert row["normalized_email"] == "system-case-ingestion-v1@system.invalid"
        assert row["password_hash"] == "!system-case-ingestion-no-login!"
        assert row["role"] == "USER"
        assert row["status"] == "disabled"
        assert row["token_version"] == 0
        assert not row["quota_enabled"]
        assert row["quota_policy_key"] is None
        assert row["created_at"] == NOW.isoformat()
        assert not Argon2PasswordHasher().verify("任意夹具密码", "!system-case-ingestion-no-login!")
        connection.rollback()
    finally:
        connection.close()
        engine.dispose()
    with sqlite3.connect(baseline_db) as check:
        assert check.execute("SELECT 1 FROM users WHERE id=?", (ACTOR,)).fetchone() is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("role", "ADMIN"),
        ("status", "enabled"),
        ("normalized_email", "other@fixture.invalid"),
        ("password_hash", "!other-marker!"),
        ("token_version", 1),
        ("quota_enabled", 1),
        ("quota_policy_key", "fixture-policy"),
        ("id", "other-id"),
    ],
)
def test_card21h_system_actor_conflicts_preserve_identity(
    baseline_db: Path, seeding: Any, field: str, value: Any
) -> None:
    """固定身份任一异值或邮箱被别ID占用均拒绝且不覆盖旧行。"""
    apply_manifest(baseline_db, seeding, approved_manifest())
    with sqlite3.connect(baseline_db) as connection:
        connection.execute(f"UPDATE users SET {field}=? WHERE id=?", (value, ACTOR))
        before = snapshot(connection)
        with pytest.raises(DomainError) as error:
            seeding.ensure_system_actor(connection, created_at=NOW)
        assert error.value.code == "immutable_history"
        assert snapshot(connection) == before


INVALID_MANIFESTS = [
    "missing_approval",
    "unknown_root",
    "unknown_category",
    "unknown_term",
    "unknown_approval",
    "empty_categories",
    "empty_terms",
    "categories_type",
    "terms_type",
    "active_integer",
    "wrong_version",
    "wrong_status",
    "wrong_source",
    "cluster_not_null",
    "empty_definition",
    "id_type",
    "duplicate_category_id",
    "duplicate_category_name",
    "duplicate_term_id",
    "duplicate_normalized_name",
    "stub_id",
    "stub_marker",
    "nonutc",
    "naive",
    "future",
    "changed_hash",
    "hash_type",
    "approver_type",
    "missing_approver",
    "user",
    "disabled",
    "system",
]


@pytest.mark.parametrize("variant", INVALID_MANIFESTS)
def test_card21h_manifest_requires_real_approval(
    baseline_db: Path, seeding: Any, variant: str
) -> None:
    """格式、内容指纹及人类批准人逐项校验，所有失败均零业务写。"""
    manifest = approved_manifest()
    expected = "invalid_config_value"
    if variant == "missing_approval":
        del manifest["approval"]
    elif variant.startswith("unknown_"):
        obj = {
            "root": manifest,
            "category": manifest["categories"][0],
            "term": manifest["terms"][0],
            "approval": manifest["approval"],
        }[variant[8:]]
        obj["unexpected"] = "诱饵密码/token/原文"
    elif variant.startswith("empty_") and variant != "empty_definition":
        manifest[variant[6:]] = []
    elif variant in ("categories_type", "terms_type"):
        manifest[variant[:-5]] = {}
    elif variant == "active_integer":
        manifest["categories"][0]["active"] = 1
    elif variant == "wrong_version":
        manifest["version"] = "wrong"
    elif variant == "wrong_status":
        manifest["terms"][0]["status"] = "CANDIDATE"
    elif variant == "wrong_source":
        manifest["terms"][0]["source"] = "REVIEW"
    elif variant == "cluster_not_null":
        manifest["terms"][0]["cluster_id"] = "fixture-cluster"
    elif variant == "empty_definition":
        manifest["terms"][0]["definition"] = " "
    elif variant == "id_type":
        manifest["categories"][0]["id"] = 42
    elif variant.startswith("duplicate_"):
        target, key = {
            "duplicate_category_id": ("categories", "id"),
            "duplicate_category_name": ("categories", "name"),
            "duplicate_term_id": ("terms", "id"),
            "duplicate_normalized_name": ("terms", "normalized_name"),
        }[variant]
        manifest[target][1][key] = manifest[target][0][key]
    elif variant == "stub_id":
        manifest["terms"][0]["id"] = "dev-stub-fixture"
    elif variant == "stub_marker":
        manifest["terms"][0]["definition"] = "DEV_STUB_ONLY"
    elif variant in ("nonutc", "naive", "future"):
        manifest["approval"]["approved_at"] = {
            "nonutc": "2026-10-12T00:00:00+08:00",
            "naive": "2026-10-12T00:00:00",
            "future": "2027-01-01T00:00:00Z",
        }[variant]
    elif variant == "changed_hash":
        manifest["terms"][0]["definition"] = "修改后未重新审批"
    elif variant == "hash_type":
        manifest["approval"]["content_sha256"] = 123
    elif variant == "approver_type":
        manifest["approval"]["approved_by"] = 1
    elif variant == "missing_approver":
        manifest["approval"]["approved_by"] = "fixture-absent"
        expected = "not_found"
    elif variant in ("user", "disabled"):
        with sqlite3.connect(baseline_db) as connection:
            if variant == "user":
                connection.execute("UPDATE users SET role='USER'")
            else:
                connection.execute("UPDATE users SET status='disabled'")
        expected = "permission_denied"
    elif variant == "system":
        manifest["approval"]["approved_by"] = ACTOR
        expected = "permission_denied"
    if variant not in ("missing_approval", "changed_hash", "hash_type"):
        rehash(manifest)
    with sqlite3.connect(baseline_db) as connection:
        before = snapshot(connection)
        with pytest.raises(DomainError) as error:
            seeding.seed_baseline(connection, manifest, apply=True, now=NOW)
        assert error.value.code == expected
        assert snapshot(connection) == before


def test_card21h_same_manifest_is_no_write(baseline_db: Path, seeding: Any) -> None:
    """完整同值重放必须零DML，批准及创建时间和所有表行集保持。"""
    manifest = approved_manifest()
    first = apply_manifest(baseline_db, seeding, manifest)
    assert first["inserted"] == {"users": 1, "content_categories": 2, "psych_terms": 4}
    with sqlite3.connect(baseline_db) as connection:
        before = snapshot(connection)
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        result = seeding.seed_baseline(
            connection, manifest, apply=True, now=NOW + timedelta(days=1)
        )
        assert result["inserted"] == dict.fromkeys(
            ("users", "content_categories", "psych_terms"), 0
        )
        assert result["existing"] == first["inserted"]
        assert result["manifest_hash"] == manifest["approval"]["content_sha256"]
        assert not any(
            s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements
        )
        assert snapshot(connection) == before


@pytest.mark.parametrize(
    "variant",
    [
        "category_definition",
        "category_active",
        "category_name_id",
        "term_definition",
        "term_normalized_id",
        "term_review",
        "term_candidate",
        "term_rejected",
        "term_merged",
        "term_approved_by",
        "term_approved_at",
        "term_canonical_name",
        "term_cluster",
    ],
)
def test_card21h_conflicting_baseline_rolls_back(
    baseline_db: Path, seeding: Any, variant: str
) -> None:
    """合法清单遇旧行异值整批拒绝，前面的新条目和系统人不得残留。"""
    manifest = approved_manifest()
    apply_manifest(baseline_db, seeding, manifest)
    with sqlite3.connect(baseline_db) as connection:
        connection.execute("DELETE FROM users WHERE id=?", (ACTOR,))
        table, field, value = {
            "category_definition": ("content_categories", "definition", "旧定义"),
            "category_active": ("content_categories", "active", 0),
            "category_name_id": ("content_categories", "id", "fixture-other-category"),
            "term_definition": ("psych_terms", "definition", "旧词义"),
            "term_normalized_id": ("psych_terms", "id", "fixture-other-term"),
            "term_review": ("psych_terms", "source", "REVIEW"),
            "term_candidate": ("psych_terms", "status", "CANDIDATE"),
            "term_rejected": ("psych_terms", "status", "REJECTED"),
            "term_merged": ("psych_terms", "status", "MERGED"),
            "term_approved_by": ("psych_terms", "approved_by", None),
            "term_approved_at": ("psych_terms", "approved_at", "2026-10-11T00:00:00Z"),
            "term_canonical_name": ("psych_terms", "canonical_name", "旧主词名"),
            "term_cluster": ("psych_terms", "cluster_id", "fixture-cluster"),
        }[variant]
        if variant == "term_approved_by":
            connection.execute(
                "INSERT INTO "
                "users(id,normalized_email,password_hash,role,status,token_ve"
                "rsion,quota_enabled,created_at) "
                "VALUES('fixture-other-admin','other@fixture.invalid','!no-login!','ADMIN','enabled',0,0,'2026-10-12T00:00:00Z')"
            )
            value = "fixture-other-admin"
        if variant == "term_cluster":
            connection.execute(
                "INSERT INTO term_clusters(id,representative_name,normalized_key) "
                "VALUES('fixture-cluster','夹具簇','夹具簇')"
            )
        row_id = manifest["categories" if table == "content_categories" else "terms"][0]["id"]
        connection.execute(f"UPDATE {table} SET {field}=? WHERE id=?", (value, row_id))
    extra = deepcopy(manifest["categories"][1])
    extra.update(id="fixture-new-category", name="新夹具类别")
    manifest["categories"].insert(0, extra)
    rehash(manifest)
    with sqlite3.connect(baseline_db) as connection:
        before = snapshot(connection)
    with pytest.raises(DomainError) as error:
        apply_manifest(baseline_db, seeding, manifest)
    assert error.value.code == "immutable_history"
    with sqlite3.connect(baseline_db) as connection:
        assert snapshot(connection) == before


def test_card21h_two_connections_seed_once(baseline_db: Path, seeding: Any) -> None:
    """两条真实写连接竞争同清单，只有一批新增、另一批完整回读。"""
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: apply_manifest(baseline_db, seeding, approved_manifest()), range(2)
            )
        )
    assert sorted(result["inserted"]["users"] for result in results) == [0, 1]
    assert sorted(result["inserted"]["psych_terms"] for result in results) == [0, 4]


@pytest.mark.parametrize("kind", ["sqlite3", "sqlalchemy"])
def test_card21h_system_actor_unique_race_reads_winner(
    baseline_db: Path, seeding: Any, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sqlite3覆盖真实唯一键竞争；SQLAlchemy覆盖提交后精确重放。

    SQLAlchemy不同时持读事务再竞争写锁：R01d探针③已证实该形状会锁冲突。
    两分支均保持同ID、唯一系统人及非领域故障不兜底的契约。
    """
    barrier = Barrier(2)
    original = seeding._identity

    def synchronized(connection: Any) -> bool:
        """只同步两条连接第一次空读取，让真实INSERT走唯一键竞争。"""
        found = original(connection)
        if not found:
            barrier.wait(timeout=10)
        return found

    engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")

    def ensure(_: int) -> str:
        """由连接上下文提交自己的插入，保证另一个连接能够回读胜者。"""
        if kind == "sqlite3":
            connection = sqlite3.connect(baseline_db, timeout=10)
            try:
                result = seeding.ensure_system_actor(connection, created_at=NOW)
                connection.commit()
                return result
            finally:
                connection.close()
        with engine.begin() as connection:
            return seeding.ensure_system_actor(connection, created_at=NOW)

    try:
        if kind == "sqlite3":
            monkeypatch.setattr(seeding, "_identity", synchronized)
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(ensure, range(2)))
        else:
            # 首连接提交后保持打开，确保第二次调用使用另一条真实物理连接。
            with engine.connect() as first:
                first.begin()
                first_id = seeding.ensure_system_actor(first, created_at=NOW)
                first.commit()
                statements: list[str] = []
                event.listen(
                    engine,
                    "before_cursor_execute",
                    lambda c, cur, sql, *rest: statements.append(sql),
                )
                with engine.begin() as second:
                    statements.clear()
                    second_id = seeding.ensure_system_actor(second, created_at=NOW)
                    assert any(sql.lstrip().upper().startswith("SELECT") for sql in statements)
                    assert not any(
                        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                        for sql in statements
                    )
                results = [first_id, second_id]
        assert results == [ACTOR, ACTOR]
        with sqlite3.connect(baseline_db) as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM users WHERE id=?", (ACTOR,)
            ).fetchone() == (1,)
    finally:
        engine.dispose()


def test_card21h_seed_sqlalchemy_uses_caller_transaction(baseline_db: Path, seeding: Any) -> None:
    """SQLAlchemy已有事务内播种不另发BEGIN，调用方回滚后三表均无新增。"""
    engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")
    with sqlite3.connect(baseline_db) as check:
        before = snapshot(check)
    statements: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, *rest: statements.append(sql))
    try:
        with engine.connect() as connection:
            connection.begin()
            # 仅录制仓储函数区间，排除生产工厂替调用方发送的BEGIN。
            statements.clear()
            result = seeding.seed_baseline(connection, approved_manifest(), apply=True, now=NOW)
            assert result["inserted"] == {"users": 1, "content_categories": 2, "psych_terms": 4}
            assert any(sql.lstrip().upper().startswith("INSERT") for sql in statements)
            assert not any(
                sql.lstrip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK"))
                for sql in statements
            )
            connection.rollback()
        with sqlite3.connect(baseline_db) as check:
            assert snapshot(check) == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("failure", ["driver", "value_error"])
def test_card21h_driver_failure_stays_internal_and_rolls_back(
    baseline_db: Path, seeding: Any, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实驱动中途故障与未知ValueError保持异常类型，调用方回滚全批。"""
    if failure == "driver":
        with sqlite3.connect(baseline_db) as connection:
            connection.execute(
                "CREATE TRIGGER fixture_fail BEFORE INSERT ON psych_terms "
                "BEGIN SELECT RAISE(ABORT,'诱饵密码/token/原文'); END"
            )
        error_type = sqlite3.IntegrityError
    else:
        original = seeding.ensure_system_actor

        def fail_after_actor(connection: Any, *, created_at: datetime) -> str:
            """在真实系统人写入后模拟非领域故障。"""
            original(connection, created_at=created_at)
            raise ValueError("诱饵密码/token/原文")

        monkeypatch.setattr(seeding, "ensure_system_actor", fail_after_actor)
        error_type = ValueError
    with sqlite3.connect(baseline_db) as connection:
        before = snapshot(connection)
    with pytest.raises(error_type):
        apply_manifest(baseline_db, seeding, approved_manifest())
    with sqlite3.connect(baseline_db) as connection:
        assert snapshot(connection) == before


class FixtureClock:
    """离线固定UTC钟，用于真实Agent保存和批准时间断言。"""

    def now(self) -> datetime:
        """返回测试时刻，不改真实系统时间。"""
        return NOW


class FixtureLLM:
    """只替代外部模型返回，Agent与仓储全部执行生产逻辑。"""

    def __init__(self, variant: str = "valid", *, labels: bool = True) -> None:
        """选择模型越界形状或初始无标签历史分析。"""
        self.variant = variant
        self.labels = labels
        self.inputs: list[dict[str, Any]] = []

    def generate_metered(self, messages: Any, schema: Any, task_type: str, request_id: str) -> Any:
        """读取真实提示的案例定位，返回确定性外部分析结构。"""
        payload = json.loads(messages[1].content)
        self.inputs.append(payload)
        evidence = {"kind": "METADATA", "source_id": payload["case_id"], "field": "title"}
        if self.variant == "bad_evidence":
            evidence["source_id"] = "fixture-missing-source"
        output = {
            "summary": "夹具分析",
            "conclusions": [{"text": "夹具结论", "confidence": 0.8, "evidence": [evidence]}],
            "categories": [],
            "term_labels": [],
        }
        if self.labels:
            output["categories"] = [
                {
                    "category_id": "fixture-category-0"
                    if self.variant != "unknown_category"
                    else "fixture-unknown-category",
                    "confidence": 0.8,
                    "evidence": [evidence],
                }
            ]
            output["term_labels"] = [
                {
                    "term_id": "fixture-term-0"
                    if self.variant != "inactive_term"
                    else "fixture-inactive-term",
                    "confidence": 0.8,
                    "evidence": [evidence],
                }
            ]
        return SimpleNamespace(output=schema.model_validate(output))


def populate_case_shape(target: Path) -> None:
    """复刻20/142/36/313真实字段形状，不复制正式文本或虚构FAILED分析。"""
    engine = create_db_engine(f"sqlite:///{target.as_posix()}")
    with engine.begin() as connection:
        for i in range(20):
            connection.execute(
                Base.metadata.tables["video_cases"]
                .insert()
                .values(
                    id=f"fixture-case-{i}",
                    platform="bilibili",
                    external_id=f"fixture-external-{i}",
                    canonical_url=f"https://fixture.invalid/{i}",
                    title=f"夹具案例{i}",
                    collected_at=NOW,
                    content_hash=f"fixture-hash-{i}",
                )
            )
        for table, count in (
            ("video_tags", 142),
            ("video_comments", 36),
            ("transcript_segments", 313),
        ):
            for i in range(count):
                values: dict[str, Any] = {"case_id": f"fixture-case-{i % 20}"}
                if table == "video_tags":
                    values.update(tag=f"夹具标签{i}", normalized_tag=f"夹具标签{i}")
                elif table == "video_comments":
                    values.update(
                        id=f"fixture-comment-{i}",
                        external_comment_id=f"ext-{i}",
                        content="夹具评论",
                        like_count=0,
                        collected_at=NOW,
                    )
                else:
                    values.update(
                        id=f"fixture-segment-{i}",
                        seq=i,
                        start_ms=i * 100,
                        end_ms=i * 100 + 100,
                        text="夹具字幕",
                        source="manual",
                    )
                connection.execute(Base.metadata.tables[table].insert().values(**values))
    factory = create_session_factory(engine)
    agent = PsychologyAnalysisAgent(
        AnalysisRepository(factory), FixtureLLM(labels=False), FixtureClock()
    )
    for i in range(15):
        agent.analyze(
            AnalyzeCaseCommand(
                case_id=f"fixture-case-{i}",
                expected_revision=1,
                job_id=f"fixture-history-job-{i}",
                idempotency_key=f"fixture-history-{i}",
            )
        )
    engine.dispose()


def test_card21h_seed_populates_active_analysis_options(baseline_db: Path, seeding: Any) -> None:
    """按清单播种后真实分析输入完整可用，所有其它表、物理对象及15个current保持。"""
    populate_case_shape(baseline_db)
    with sqlite3.connect(baseline_db) as connection:
        before = snapshot(connection)
        objects = connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY name"
        ).fetchall()
        # 40/208沿用卡12冻结算法：业务表不含迁移表，名称包括嵌入DDL的约束。
        engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")
        try:
            inspector = sa_inspect(engine)
            tables = set(inspector.get_table_names()) - {"alembic_version"}
            names: set[str] = set()
            counts: Counter[str] = Counter()
            for table in sorted(tables):
                names.add(inspector.get_pk_constraint(table)["name"])
                counts["PK"] += 1
                for constraint in inspector.get_unique_constraints(table):
                    names.add(constraint["name"])
                    counts["UQ"] += 1
                for index in inspector.get_indexes(table):
                    names.add(index["name"])
                    counts["UQ" if index.get("unique") else "IX"] += 1
                for constraint in inspector.get_check_constraints(table):
                    names.add(constraint["name"])
                    counts["CK"] += 1
                for constraint in inspector.get_foreign_keys(table):
                    names.add(constraint["name"])
                    counts["FK"] += 1
            assert len(tables) == 40
            assert counts == Counter({"PK": 40, "UQ": 35, "IX": 26, "CK": 23, "FK": 84})
            assert len(names) == 208
            assert len(Base.metadata.tables) == 40
            assert set(before) - {"alembic_version"} == tables
        finally:
            engine.dispose()
        assert [len(before[t]) for t in real_data.TABLES] == [20, 142, 36, 313]
        assert len(before["case_analyses"]) == 15
    manifest = approved_manifest()
    result = apply_manifest(baseline_db, seeding, manifest)
    assert result["inserted"] == {"users": 1, "content_categories": 2, "psych_terms": 4}
    with sqlite3.connect(baseline_db) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
            real_data.HEAD,
        )
        assert (
            connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()
            == objects
        )
        after = snapshot(connection)
        assert {
            t: r
            for t, r in after.items()
            if t not in ("users", "content_categories", "psych_terms")
        } == {
            t: r
            for t, r in before.items()
            if t not in ("users", "content_categories", "psych_terms")
        }
        assert connection.execute(
            "SELECT "
            "canonical_name,normalized_name,definition,status,source,clus"
            "ter_id,approved_by FROM psych_terms ORDER BY id"
        ).fetchall() == [
            (
                t["canonical_name"],
                t["normalized_name"],
                t["definition"],
                "ACTIVE",
                "SEED",
                None,
                "fixture-admin",
            )
            for t in manifest["terms"]
        ]
    engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")
    try:
        factory = create_session_factory(engine)
        repository = AnalysisRepository(factory)
        options = repository.load_analysis_input("fixture-case-15", 1)
        assert [(c.category_id, c.name, c.definition) for c in options.active_categories] == [
            (c["id"], c["name"], c["definition"]) for c in manifest["categories"]
        ]
        assert [(t.term_id, t.canonical_name, t.definition) for t in options.active_terms] == [
            (t["id"], t["canonical_name"], t["definition"]) for t in manifest["terms"]
        ]
        assert sum(valid for _, _, valid in real_data._analysis_cases(factory)) == 15
        llm = FixtureLLM()
        result = PsychologyAnalysisAgent(repository, llm, FixtureClock()).analyze(
            AnalyzeCaseCommand(
                case_id="fixture-case-15",
                expected_revision=1,
                job_id="fixture-baseline-valid-job",
                idempotency_key="fixture-baseline-valid",
            )
        )
        assert result.current_analysis_id == result.analysis_id
        assert len(llm.inputs[0]["active_terms"]) == 4
        with sqlite3.connect(baseline_db) as connection:
            assert connection.execute("SELECT COUNT(*) FROM case_categories").fetchone() == (1,)
            assert connection.execute("SELECT COUNT(*) FROM case_term_labels").fetchone() == (1,)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "variant,code",
    [
        ("unknown_category", "inactive_content_category"),
        ("inactive_term", "inactive_analysis_term"),
        ("bad_evidence", "invalid_analysis_evidence"),
    ],
)
def test_card21h_analysis_keeps_existing_validation(
    baseline_db: Path, seeding: Any, variant: str, code: str
) -> None:
    """合法基线不放宽越界类别、未ACTIVE词和错误证据的原有码校验。"""
    populate_case_shape(baseline_db)
    apply_manifest(baseline_db, seeding, approved_manifest())
    with sqlite3.connect(baseline_db) as connection:
        connection.execute(
            "INSERT INTO psych_terms(id,canonical_name,normalized_name,definition,status,source) "
            "VALUES('fixture-inactive-term','未审核夹具词','未审核夹具词','测试','CANDIDATE','SEED')"
        )
        before = snapshot(connection)
    engine = create_db_engine(f"sqlite:///{baseline_db.as_posix()}")
    try:
        agent = PsychologyAnalysisAgent(
            AnalysisRepository(create_session_factory(engine)), FixtureLLM(variant), FixtureClock()
        )
        with pytest.raises(DomainError) as error:
            agent.analyze(
                AnalyzeCaseCommand(
                    case_id="fixture-case-15",
                    expected_revision=1,
                    job_id="fixture-invalid-job",
                    idempotency_key="fixture-invalid",
                )
            )
        assert error.value.code == code
        with sqlite3.connect(baseline_db) as connection:
            assert snapshot(connection) == before
    finally:
        engine.dispose()
