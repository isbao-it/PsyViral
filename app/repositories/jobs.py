"""后台任务租约、步骤结果幂等写入与固定步骤续跑游标。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import JobRun as JobRunRow
from app.db.models import JobStep as JobStepRow
from app.db.session import session_scope
from app.domain.entities import DomainError, JobRun, JobState, JobStepResult, PipelineStep
from app.domain.ports import ClockPort, JobRepositoryPort


def _job_projection(row: JobRunRow) -> JobRun:
    """把任务ORM行复制为脱离Session的领域投影。"""
    return JobRun(
        id=row.id,
        state=JobState(row.status),
        lease_until=row.lease_until,
        attempt=row.attempt,
    )


class JobRepository(JobRepositoryPort):
    """以条件更新取得租约，并按固定七步枚举恢复任务。"""

    def __init__(self, factory: sessionmaker[Session], clock: ClockPort) -> None:
        """保存Session工厂和判断租约是否过期的UTC时钟。

        Args:
            factory: 每个公开调用创建独立Session的工厂。
            clock: 返回显式UTC当前时间的时钟端口。
        """
        self._factory = factory
        self._clock = clock

    def acquire_lease(self, job_id: str, lease_until: datetime) -> JobRun:
        """仅对无租约或已过期RUNNING任务原子写入新租约。

        Args:
            job_id: 要取得执行权的任务ID。
            lease_until: 获胜调用要写入的UTC租约截止时间。

        Returns:
            带新租约截止时间的任务领域投影。

        Raises:
            DomainError: 时间非UTC或租约条件未命中。
        """
        if lease_until.tzinfo is None or lease_until.utcoffset() != timedelta(0):
            raise DomainError("datetime_must_be_utc")
        now = self._clock.now()
        # 为什么：过期判断和写入放在一条UPDATE中，使两个连接不可能同时取得同一租约。
        with session_scope(self._factory) as database:
            result = database.execute(
                update(JobRunRow)
                .where(
                    JobRunRow.id == job_id,
                    JobRunRow.status == JobState.RUNNING.value,
                    or_(JobRunRow.lease_until.is_(None), JobRunRow.lease_until < now),
                )
                .values(lease_until=lease_until)
            )
            if result.rowcount != 1:
                raise DomainError("lease_conflict")
            row = database.get(JobRunRow, job_id)
            if row is None:
                raise DomainError("lease_conflict")
            return _job_projection(row)

    def finish(
        self,
        job_id: str,
        state: JobState,
        error_code: str | None,
        error_detail: str | None,
    ) -> JobRun:
        """收口任务状态，只保存稳定错误码与固定语义文本。

        Args:
            job_id: 要收口的任务ID。
            state: 只允许SUCCESS或FAILED。
            error_code: 稳定错误码；成功时清空。
            error_detail: 调用方语义不可信，失败时统一替换成固定文本。

        Returns:
            更新后的任务投影。
        """
        if state not in {JobState.SUCCESS, JobState.FAILED}:
            raise DomainError("invalid_job_state_transition")
        with session_scope(self._factory) as database:
            row = database.get(JobRunRow, job_id, with_for_update=True)
            if row is None:
                raise DomainError("not_found")
            if row.status not in {JobState.RUNNING.value, JobState.RESUMED.value}:
                raise DomainError("invalid_job_state_transition")
            row.status = state.value
            row.finished_at = self._clock.now()
            row.error_code = error_code if state is JobState.FAILED else None
            row.error_detail = "采集任务失败" if state is JobState.FAILED else None
            database.flush()
            return _job_projection(row)

    def record_step_result(self, result: JobStepResult) -> JobStepResult:
        """按任务与步骤复合键写入或更新单个步骤结果。

        Args:
            result: 任务ID、固定步骤和本次结果状态。

        Returns:
            与数据库最终状态一致的领域步骤结果。

        Raises:
            DomainError: 任务不存在导致外键写入失败。
        """
        statement = insert(JobStepRow).values(
            job_id=result.job_id,
            step_name=result.step.value,
            status=result.state.value,
            checkpoint_json=None,
            attempt=1,
            started_at=None,
            finished_at=None,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[JobStepRow.job_id, JobStepRow.step_name],
            set_={"status": result.state.value},
        )
        try:
            with session_scope(self._factory) as database:
                database.execute(statement)
        except IntegrityError as error:
            raise DomainError("not_found") from error
        return result

    def next_step_after_last_success(self, job_id: str) -> PipelineStep | None:
        """按固定七步顺序返回最后成功步骤之后的游标。

        Args:
            job_id: 要恢复执行的任务ID。

        Returns:
            无成功时为COLLECT，全部成功时为None，否则为下一固定步骤。
        """
        statement = select(JobStepRow.step_name).where(
            JobStepRow.job_id == job_id,
            JobStepRow.status == JobState.SUCCESS.value,
        )
        with session_scope(self._factory) as database:
            successful = {PipelineStep(value) for value in database.scalars(statement)}
        ordered = list(PipelineStep)
        if not successful:
            return ordered[0]
        last_index = max(ordered.index(step) for step in successful)
        return None if last_index == len(ordered) - 1 else ordered[last_index + 1]

    @staticmethod
    def _validate_utc(*values: datetime) -> None:
        """校验调度时间均为UTC带时区时间。"""
        if any(value.tzinfo is None or value.utcoffset() != timedelta(0) for value in values):
            raise DomainError("datetime_must_be_utc")

    def scan_due_job_ids(self, now: datetime, limit: int) -> tuple[str, ...]:
        """按到期顺序读取可执行的每日或普通采集任务ID。"""
        self._validate_utc(now)
        if limit < 1:
            return ()
        statement = (
            select(JobRunRow.id)
            .where(
                JobRunRow.job_type.in_(("DAILY_COLLECTION", "COLLECTION")),
                JobRunRow.scheduled_for <= now,
                or_(
                    and_(
                        JobRunRow.status == JobState.RUNNING.value,
                        JobRunRow.started_at.is_(None),
                    ),
                    and_(JobRunRow.status == JobState.RUNNING.value, JobRunRow.lease_until <= now),
                    and_(JobRunRow.status == JobState.FAILED.value, JobRunRow.lease_until <= now),
                ),
            )
            .order_by(JobRunRow.scheduled_for, JobRunRow.id)
            .limit(limit)
        )
        with session_scope(self._factory) as database:
            return tuple(database.scalars(statement).all())

    def acquire_due_lease(
        self, job_id: str, now: datetime, lease_until: datetime, max_attempts: int
    ) -> JobRun | None:
        """以单条条件更新领取首次或已过期的执行租约。"""
        self._validate_utc(now, lease_until)
        condition = and_(
            JobRunRow.id == job_id,
            JobRunRow.job_type.in_(("DAILY_COLLECTION", "COLLECTION")),
            JobRunRow.scheduled_for <= now,
            JobRunRow.attempt < max_attempts,
            JobRunRow.status == JobState.RUNNING.value,
            or_(JobRunRow.started_at.is_(None), JobRunRow.lease_until <= now),
        )
        with session_scope(self._factory) as database:
            changed = database.execute(
                update(JobRunRow)
                .where(condition)
                .values(
                    started_at=now,
                    lease_until=lease_until,
                    attempt=case(
                        (JobRunRow.started_at.is_(None), JobRunRow.attempt),
                        else_=JobRunRow.attempt + 1,
                    ),
                )
            )
            if changed.rowcount != 1:
                return None
            return _job_projection(database.get(JobRunRow, job_id))

    def resume_due_retry(
        self, job_id: str, now: datetime, lease_until: datetime, max_attempts: int
    ) -> JobRun | None:
        """原子地将到期重试任务迁为RESUMED并取得新执行权。"""
        self._validate_utc(now, lease_until)
        with session_scope(self._factory) as database:
            changed = database.execute(
                update(JobRunRow)
                .where(
                    JobRunRow.id == job_id,
                    JobRunRow.job_type.in_(("DAILY_COLLECTION", "COLLECTION")),
                    JobRunRow.status == JobState.FAILED.value,
                    JobRunRow.lease_until <= now,
                    JobRunRow.attempt < max_attempts,
                )
                .values(
                    status=JobState.RESUMED.value,
                    started_at=now,
                    lease_until=lease_until,
                    attempt=JobRunRow.attempt + 1,
                    finished_at=None,
                )
            )
            if changed.rowcount != 1:
                return None
            return _job_projection(database.get(JobRunRow, job_id))

    def renew_lease(
        self, job_id: str, lease_token: datetime, now: datetime, new_lease_until: datetime
    ) -> datetime | None:
        """仅在原租约未过期且令牌精确匹配时续租。"""
        self._validate_utc(lease_token, now, new_lease_until)
        with session_scope(self._factory) as database:
            changed = database.execute(
                update(JobRunRow)
                .where(
                    JobRunRow.id == job_id,
                    JobRunRow.status.in_((JobState.RUNNING.value, JobState.RESUMED.value)),
                    JobRunRow.lease_until == lease_token,
                    JobRunRow.lease_until > now,
                )
                .values(lease_until=new_lease_until)
            )
            return new_lease_until if changed.rowcount == 1 else None

    def record_step_result_if_leased(
        self, result: JobStepResult, lease_token: datetime, now: datetime
    ) -> JobStepResult | None:
        """在有效令牌下写步骤结果，拒绝过期或失租执行者。"""
        self._validate_utc(lease_token, now)
        with session_scope(self._factory) as database:
            owner = database.scalar(
                select(JobRunRow.id).where(
                    JobRunRow.id == result.job_id,
                    JobRunRow.status.in_((JobState.RUNNING.value, JobState.RESUMED.value)),
                    JobRunRow.lease_until == lease_token,
                    JobRunRow.lease_until > now,
                )
            )
            if owner is None:
                return None
            row = database.scalar(
                select(JobStepRow).where(
                    JobStepRow.job_id == result.job_id,
                    JobStepRow.step_name == result.step.value,
                )
            )
            if row is None:
                row = JobStepRow(
                    job_id=result.job_id,
                    step_name=result.step.value,
                    status=result.state.value,
                    checkpoint_json=(
                        json.dumps(result.checkpoint, ensure_ascii=False, sort_keys=True)
                        if result.checkpoint is not None
                        else None
                    ),
                    attempt=1,
                    started_at=now,
                    finished_at=now,
                )
                database.add(row)
            elif row.status != JobState.SUCCESS.value:
                was_failed = row.status == JobState.FAILED.value
                row.status = result.state.value
                row.attempt += int(was_failed)
                row.finished_at = now
            if result.checkpoint is not None:
                row.checkpoint_json = json.dumps(
                    result.checkpoint, ensure_ascii=False, sort_keys=True
                )
            return result

    def read_step_checkpoint(self, job_id: str, step_name: str) -> Mapping[str, object] | None:
        """读取指定任务步骤的断点载荷，不扩展任务或HTTP投影。"""
        with session_scope(self._factory) as database:
            raw = database.scalar(
                select(JobStepRow.checkpoint_json).where(
                    JobStepRow.job_id == job_id,
                    JobStepRow.step_name == step_name,
                )
            )
        if raw is None:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None

    def finish_if_leased(
        self,
        job_id: str,
        lease_token: datetime,
        now: datetime,
        state: JobState,
        error_code: str | None,
        error_detail: str | None,
        retry_at: datetime | None,
    ) -> JobRun | None:
        """按精确租约令牌条件收口任务或保存下次重试时间。"""
        self._validate_utc(lease_token, now)
        if retry_at is not None:
            self._validate_utc(retry_at)
        if state not in {JobState.SUCCESS, JobState.FAILED}:
            raise DomainError("invalid_job_state_transition")
        with session_scope(self._factory) as database:
            values = {
                "status": state.value,
                "finished_at": None if retry_at is not None else now,
                "error_code": error_code if state is JobState.FAILED else None,
                "error_detail": "采集任务失败" if state is JobState.FAILED else None,
                "lease_until": retry_at if state is JobState.FAILED else None,
            }
            changed = database.execute(
                update(JobRunRow)
                .where(
                    JobRunRow.id == job_id,
                    JobRunRow.status.in_((JobState.RUNNING.value, JobState.RESUMED.value)),
                    JobRunRow.lease_until == lease_token,
                    JobRunRow.lease_until > now,
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                return None
            return _job_projection(database.get(JobRunRow, job_id))

    def max_ingested_weekly_issue_number(self) -> int | None:
        """读取已完整入库周榜期号水位；无对应记录时返回None。"""
        statement = (
            select(JobStepRow.checkpoint_json)
            .join(JobRunRow, JobRunRow.id == JobStepRow.job_id)
            .where(
                JobRunRow.job_type == "DAILY_COLLECTION",
                JobStepRow.step_name == PipelineStep.COLLECT.value,
                JobStepRow.status == JobState.SUCCESS.value,
                JobStepRow.checkpoint_json.is_not(None),
            )
        )
        with session_scope(self._factory) as database:
            checkpoints = database.scalars(statement).all()
        issues: list[int] = []
        for raw in checkpoints:
            try:
                checkpoint = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(checkpoint, dict) or checkpoint.get("source") != "WEEKLY":
                continue
            issue = checkpoint.get("weekly_issue")
            if isinstance(issue, int) and not isinstance(issue, bool):
                issues.append(issue)
        return max(issues) if issues else None
