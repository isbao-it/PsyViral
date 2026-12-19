"""候选审核服务：在进入仓储事务前完成实时管理员授权。"""

from app.domain.entities import (
    CandidateApproval,
    CandidateRejection,
    DomainError,
    LexiconCandidate,
    PsychTerm,
    Role,
    UsagePrincipal,
)
from app.domain.ports import LexiconReviewRepositoryPort
from app.services.auth import AuthService


class ReviewService:
    """编排管理员本人审核，不在业务层接触数据库。"""

    def __init__(
        self,
        repository: LexiconReviewRepositoryPort,
        auth_service: AuthService,
    ) -> None:
        """保存审核仓储与实时身份服务。"""
        self._repository = repository
        self._auth_service = auth_service

    def approve(self, principal: UsagePrincipal, command: CandidateApproval) -> PsychTerm:
        """实时校验管理员本人后批准候选。

        Args:
            principal: 已认证且仍需实时复核角色的用户主体。
            command: 审核人必须与主体用户一致的批准命令。

        Returns:
            本次终决或幂等回放对应的正式词。

        Raises:
            DomainError: 主体无权审核或仓储拒绝本次终决。
        """
        self._authorize(principal, command.reviewer_id)
        return self._repository.approve_candidate(command)

    def reject(
        self, principal: UsagePrincipal, command: CandidateRejection
    ) -> LexiconCandidate:
        """实时校验管理员本人后拒绝候选。

        Args:
            principal: 已认证且仍需实时复核角色的用户主体。
            command: 审核人必须与主体用户一致的拒绝命令。

        Returns:
            本次终决或幂等回放对应的REJECTED候选。

        Raises:
            DomainError: 主体无权审核或仓储拒绝本次终决。
        """
        self._authorize(principal, command.reviewer_id)
        return self._repository.reject_candidate(command)

    def _authorize(self, principal: UsagePrincipal, reviewer_id: str) -> None:
        """要求实时ADMIN以自身用户ID审核，失败时不接触审核仓储。"""
        self._auth_service.require_role(principal, Role.ADMIN)
        if principal.user_id != reviewer_id:
            raise DomainError("permission_denied")
