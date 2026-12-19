"""卡02b真SQLite唯一键、CHECK、复合FK和必填约束。"""

from __future__ import annotations

import re
from typing import Any

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.integration.db.test_lexicon_stats_helpers import (
    A2,
    CANDIDATE1,
    CANDIDATE2,
    CLUSTER2,
    CONTRIB2,
    INPUT2,
    R2,
    RUN2,
    STAMP,
    STATS1,
    STATS2,
    TERM1,
    TERM2,
    U1,
    V2,
    WEEK_2,
    LexiconRows,
    cluster,
    cluster_member,
    contribution,
    contribution_set,
    extraction,
    review,
    snapshot,
    statistics_set,
    statistics_snapshot,
    term,
    uid,
    weekly_input,
    weekly_run,
)


def _constraint_map(engine: Engine, table: str) -> dict[str, Any]:
    """返回表的PK、UNIQUE、CHECK与FK结构。"""
    inspector = inspect(engine)
    pk = inspector.get_pk_constraint(table)
    return {
        "pk": {pk["name"]: pk["constrained_columns"]},
        "unique": {
            item["name"]: item["column_names"] for item in inspector.get_unique_constraints(table)
        },
        "checks": {
            item["name"]: item["sqltext"] for item in inspector.get_check_constraints(table)
        },
        "foreign_keys": {
            item["name"]: (
                item["constrained_columns"],
                item["referred_table"],
                item["referred_columns"],
                item["options"].get("ondelete"),
            )
            for item in inspector.get_foreign_keys(table)
        },
    }


def test_active_terms_require_approval(lexicon_rows: LexiconRows) -> None:
    """ACTIVE的两类来源均须真实批准时间和用户，其他状态可留空。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert("term_clusters", cluster())
    number = 300
    for source in ("SEED", "REVIEW"):
        for approved_at, approved_by in ((None, U1), (STAMP, None), (None, None)):
            number += 1
            lexicon_rows.reject(
                "psych_terms",
                term(
                    id=uid(number),
                    canonical_name=f"非法{number}",
                    normalized_name=f"非法{number}",
                    source=source,
                    approved_at=approved_at,
                    approved_by=approved_by,
                ),
                "ck_psych_terms_active_approved",
            )
        number += 1
        lexicon_rows.insert(
            "psych_terms",
            term(
                id=uid(number),
                canonical_name=f"合法{number}",
                normalized_name=f"合法{number}",
                source=source,
            ),
        )
    lexicon_rows.insert(
        "psych_terms",
        term(
            id=uid(310),
            canonical_name="候选",
            normalized_name="候选",
            status="CANDIDATE",
            approved_at=None,
            approved_by=None,
        ),
    )
    lexicon_rows.insert(
        "psych_terms",
        term(
            id=uid(311), canonical_name="无簇正式词", normalized_name="无簇正式词", cluster_id=None
        ),
    )
    assert lexicon_rows.count("psych_terms") == 4


def test_term_synonym_and_cluster_member_uniques(lexicon_rows: LexiconRows) -> None:
    """主词、同义词全局唯一，成员复合PK/UQ及两个PK成员必填。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("term_clusters", cluster()),
            (
                "term_clusters",
                cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
            ),
            ("psych_terms", term()),
            (
                "psych_terms",
                term(id=TERM2, canonical_name="稀缺", normalized_name="稀缺", cluster_id=CLUSTER2),
            ),
        ]
    )
    lexicon_rows.reject(
        "psych_terms", term(id=uid(320), canonical_name="重复", normalized_name="好奇")
    )
    synonym = {"id": uid(321), "term_id": TERM1, "alias": "好奇心", "normalized_alias": "好奇心"}
    lexicon_rows.insert("psych_synonyms", synonym)
    lexicon_rows.reject(
        "psych_synonyms", synonym | {"id": uid(322), "term_id": TERM2, "alias": "求知"}
    )
    lexicon_rows.insert("term_cluster_members", cluster_member())
    lexicon_rows.reject("term_cluster_members", cluster_member(surface_form="另一个表面词"))
    for column in ("cluster_id", "normalized_form"):
        lexicon_rows.reject("term_cluster_members", cluster_member(**{column: None}))
    constraints = _constraint_map(lexicon_rows.engine, "term_cluster_members")
    assert constraints["pk"] == {"pk_term_cluster_members": ["cluster_id", "normalized_form"]}
    assert constraints["unique"] == {
        "uq_term_cluster_members_cluster_id_normalized_form": ["cluster_id", "normalized_form"]
    }
    assert "id" not in {
        item["name"] for item in inspect(lexicon_rows.engine).get_columns("term_cluster_members")
    }


def test_extraction_input_composite_fk_and_not_null(lexicon_rows: LexiconRows) -> None:
    """提取行的输入ID、run和case必须共同匹配冻结输入项。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("weekly_lexicon_runs", weekly_run()),
            ("weekly_lexicon_runs", weekly_run(id=RUN2, pipeline_version="v2")),
            ("weekly_run_inputs", weekly_input()),
            (
                "weekly_run_inputs",
                weekly_input(
                    id=INPUT2,
                    run_id=RUN2,
                    case_id=V2,
                    case_revision_id=R2,
                    analysis_id=A2,
                    input_hash="input-2",
                ),
            ),
        ]
    )
    lexicon_rows.insert("raw_term_extractions", extraction())
    lexicon_rows.reject("raw_term_extractions", extraction(id=uid(331), run_id=RUN2))
    lexicon_rows.reject("raw_term_extractions", extraction(id=uid(332), case_id=V2))
    lexicon_rows.reject("raw_term_extractions", extraction(id=uid(333), input_item_id=None))
    fk = _constraint_map(lexicon_rows.engine, "raw_term_extractions")["foreign_keys"][
        "fk_raw_term_extractions_input_item_id_run_id_c_90331b93c6f68932"
    ]
    assert fk == (
        ["input_item_id", "run_id", "case_id"],
        "weekly_run_inputs",
        ["id", "run_id", "case_id"],
        "RESTRICT",
    )
    assert lexicon_rows.count("raw_term_extractions") == 1


def test_contribution_unique_nonnegative_and_binary_counts(lexicon_rows: LexiconRows) -> None:
    """每贡献版本/词簇仅一行，次数非负且文档命中只能0或1。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("weekly_lexicon_runs", weekly_run()),
            ("term_clusters", cluster()),
            (
                "term_clusters",
                cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
            ),
            ("weekly_run_inputs", weekly_input()),
            ("contribution_sets", contribution_set()),
        ]
    )
    lexicon_rows.insert(
        "frequency_contributions", contribution(occurrence_count=0, document_present=0)
    )
    lexicon_rows.reject("frequency_contributions", contribution(id=uid(340)))
    for number, changes, check in (
        (
            341,
            {"cluster_id": CLUSTER2, "occurrence_count": -1},
            "ck_frequency_contributions_occurrence_count_nonnegative",
        ),
        (342, {"cluster_id": CLUSTER2, "occurrence_count": None}, None),
        (
            343,
            {"cluster_id": CLUSTER2, "document_present": -1},
            "ck_frequency_contributions_document_present_values",
        ),
        (
            344,
            {"cluster_id": CLUSTER2, "document_present": 2},
            "ck_frequency_contributions_document_present_values",
        ),
    ):
        lexicon_rows.reject(
            "frequency_contributions", contribution(id=uid(number), **changes), check
        )
    lexicon_rows.insert(
        "frequency_contributions",
        contribution(id=uid(345), cluster_id=CLUSTER2, occurrence_count=2, document_present=1),
    )
    assert set(
        lexicon_rows.rows("frequency_contributions", "occurrence_count,document_present")
    ) == {(0, 0), (2, 1)}
    assert _constraint_map(lexicon_rows.engine, "frequency_contributions")["unique"] == {
        "uq_frequency_contributions_contribution_set_id_cluster_id": [
            "contribution_set_id",
            "cluster_id",
        ]
    }


def test_contribution_redundant_fields_composite_fk(lexicon_rows: LexiconRows) -> None:
    """贡献行冗余的案例、周和分析须共同匹配完整贡献集。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("weekly_lexicon_runs", weekly_run()),
            ("term_clusters", cluster()),
            ("weekly_run_inputs", weekly_input()),
            (
                "weekly_run_inputs",
                weekly_input(
                    id=INPUT2, case_id=V2, case_revision_id=R2, analysis_id=A2, input_hash="input-2"
                ),
            ),
            ("contribution_sets", contribution_set()),
            (
                "contribution_sets",
                contribution_set(
                    id=CONTRIB2,
                    case_id=V2,
                    week_start=WEEK_2,
                    revision_no=1,
                    input_item_id=INPUT2,
                    source_analysis_id=A2,
                ),
            ),
        ]
    )
    lexicon_rows.insert("frequency_contributions", contribution())
    for number, changes in (
        (350, {"case_id": V2}),
        (351, {"week_start": WEEK_2}),
        (352, {"source_analysis_id": A2}),
    ):
        lexicon_rows.reject(
            "frequency_contributions", contribution(id=uid(number), cluster_id=CLUSTER2, **changes)
        )
    fk = _constraint_map(lexicon_rows.engine, "frequency_contributions")["foreign_keys"][
        "fk_frequency_contributions_contribution_set_id_4de336a06de1b98a"
    ]
    assert fk == (
        ["contribution_set_id", "case_id", "week_start", "source_analysis_id"],
        "contribution_sets",
        ["id", "case_id", "week_start", "source_analysis_id"],
        "RESTRICT",
    )


def test_snapshot_identity_cluster_week_composite_fk(lexicon_rows: LexiconRows) -> None:
    """统计集合快照ID必须与同一词簇和周桶精确匹配。"""
    lexicon_rows.seed_base()
    lexicon_rows.insert_many(
        [
            ("weekly_lexicon_runs", weekly_run()),
            ("term_clusters", cluster()),
            (
                "term_clusters",
                cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
            ),
            ("term_frequency_snapshots", snapshot()),
            ("statistics_sets", statistics_set()),
        ]
    )
    lexicon_rows.insert("statistics_set_snapshots", statistics_snapshot())
    lexicon_rows.reject("statistics_set_snapshots", statistics_snapshot(cluster_id=CLUSTER2))
    lexicon_rows.reject("statistics_set_snapshots", statistics_snapshot(week_start=WEEK_2))
    for column in ("snapshot_id", "cluster_id", "week_start"):
        lexicon_rows.reject("statistics_set_snapshots", statistics_snapshot(**{column: None}))
    constraints = _constraint_map(lexicon_rows.engine, "statistics_set_snapshots")
    assert constraints["foreign_keys"][
        "fk_statistics_set_snapshots_snapshot_id_cluste_a51704890fc390b3"
    ] == (
        ["snapshot_id", "cluster_id", "week_start"],
        "term_frequency_snapshots",
        ["id", "cluster_id", "week_start"],
        "RESTRICT",
    )
    assert _constraint_map(lexicon_rows.engine, "term_frequency_snapshots")["unique"][
        "uq_term_frequency_snapshots_id_cluster_id_week_start"
    ] == ["id", "cluster_id", "week_start"]


def test_review_matches_candidate_statistics_and_has_one_final_decision(
    lexicon_rows: LexiconRows,
) -> None:
    """审核只接受真实用户终决，并精确引用候选自己的统计集合。"""
    lexicon_rows.seed_base()
    lexicon_rows.seed_lexicon()
    lexicon_rows.reject("lexicon_reviews", review(statistics_set_id=STATS2))
    for number, decision in enumerate(("PENDING", "OBSERVING", "ACCEPTED"), start=360):
        lexicon_rows.reject(
            "lexicon_reviews",
            review(id=uid(number), decision=decision),
            "ck_lexicon_reviews_decision_values",
        )
    lexicon_rows.reject("lexicon_reviews", review(id=uid(363), reviewer=uid(999)))
    lexicon_rows.reject("lexicon_reviews", review(id=uid(364), reviewer=None))
    lexicon_rows.insert("lexicon_reviews", review())
    lexicon_rows.reject(
        "lexicon_reviews", review(id=uid(365), decision="APPROVED", resulting_term_id=TERM1)
    )
    lexicon_rows.insert(
        "lexicon_reviews",
        review(
            id=uid(366),
            candidate_id=CANDIDATE2,
            statistics_set_id=STATS2,
            decision="APPROVED",
            resulting_term_id=TERM2,
        ),
    )
    assert lexicon_rows.rows(
        "lexicon_reviews", "candidate_id,statistics_set_id,decision,resulting_term_id"
    ) == [(CANDIDATE1, STATS1, "REJECTED", None), (CANDIDATE2, STATS2, "APPROVED", TERM2)]


@pytest.mark.parametrize("table", ["psych_terms", "weekly_run_inputs", "statistics_sets"])
def test_sampled_columns_and_required_composite_members(
    table: str, lexicon_rows: LexiconRows, lexicon_contract: dict
) -> None:
    """三表列采样及15表NULL/DEFAULT矩阵与批准稿精确相等。"""
    inspector = inspect(lexicon_rows.engine)
    for name, expected in lexicon_contract["tables"].items():
        actual = inspector.get_columns(name)
        assert [item["name"] for item in actual] == [item["name"] for item in expected["columns"]]
        assert [str(item["type"]) for item in actual] == [
            item["type"] for item in expected["columns"]
        ]
        assert [item["nullable"] for item in actual] == [
            item["nullable"] for item in expected["columns"]
        ]
        for reflected, frozen in zip(actual, expected["columns"], strict=True):
            if frozen["default"] is None:
                assert reflected["default"] is None
            else:
                assert reflected["default"].strip("()") == frozen["default"].strip("()")
    expected = lexicon_contract["tables"][table]
    assert [item["name"] for item in inspector.get_columns(table)] == [
        item["name"] for item in expected["columns"]
    ]


ENUM_CASES = [
    ("weekly_lexicon_runs", "status", ("PENDING", "RUNNING", "SUCCESS", "FAILED")),
    ("weekly_run_inputs", "status", ("PENDING", "SUCCESS", "FAILED")),
    ("contribution_sets", "status", ("BUILDING", "READY")),
    ("statistics_sets", "status", ("BUILDING", "PUBLISHED")),
    ("lexicon_reviews", "decision", ("APPROVED", "REJECTED")),
    ("psych_terms", "status", ("CANDIDATE", "ACTIVE", "REJECTED", "MERGED")),
    ("psych_terms", "source", ("SEED", "REVIEW")),
    ("lexicon_candidates", "status", ("PENDING", "APPROVED", "REJECTED", "OBSERVING")),
    ("frequency_contributions", "document_present", (0, 1)),
]


@pytest.mark.parametrize(
    ("table", "column", "allowed"),
    ENUM_CASES,
    ids=[f"{table}-{column}" for table, column, _ in ENUM_CASES],
)
def test_02b_invalid_enum_values_rejected(
    table: str, column: str, allowed: tuple[Any, ...], lexicon_rows: LexiconRows
) -> None:
    """九个冻结值域的全部合法值可写，非法值和NULL分别拒绝。"""
    lexicon_rows.seed_base()
    lexicon_rows.seed_lexicon(include_review=True)
    checks = _constraint_map(lexicon_rows.engine, table)["checks"]
    name = f"ck_{table}_{column}_values"
    if isinstance(allowed[0], str):
        assert set(re.findall(r"'([^']+)'", checks[name])) == {str(value) for value in allowed}
    else:
        assert "".join(checks[name].split()) == "document_presentIN(0,1)"
    for value in allowed:
        with lexicon_rows.engine.begin() as connection:
            connection.execute(
                text(
                    f"UPDATE {table} SET {column}=:value "
                    f"WHERE rowid=(SELECT rowid FROM {table} LIMIT 1)"
                ),
                {"value": value},
            )
    for value in ("INVALID", None):
        with pytest.raises(IntegrityError):
            with lexicon_rows.engine.begin() as connection:
                connection.execute(
                    text(
                        f"UPDATE {table} SET {column}=:value "
                        f"WHERE rowid=(SELECT rowid FROM {table} LIMIT 1)"
                    ),
                    {"value": value},
                )


FK_CASES = [
    (table, item["physical"])
    for table, items in {
        "psych_terms": [
            "fk_psych_terms_cluster_id_term_clusters",
            "fk_psych_terms_approved_by_users",
        ],
        "psych_synonyms": ["fk_psych_synonyms_term_id_psych_terms"],
        "term_clusters": ["fk_term_clusters_linked_term_id_psych_terms"],
        "term_cluster_members": ["fk_term_cluster_members_cluster_id_term_clusters"],
        "raw_term_extractions": [
            "fk_raw_term_extractions_run_id_weekly_lexicon_runs",
            "fk_raw_term_extractions_case_id_video_cases",
            "fk_raw_term_extractions_input_item_id_weekly_run_inputs",
            "fk_raw_term_extractions_model_call_id_model_calls",
            "fk_raw_term_extractions_input_item_id_run_id_c_90331b93c6f68932",
        ],
        "term_frequency_snapshots": ["fk_term_frequency_snapshots_cluster_id_term_clusters"],
        "lexicon_candidates": [
            "fk_lexicon_candidates_run_id_weekly_lexicon_runs",
            "fk_lexicon_candidates_cluster_id_term_clusters",
            "fk_lexicon_candidates_statistics_set_id_statistics_sets",
            "fk_lexicon_candidates_supersedes_candidate_id_c08e09e6c297cfcd",
        ],
        "lexicon_reviews": [
            "fk_lexicon_reviews_candidate_id_lexicon_candidates",
            "fk_lexicon_reviews_resulting_term_id_psych_terms",
            "fk_lexicon_reviews_statistics_set_id_statistics_sets",
            "fk_lexicon_reviews_candidate_id_statistics_set_3f3fe4598de05af3",
            "fk_lexicon_reviews_reviewer_users",
        ],
        "weekly_run_inputs": [
            "fk_weekly_run_inputs_run_id_weekly_lexicon_runs",
            "fk_weekly_run_inputs_case_id_video_cases",
            "fk_weekly_run_inputs_case_revision_id_case_revisions",
            "fk_weekly_run_inputs_analysis_id_case_analyses",
        ],
        "contribution_sets": [
            "fk_contribution_sets_case_id_video_cases",
            "fk_contribution_sets_input_item_id_weekly_run_inputs",
            "fk_contribution_sets_source_analysis_id_case_analyses",
            "fk_contribution_sets_supersedes_set_id_contribution_sets",
        ],
        "statistics_sets": ["fk_statistics_sets_run_id_weekly_lexicon_runs"],
        "statistics_set_cases": [
            "fk_statistics_set_cases_statistics_set_id_statistics_sets",
            "fk_statistics_set_cases_case_id_video_cases",
            "fk_statistics_set_cases_contribution_set_id_contribution_sets",
        ],
        "statistics_set_snapshots": [
            "fk_statistics_set_snapshots_statistics_set_id_statistics_sets",
            "fk_statistics_set_snapshots_cluster_id_term_clusters",
            "fk_statistics_set_snapshots_snapshot_id_term_f_022725a602c9d7dc",
            "fk_statistics_set_snapshots_snapshot_id_cluste_a51704890fc390b3",
        ],
        "frequency_contributions": [
            "fk_frequency_contributions_contribution_set_id_2c47139fb4fc8813",
            "fk_frequency_contributions_case_id_video_cases",
            "fk_frequency_contributions_cluster_id_term_clusters",
            "fk_frequency_contributions_source_analysis_id_case_analyses",
            "fk_frequency_contributions_contribution_set_id_4de336a06de1b98a",
        ],
    }.items()
    for item in [{"physical": name} for name in items]
]


@pytest.mark.parametrize(("table", "fk_name"), FK_CASES, ids=[name for _, name in FK_CASES])
def test_all_02b_foreign_keys_enforce_existence_and_restrict(
    table: str, fk_name: str, lexicon_rows: LexiconRows
) -> None:
    """41条自有FK逐条反射RESTRICT，并以真实更新和父删除验证拒绝。"""
    assert len(FK_CASES) == 41
    lexicon_rows.seed_base()
    lexicon_rows.seed_lexicon(include_review=True)
    if fk_name == "fk_lexicon_reviews_resulting_term_id_psych_terms":
        lexicon_rows.insert(
            "lexicon_reviews",
            review(
                id=uid(370),
                candidate_id=CANDIDATE2,
                statistics_set_id=STATS2,
                decision="APPROVED",
                resulting_term_id=TERM2,
            ),
        )
    fk = next(
        item
        for item in inspect(lexicon_rows.engine).get_foreign_keys(table)
        if item["name"] == fk_name
    )
    assert fk["options"].get("ondelete") == "RESTRICT"
    local = fk["constrained_columns"]
    remote = fk["referred_columns"]
    where = " AND ".join(f"{column} IS NOT NULL" for column in local)
    with lexicon_rows.engine.connect() as connection:
        child_values = tuple(
            connection.execute(
                text(f"SELECT {','.join(local)} FROM {table} WHERE {where} LIMIT 1")
            ).one()
        )
    assignments = ",".join(f"{column}=:value{index}" for index, column in enumerate(local))
    missing = {
        f"value{index}": ("2099-01-01T00:00:00+00:00" if "week" in column else uid(900 + index))
        for index, column in enumerate(local)
    }
    old_values = " AND ".join(f"{column}=:old{index}" for index, column in enumerate(local))
    with pytest.raises(IntegrityError):
        with lexicon_rows.engine.begin() as connection:
            connection.execute(
                text(f"UPDATE {table} SET {assignments} WHERE {where} AND {old_values}"),
                missing | {f"old{index}": value for index, value in enumerate(child_values)},
            )
    parent_where = " AND ".join(f"{column}=:value{index}" for index, column in enumerate(remote))
    with pytest.raises(IntegrityError):
        with lexicon_rows.engine.begin() as connection:
            connection.execute(
                text(f"DELETE FROM {fk['referred_table']} WHERE {parent_where}"),
                {f"value{index}": value for index, value in enumerate(child_values)},
            )
