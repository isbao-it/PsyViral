"""卡03a四周热度查询的固定规模性能验收。"""

from __future__ import annotations

import hashlib
import json
import platform
import sqlite3
import statistics
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.repositories import LexiconRepository
from tests.integration.repositories.conftest import RepositoryRows


def _seed_performance_graph(engine: Engine, rows: RepositoryRows) -> None:
    """建立1万案例贡献、四周800快照和200个ACTIVE词的固定数据图。"""
    rows.user("perf-user")
    rows.insert(
        "job_runs",
        id="perf-job",
        job_type="WEEKLY",
        idempotency_key="perf-job-key",
        status="SUCCESS",
        scheduled_for=datetime(2026, 9, 7, tzinfo=UTC),
        attempt=1,
    )
    rows.insert(
        "weekly_lexicon_runs",
        id="perf-run",
        week_start=datetime(2026, 9, 7, tzinfo=UTC),
        week_end=datetime(2026, 9, 14, tzinfo=UTC),
        pipeline_version="perf-v1",
        status="SUCCESS",
    )
    window_end = datetime(2026, 9, 14, tzinfo=UTC)
    rows.insert(
        "statistics_sets",
        id="perf-set",
        run_id="perf-run",
        window_start=window_end - timedelta(days=28),
        window_end=window_end,
        stats_revision=1,
        eligibility_revision=1,
        rules_json="{}",
        manifest_hash="f" * 64,
        status="PUBLISHED",
    )

    clusters = [
        {
            "id": f"perf-cluster-{index:03d}",
            "representative_name": f"词-{index:03d}",
            "normalized_key": f"词-{index:03d}",
        }
        for index in range(200)
    ]
    terms = [
        {
            "id": f"perf-term-{index:03d}",
            "canonical_name": f"词-{index:03d}",
            "normalized_name": f"词-{index:03d}",
            "definition": "性能测试正式词",
            "status": "ACTIVE",
            "source": "SEED",
            "cluster_id": f"perf-cluster-{index:03d}",
            "approved_at": datetime(2026, 8, 1, tzinfo=UTC),
            "approved_by": "perf-user",
        }
        for index in range(200)
    ]
    cases = [
        {
            "id": f"perf-case-{index:05d}",
            "platform": "bilibili",
            "external_id": f"perf-external-{index:05d}",
            "canonical_url": f"https://example.invalid/perf/{index:05d}",
            "title": f"性能案例-{index:05d}",
            "collected_at": datetime(2026, 9, 7, tzinfo=UTC),
        }
        for index in range(10_000)
    ]
    revisions = [
        {
            "id": f"perf-revision-{index:05d}",
            "case_id": f"perf-case-{index:05d}",
            "revision_no": 1,
            "before_json": "{}",
            "after_json": "{}",
            "reason": "性能测试基线",
            "actor_user_id": "perf-user",
        }
        for index in range(10_000)
    ]
    analyses = [
        {
            "id": f"perf-analysis-{index:05d}",
            "case_id": f"perf-case-{index:05d}",
            "summary": "摘要",
            "psychology_json": "{}",
            "evidence_json": "{}",
            "model_provider": "fake",
            "model_name": "fake",
            "prompt_version": "perf-v1",
            "input_hash": f"hash-{index:05d}",
            "version_no": 1,
            "source_case_revision": 1,
            "status": "SUCCESS",
            "job_id": "perf-job",
        }
        for index in range(10_000)
    ]
    inputs = [
        {
            "id": f"perf-input-{index:05d}",
            "run_id": "perf-run",
            "case_id": f"perf-case-{index:05d}",
            "case_revision_id": f"perf-revision-{index:05d}",
            "analysis_id": f"perf-analysis-{index:05d}",
            "input_json": "{}",
            "input_hash": f"input-hash-{index:05d}",
            "status": "SUCCESS",
        }
        for index in range(10_000)
    ]
    contribution_sets = [
        {
            "id": f"perf-contribution-set-{index:05d}",
            "case_id": f"perf-case-{index:05d}",
            "week_start": datetime(2026, 8, 17, tzinfo=UTC) + timedelta(days=7 * (index % 4)),
            "revision_no": 1,
            "input_item_id": f"perf-input-{index:05d}",
            "source_analysis_id": f"perf-analysis-{index:05d}",
            "normalization_json": "{}",
            "status": "READY",
        }
        for index in range(10_000)
    ]
    contributions = [
        {
            "id": f"perf-contribution-{index:05d}",
            "contribution_set_id": f"perf-contribution-set-{index:05d}",
            "case_id": f"perf-case-{index:05d}",
            "cluster_id": f"perf-cluster-{index % 200:03d}",
            "week_start": datetime(2026, 8, 17, tzinfo=UTC) + timedelta(days=7 * (index % 4)),
            "occurrence_count": 1,
            "document_present": 1,
            "source_analysis_id": f"perf-analysis-{index:05d}",
        }
        for index in range(10_000)
    ]
    set_cases = [
        {
            "statistics_set_id": "perf-set",
            "case_id": f"perf-case-{index:05d}",
            "week_start": datetime(2026, 8, 17, tzinfo=UTC) + timedelta(days=7 * (index % 4)),
            "contribution_set_id": f"perf-contribution-set-{index:05d}",
            "eligible": 1,
            "exclusion_reason": None,
        }
        for index in range(10_000)
    ]
    snapshots = []
    links = []
    for cluster_index in range(200):
        for week_index in range(4):
            week_start = datetime(2026, 8, 17, tzinfo=UTC) + timedelta(days=7 * week_index)
            snapshot_id = f"perf-snapshot-{cluster_index:03d}-{week_index}"
            snapshots.append(
                {
                    "id": snapshot_id,
                    "cluster_id": f"perf-cluster-{cluster_index:03d}",
                    "week_start": week_start,
                    "occurrence_count": 13,
                    "document_count": 13,
                    "representative_name": f"词-{cluster_index:03d}",
                    "computed_at": window_end,
                    "stats_revision": 1,
                    "eligibility_revision": 1,
                }
            )
            links.append(
                {
                    "statistics_set_id": "perf-set",
                    "cluster_id": f"perf-cluster-{cluster_index:03d}",
                    "week_start": week_start,
                    "snapshot_id": snapshot_id,
                }
            )

    def insert_many(connection: object, table: str, values: list[dict[str, object]]) -> None:
        values = [
            {
                column: value.isoformat() if isinstance(value, datetime) else value
                for column, value in row.items()
            }
            for row in values
        ]
        columns = ", ".join(values[0])
        bindings = ", ".join(f":{column}" for column in values[0])
        connection.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({bindings})"), values)

    with engine.begin() as connection:
        insert_many(connection, "term_clusters", clusters)
        insert_many(connection, "psych_terms", terms)
        insert_many(connection, "video_cases", cases)
        insert_many(connection, "case_revisions", revisions)
        insert_many(connection, "case_analyses", analyses)
        insert_many(connection, "weekly_run_inputs", inputs)
        insert_many(connection, "contribution_sets", contribution_sets)
        insert_many(connection, "frequency_contributions", contributions)
        insert_many(connection, "statistics_set_cases", set_cases)
        insert_many(connection, "term_frequency_snapshots", snapshots)
        insert_many(connection, "statistics_set_snapshots", links)


def test_four_week_heat_for_10000_cases_has_median_under_100_ms(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """1万案例数据上预热后20次查询的中位数必须严格小于100毫秒。"""
    _seed_performance_graph(repository_db, repository_rows)
    repository = LexiconRepository(repository_factory)
    now = datetime(2026, 9, 17, 12, tzinfo=UTC)

    for _ in range(3):
        repository.aggregate_four_week_heat(now)

    durations_ms: list[float] = []
    hashes: list[str] = []
    for _ in range(20):
        started = time.perf_counter_ns()
        result = repository.aggregate_four_week_heat(now)
        durations_ms.append((time.perf_counter_ns() - started) / 1_000_000)
        payload = [item.model_dump(mode="json") for item in result]
        hashes.append(hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())

    plan_sql = """
        EXPLAIN QUERY PLAN
        SELECT p.id, coalesce(h.occurrence_count, 0), coalesce(h.document_count, 0)
        FROM psych_terms AS p
        LEFT JOIN (
          SELECT l.cluster_id,
                 sum(s.occurrence_count) AS occurrence_count,
                 sum(s.document_count) AS document_count
          FROM statistics_set_snapshots AS l
          JOIN term_frequency_snapshots AS s ON s.id = l.snapshot_id
          WHERE l.statistics_set_id = 'perf-set'
          GROUP BY l.cluster_id
        ) AS h ON h.cluster_id = p.cluster_id
        WHERE p.status = 'ACTIVE' AND p.approved_at IS NOT NULL
        ORDER BY p.id
    """
    with repository_db.connect() as connection:
        query_plan = [tuple(row) for row in connection.execute(text(plan_sql))]

    database_path = Path(str(repository_db.url.database))
    median_ms = statistics.median(durations_ms)
    print(f"PERF_TIMES_MS={','.join(f'{value:.6f}' for value in durations_ms)}")
    print(f"PERF_MEDIAN_MS={median_ms:.6f}")
    print(f"PERF_RESULT_HASH={hashes[0]}")
    print(f"PERF_QUERY_PLAN={query_plan}")
    print(
        "PERF_ENV="
        f"os={platform.platform()};python={platform.python_version()};sqlite={sqlite3.sqlite_version};"
        f"db_bytes={database_path.stat().st_size};cases=10000;contributions=10000;"
        "weeks=4;active_terms=200;snapshots=800"
    )

    assert len(set(hashes)) == 1
    assert len(result) == 200
    assert all((item.occurrence_count, item.document_count) == (52, 52) for item in result)
    assert median_ms < 100
