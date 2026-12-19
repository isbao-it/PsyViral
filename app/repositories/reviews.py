"""候选审核仓储：批准或拒绝的单事务终决与完整审计。"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import LexiconCandidate as LexiconCandidateRow
from app.db.models import LexiconReview as LexiconReviewRow
from app.db.models import PsychSynonym as PsychSynonymRow
from app.db.models import PsychTerm as PsychTermRow
from app.db.models import TermCluster as TermClusterRow
from app.domain.entities import (
    CandidateApproval,
    CandidateRejection,
    DomainError,
    LexiconCandidate,
    LexiconCandidateStatus,
    PsychTerm,
    TermStatus,
)
from app.domain.ports import ClockPort, LexiconReviewRepositoryPort

_TERM_UNIQUE = "UNIQUE constraint failed: psych_terms.normalized_name"
_ALIAS_UNIQUE = "UNIQUE constraint failed: psych_synonyms.normalized_alias"
_REVIEW_UNIQUE = "UNIQUE constraint failed: lexicon_reviews.candidate_id"
_DATABASE_LOCKED = "database is locked"


def _term_projection(row: PsychTermRow) -> PsychTerm:
    """把审核新建的正式词ORM行复制为领域对象。"""
    return PsychTerm(
        id=row.id,
        canonical_name=row.canonical_name,
        normalized_name=row.normalized_name,
        definition=row.definition,
        status=TermStatus(row.status),
        source=row.source,
        cluster_id=row.cluster_id,
        approved_at=row.approved_at,
        approved_by=row.approved_by,
        created_at=row.created_at,
    )


def _candidate_projection(row: LexiconCandidateRow) -> LexiconCandidate:
    """把已终决候选ORM行复制为完整领域对象。"""
    return LexiconCandidate(
        id=row.id,
        run_id=row.run_id,
        cluster_id=row.cluster_id,
        proposed_name=row.proposed_name,
        four_week_occurrences=row.four_week_occurrences,
        four_week_documents=row.four_week_documents,
        active_weeks=row.active_weeks,
        stability_score=row.stability_score,
        statistics_set_id=row.statistics_set_id,
        supersedes_candidate_id=row.supersedes_candidate_id,
        status=LexiconCandidateStatus(row.status),
        created_at=row.created_at,
    )


def _approved_aliases(command: CandidateApproval) -> tuple:
    """按规范alias保留首次展示值，并返回稳定升序的显式集合。"""
    first_by_normalized = {}
    for alias in command.aliases:
        first_by_normalized.setdefault(alias.normalized_alias, alias)
    return tuple(
        first_by_normalized[key]
        for key in sorted(first_by_normalized)
    )


class LexiconReviewRepository(LexiconReviewRepositoryPort):
    """以候选条件更新保护一次终决，并保留审核证据。"""

    def __init__(self, factory: sessionmaker[Session], clock: ClockPort) -> None:
        """保存Session工厂和审核时间所用UTC时钟。

        Args:
            factory: 每个公开调用创建独立Session的工厂。
            clock: 返回显式UTC当前时间的可信时钟。
        """
        self._factory = factory
        self._clock = clock

    def approve_candidate(self, command: CandidateApproval) -> PsychTerm:
        """批准PENDING候选并原子写入正式词、显式alias、词簇和审核。

        Args:
            command: 含预期统计集、词定义、真实审核人/原因和获批alias的命令。

        Returns:
            与数据库真实主键一致的新ACTIVE正式词。

        Raises:
            DomainError: 候选不可审核，或主词、alias及审核唯一键冲突。
        """
        aliases = _approved_aliases(command)
        try:
            with self._factory() as database:
                replay = self._approval_replay(database, command)
                if replay is not None:
                    return replay
                database.rollback()
                self._begin_write(database, command.candidate_id)
                replay = self._approval_replay(database, command)
                if replay is not None:
                    return replay
                candidate = self._reviewable_candidate(database, command)
                reviewed_at = self._clock.now()
                row = database.scalar(
                    select(PsychTermRow).where(
                        PsychTermRow.normalized_name == command.normalized_name
                    )
                )
                if row is not None and row.status != TermStatus.ACTIVE.value:
                    raise DomainError("duplicate_review")
                if row is None:
                    row = PsychTermRow(
                        id=uuid4().hex,
                        canonical_name=command.canonical_name,
                        normalized_name=command.normalized_name,
                        definition=command.definition,
                        status=TermStatus.ACTIVE.value,
                        source="REVIEW",
                        cluster_id=candidate.cluster_id,
                        approved_at=reviewed_at,
                        approved_by=command.reviewer_id,
                    )
                    database.add(row)
                    database.flush()
                for alias in aliases:
                    existing_alias = database.scalar(
                        select(PsychSynonymRow).where(
                            PsychSynonymRow.normalized_alias == alias.normalized_alias
                        )
                    )
                    if existing_alias is not None:
                        if existing_alias.term_id != row.id:
                            raise DomainError("duplicate_review")
                        continue
                    database.add(
                        PsychSynonymRow(
                            id=uuid4().hex,
                            term_id=row.id,
                            alias=alias.alias,
                            normalized_alias=alias.normalized_alias,
                        )
                    )
                    database.flush()
                linked = database.execute(
                    update(TermClusterRow)
                    .where(
                        TermClusterRow.id == candidate.cluster_id,
                        (TermClusterRow.linked_term_id.is_(None))
                        | (TermClusterRow.linked_term_id == row.id),
                    )
                    .values(linked_term_id=row.id, updated_at=reviewed_at)
                )
                if linked.rowcount != 1:
                    raise DomainError("duplicate_review")
                database.add(
                    LexiconReviewRow(
                        id=uuid4().hex,
                        candidate_id=command.candidate_id,
                        decision=LexiconCandidateStatus.APPROVED.value,
                        reviewer=command.reviewer_id,
                        reason=command.reason,
                        reviewed_at=reviewed_at,
                        resulting_term_id=row.id,
                        statistics_set_id=command.expected_statistics_set_id,
                    )
                )
                database.flush()
                self._finish_candidate(
                    database, candidate, LexiconCandidateStatus.APPROVED
                )
                result = _term_projection(row)
                database.commit()
        except IntegrityError as error:
            return self._approval_after_integrity(command, error)
        except OperationalError as error:
            return self._approval_after_lock(command, error)
        return result

    def reject_candidate(self, command: CandidateRejection) -> LexiconCandidate:
        """拒绝PENDING候选并写入resulting_term_id为空的审核记录。

        Args:
            command: 含候选、真实审核人/原因和预期统计集的拒绝命令。

        Returns:
            完整REJECTED候选领域对象。

        Raises:
            DomainError: 候选不是PENDING或统计集已经过期。
        """
        try:
            with self._factory() as database:
                replay = self._rejection_replay(database, command)
                if replay is not None:
                    return replay
                database.rollback()
                self._begin_write(database, command.candidate_id)
                replay = self._rejection_replay(database, command)
                if replay is not None:
                    return replay
                candidate = self._reviewable_candidate(database, command)
                reviewed_at = self._clock.now()
                database.add(
                    LexiconReviewRow(
                        id=uuid4().hex,
                        candidate_id=command.candidate_id,
                        decision=LexiconCandidateStatus.REJECTED.value,
                        reviewer=command.reviewer_id,
                        reason=command.reason,
                        reviewed_at=reviewed_at,
                        resulting_term_id=None,
                        statistics_set_id=command.expected_statistics_set_id,
                    )
                )
                database.flush()
                self._finish_candidate(
                    database, candidate, LexiconCandidateStatus.REJECTED
                )
                database.refresh(candidate)
                result = _candidate_projection(candidate)
                database.commit()
        except IntegrityError as error:
            return self._rejection_after_integrity(command, error)
        except OperationalError as error:
            return self._rejection_after_lock(command, error)
        return result

    @staticmethod
    def _begin_write(database: Session, candidate_id: str) -> None:
        """用首次哑写取得SQLite单写者资格，不绕过引擎的自动延迟事务。"""
        database.execute(
            update(LexiconCandidateRow)
            .where(LexiconCandidateRow.id == candidate_id)
            .values(status=LexiconCandidateRow.status)
        )

    @staticmethod
    def _reviewable_candidate(
        database: Session, command: CandidateApproval | CandidateRejection
    ) -> LexiconCandidateRow:
        """锁内确认候选是精确统计集对应的PENDING链叶子。"""
        candidate = database.scalar(
            select(LexiconCandidateRow).where(
                LexiconCandidateRow.id == command.candidate_id
            )
        )
        if (
            candidate is None
            or candidate.status != LexiconCandidateStatus.PENDING.value
            or candidate.statistics_set_id != command.expected_statistics_set_id
        ):
            raise DomainError("candidate_not_reviewable")
        successor = database.scalar(
            select(LexiconCandidateRow.id)
            .where(
                LexiconCandidateRow.supersedes_candidate_id == command.candidate_id
            )
            .limit(1)
        )
        if successor is not None:
            raise DomainError("candidate_not_reviewable")
        return candidate

    @staticmethod
    def _finish_candidate(
        database: Session,
        candidate: LexiconCandidateRow,
        status: LexiconCandidateStatus,
    ) -> None:
        """最后条件更新候选，行数异常时让整个审核事务回滚。"""
        changed = database.execute(
            update(LexiconCandidateRow)
            .where(
                LexiconCandidateRow.id == candidate.id,
                LexiconCandidateRow.status == LexiconCandidateStatus.PENDING.value,
                LexiconCandidateRow.statistics_set_id == candidate.statistics_set_id,
            )
            .values(status=status.value)
        )
        if changed.rowcount != 1:
            raise DomainError("candidate_not_reviewable")

    @staticmethod
    def _review(database: Session, candidate_id: str) -> LexiconReviewRow | None:
        """按审核唯一键回查既有终决。"""
        return database.scalar(
            select(LexiconReviewRow).where(
                LexiconReviewRow.candidate_id == candidate_id
            )
        )

    def _approval_replay(
        self, database: Session, command: CandidateApproval
    ) -> PsychTerm | None:
        """同批准同统计集返回原词，异决策保护不可变历史。"""
        review = self._review(database, command.candidate_id)
        if review is None:
            return None
        if review.decision != LexiconCandidateStatus.APPROVED.value:
            raise DomainError("immutable_history")
        if review.statistics_set_id != command.expected_statistics_set_id:
            raise DomainError("candidate_not_reviewable")
        row = database.scalar(
            select(PsychTermRow).where(PsychTermRow.id == review.resulting_term_id)
        )
        if row is None:
            raise DomainError("candidate_not_reviewable")
        return _term_projection(row)

    def _rejection_replay(
        self, database: Session, command: CandidateRejection
    ) -> LexiconCandidate | None:
        """同拒绝同统计集返回原候选，异决策保护不可变历史。"""
        review = self._review(database, command.candidate_id)
        if review is None:
            return None
        if review.decision != LexiconCandidateStatus.REJECTED.value:
            raise DomainError("immutable_history")
        if review.statistics_set_id != command.expected_statistics_set_id:
            raise DomainError("candidate_not_reviewable")
        row = database.scalar(
            select(LexiconCandidateRow).where(
                LexiconCandidateRow.id == command.candidate_id
            )
        )
        if row is None:
            raise DomainError("candidate_not_reviewable")
        return _candidate_projection(row)

    def _approval_after_integrity(
        self, command: CandidateApproval, error: IntegrityError
    ) -> PsychTerm:
        """事务已回滚后精确区分词、alias、审核唯一及其他完整性失败。"""
        detail = str(error.orig)
        if _TERM_UNIQUE in detail or _ALIAS_UNIQUE in detail:
            raise DomainError("duplicate_review") from None
        if _REVIEW_UNIQUE in detail:
            with self._factory() as database:
                replay = self._approval_replay(database, command)
            if replay is not None:
                return replay
        raise DomainError("candidate_not_reviewable") from None

    def _rejection_after_integrity(
        self, command: CandidateRejection, error: IntegrityError
    ) -> LexiconCandidate:
        """审核唯一冲突回读赢家，复合FK等失败不得伪装alias冲突。"""
        if _REVIEW_UNIQUE in str(error.orig):
            with self._factory() as database:
                replay = self._rejection_replay(database, command)
            if replay is not None:
                return replay
        raise DomainError("candidate_not_reviewable") from None

    def _approval_after_lock(
        self, command: CandidateApproval, error: OperationalError
    ) -> PsychTerm:
        """写锁失败先只读回查终决，无赢家时才返回lease_conflict。"""
        if _DATABASE_LOCKED not in str(error.orig).lower():
            raise DomainError("candidate_not_reviewable") from None
        with self._factory() as database:
            replay = self._approval_replay(database, command)
        if replay is not None:
            return replay
        raise DomainError("lease_conflict") from None

    def _rejection_after_lock(
        self, command: CandidateRejection, error: OperationalError
    ) -> LexiconCandidate:
        """写锁失败先只读回查终决，无赢家时才返回lease_conflict。"""
        if _DATABASE_LOCKED not in str(error.orig).lower():
            raise DomainError("candidate_not_reviewable") from None
        with self._factory() as database:
            replay = self._rejection_replay(database, command)
        if replay is not None:
            return replay
        raise DomainError("lease_conflict") from None
