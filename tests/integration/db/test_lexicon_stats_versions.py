"""卡02b冻结输入、贡献、快照、统计和候选版本共存验证。"""

from __future__ import annotations

import json

from sqlalchemy import inspect, text

from tests.integration.db.test_lexicon_stats_helpers import (
    A1,
    A2,
    A3,
    CANDIDATE1,
    CANDIDATE2,
    CONTRIB1,
    CONTRIB2,
    CONTRIB3,
    INPUT1,
    INPUT2,
    INPUT3,
    R2,
    R3,
    RUN1,
    RUN2,
    STAMP,
    STATS1,
    STATS2,
    V1,
    V2,
    V3,
    WEEK_1,
    WEEK_2,
    LexiconRows,
    candidate,
    cluster,
    contribution,
    contribution_set,
    snapshot,
    statistics_case,
    statistics_set,
    uid,
    weekly_input,
    weekly_run,
)


def test_weekly_inputs_preserve_full_payload_and_zero_failed_samples(
    lexicon_rows: LexiconRows,
) -> None:
    """锁定前PENDING空值可存，三类输入完整载荷和状态均保留。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert(
        "weekly_lexicon_runs",
        weekly_run(
            status="PENDING",
            source_case_count=None,
            input_manifest_hash=None,
            input_locked_at=None,
            started_at=None,
            finished_at=None,
        ),
    )
    with lexicon_rows.engine.connect() as connection:
        assert tuple(
            connection.execute(
                text(
                    "SELECT source_case_count,input_manifest_hash,input_locked_at,started_at "
                    "FROM weekly_lexicon_runs"
                )
            ).one()
        ) == (None, None, None, None)
    payloads = [
        {
            "title": "正常",
            "tags": ["标签"],
            "transcript": "正文",
            "comments": ["评论"],
            "categories": ["分类"],
            "evidence": {"segment": 1},
        },
        {
            "title": "零提取",
            "tags": [],
            "transcript": "无心理词",
            "comments": [],
            "categories": ["分类"],
            "evidence": {},
        },
        {
            "title": "失败",
            "tags": ["标签"],
            "transcript": "输入仍保留",
            "comments": ["评论"],
            "categories": ["分类"],
            "evidence": {"segment": 2},
        },
    ]
    rows = []
    for input_id, case, revision, analysis, status, error, payload in zip(
        (INPUT1, INPUT2, INPUT3),
        (V1, V2, V3),
        (uid(30), R2, R3),
        (A1, A2, A3),
        ("SUCCESS", "SUCCESS", "FAILED"),
        (None, None, "model failed"),
        payloads,
        strict=True,
    ):
        rows.append(
            (
                "weekly_run_inputs",
                weekly_input(
                    id=input_id,
                    case_id=case,
                    case_revision_id=revision,
                    analysis_id=analysis,
                    input_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    input_hash=f"hash-{input_id}",
                    status=status,
                    error=error,
                ),
            )
        )
    lexicon_rows.insert_many(rows)
    with lexicon_rows.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE weekly_lexicon_runs SET source_case_count=3,"
                "input_manifest_hash='locked-hash',input_locked_at=:stamp WHERE id=:run"
            ),
            {"stamp": STAMP, "run": RUN1},
        )
    stored = lexicon_rows.rows("weekly_run_inputs", "input_json,status,error")
    assert [json.loads(item[0]) for item in stored] == payloads
    assert [(item[1], item[2]) for item in stored] == [
        ("SUCCESS", None),
        ("SUCCESS", None),
        ("FAILED", "model failed"),
    ]
    with lexicon_rows.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT source_case_count FROM weekly_lexicon_runs")
            ).scalar_one()
            == 3
        )


def test_weekly_run_and_input_uniques(lexicon_rows: LexiconRows) -> None:
    """周任务按周/流水线唯一，输入按run/case唯一且可换流水线。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert("weekly_lexicon_runs", weekly_run())
    lexicon_rows.reject("weekly_lexicon_runs", weekly_run(id=uid(400)))
    lexicon_rows.insert("weekly_lexicon_runs", weekly_run(id=RUN2, pipeline_version="v2"))
    lexicon_rows.insert("weekly_run_inputs", weekly_input())
    lexicon_rows.reject("weekly_run_inputs", weekly_input(id=uid(401), input_hash="other"))
    assert lexicon_rows.count("weekly_lexicon_runs") == 2
    assert lexicon_rows.count("weekly_run_inputs") == 1


def test_snapshot_revisions_and_zero_bucket_coexist(lexicon_rows: LexiconRows) -> None:
    """同簇同周不同统计修订及零周桶共存，旧二列唯一键不存在。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert("term_clusters", cluster())
    lexicon_rows.insert_many(
        [
            ("term_frequency_snapshots", snapshot()),
            (
                "term_frequency_snapshots",
                snapshot(id=uid(121), stats_revision=2, occurrence_count=1),
            ),
            (
                "term_frequency_snapshots",
                snapshot(id=uid(122), week_start=WEEK_2, occurrence_count=0, document_count=0),
            ),
        ]
    )
    lexicon_rows.reject("term_frequency_snapshots", snapshot(id=uid(123), stats_revision=1))
    assert lexicon_rows.rows(
        "term_frequency_snapshots", "week_start,stats_revision,occurrence_count,document_count"
    ) == [(WEEK_1, 1, 2, 1), (WEEK_1, 2, 1, 1), (WEEK_2, 1, 0, 0)]
    uniques = {
        item["name"]: item["column_names"]
        for item in inspect(lexicon_rows.engine).get_unique_constraints("term_frequency_snapshots")
    }
    assert uniques == {
        "uq_term_frequency_snapshots_cluster_id_week_st_1127c2eec88afa73": [
            "cluster_id",
            "week_start",
            "stats_revision",
        ],
        "uq_term_frequency_snapshots_id_cluster_id_week_start": ["id", "cluster_id", "week_start"],
    }
    assert ["cluster_id", "week_start"] not in uniques.values()


def test_statistics_revision_and_complete_contribution_selection(lexicon_rows: LexiconRows) -> None:
    """A=2/1/0完整贡献版与各自统计集合共存并按精确ID选取。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("weekly_lexicon_runs", weekly_run()),
            ("term_clusters", cluster()),
            ("weekly_run_inputs", weekly_input()),
        ]
    )
    sets = [
        contribution_set(id=CONTRIB1, revision_no=1),
        contribution_set(id=CONTRIB2, revision_no=2, supersedes_set_id=CONTRIB1),
        contribution_set(id=CONTRIB3, revision_no=3, supersedes_set_id=CONTRIB2),
    ]
    lexicon_rows.insert_many(("contribution_sets", item) for item in sets)
    for number, (set_id, value) in enumerate(
        ((CONTRIB1, 2), (CONTRIB2, 1), (CONTRIB3, 0)), start=410
    ):
        lexicon_rows.insert(
            "frequency_contributions",
            contribution(
                id=uid(number),
                contribution_set_id=set_id,
                occurrence_count=value,
                document_present=int(value > 0),
            ),
        )
    stats_ids = (STATS1, STATS2, uid(132))
    for revision, stats_id in enumerate(stats_ids, start=1):
        lexicon_rows.insert(
            "statistics_sets",
            statistics_set(
                id=stats_id, stats_revision=revision, manifest_hash=f"manifest-{revision}"
            ),
        )
        lexicon_rows.insert(
            "statistics_set_cases",
            statistics_case(
                statistics_set_id=stats_id,
                contribution_set_id=(CONTRIB1, CONTRIB2, CONTRIB3)[revision - 1],
            ),
        )
    lexicon_rows.insert(
        "statistics_sets",
        statistics_set(id=uid(133), stats_revision=4, status="BUILDING", manifest_hash=None),
    )
    lexicon_rows.reject("statistics_sets", statistics_set(id=uid(134), stats_revision=1))
    lexicon_rows.reject("statistics_set_cases", statistics_case(contribution_set_id=CONTRIB2))
    with lexicon_rows.engine.connect() as connection:
        selected = [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT ssc.contribution_set_id,fc.occurrence_count "
                    "FROM statistics_set_cases ssc JOIN frequency_contributions fc "
                    "ON fc.contribution_set_id=ssc.contribution_set_id "
                    "ORDER BY fc.occurrence_count DESC"
                )
            )
        ]
    assert selected == [(CONTRIB1, 2), (CONTRIB2, 1), (CONTRIB3, 0)]


def test_candidates_reference_distinct_statistics_versions(lexicon_rows: LexiconRows) -> None:
    """旧新候选精确引用各自统计集合并用supersedes串联。"""
    lexicon_rows.seed_base()
    lexicon_rows.seed_lexicon()
    assert lexicon_rows.rows(
        "lexicon_candidates", "id,statistics_set_id,supersedes_candidate_id"
    ) == [(CANDIDATE1, STATS1, None), (CANDIDATE2, STATS2, CANDIDATE1)]
    lexicon_rows.reject("lexicon_candidates", candidate(id=uid(420)))
    lexicon_rows.reject(
        "lexicon_candidates", candidate(id=uid(421), run_id=RUN2, statistics_set_id=None)
    )
    assert lexicon_rows.count("lexicon_candidates") == 2
    uniques = {
        item["name"]: item["column_names"]
        for item in inspect(lexicon_rows.engine).get_unique_constraints("lexicon_candidates")
    }
    assert uniques["uq_lexicon_candidates_run_id_cluster_id_statistics_set_id"] == [
        "run_id",
        "cluster_id",
        "statistics_set_id",
    ]
    assert uniques["uq_lexicon_candidates_id_statistics_set_id"] == ["id", "statistics_set_id"]
