"""任务幂等键、步骤名称和任务状态冻结。"""

import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import inspect


def test_job_and_step_unique_keys_are_enforced(db_rows: Any) -> None:
    """任务和步骤分别拒绝重复，回滚后每表仍各1行。"""
    db_rows.insert("job_runs")
    db_rows.insert("job_steps")
    db_rows.unique(
        "job_runs", "uq_job_runs_job_type_idempotency_key", ["job_type", "idempotency_key"]
    )
    db_rows.unique("job_steps", "uq_job_steps_job_id_step_name", ["job_id", "step_name"])
    db_rows.reject("job_runs", id="j2")
    assert db_rows.count("job_runs") == db_rows.count("job_steps") == 1
    db_rows.reject("job_steps")
    assert db_rows.count("job_runs") == db_rows.count("job_steps") == 1


def test_pipeline_step_values_are_frozen_in_database(db_rows: Any, invalid_enum: Callable) -> None:
    """真库七步骤字面量精确冻结，错误步骤由CHECK拒绝。"""
    checks = {
        c["name"]: c["sqltext"] for c in inspect(db_rows.engine).get_check_constraints("job_steps")
    }
    assert set(re.findall("'([^']+)'", checks["ck_job_steps_step_name_values"])) == {
        "COLLECT",
        "TRANSCRIPT",
        "ANALYZE",
        "EXTRACT",
        "NORMALIZE",
        "AGGREGATE",
        "CANDIDATE_GEN",
    }
    invalid_enum("job_steps", "step_name")


def test_job_state_values_are_frozen_in_database(db_rows: Any, invalid_enum: Callable) -> None:
    """任务和步骤共用四个冻结状态，非法写入各自回滚。"""
    for table in ("job_runs", "job_steps"):
        checks = {
            c["name"]: c["sqltext"] for c in inspect(db_rows.engine).get_check_constraints(table)
        }
        assert set(re.findall("'([^']+)'", checks[f"ck_{table}_status_values"])) == {
            "RUNNING",
            "SUCCESS",
            "FAILED",
            "RESUMED",
        }
        invalid_enum(table, "status")


def test_model_call_has_no_api_key_column(db_metadata: Any, db_contract: dict) -> None:
    """模型调用列只包含批准的计量与审计字段。"""
    assert set(db_metadata.tables["model_calls"].c.keys()) == set(
        db_contract["tables"]["model_calls"]["columns"]
    )
    assert not any("api_key" in c for c in db_metadata.tables["model_calls"].c.keys())
