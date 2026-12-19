"""案例管理服务：校验管理员命令并委托仓储执行乐观锁事务。"""

from __future__ import annotations

from app.domain.entities import CaseRevisionPatch, DomainError, VideoCase
from app.domain.ports import CaseManagementRepositoryPort

_BUSINESS_FIELDS = {"title", "tags", "transcript", "description", "published_at", "views", "likes"}


class CaseManagementService:
    """提供七字段修订、隐藏、软删除和恢复入口。"""

    def __init__(self, repository: CaseManagementRepositoryPort) -> None:
        """保存只暴露案例管理事务的仓储端口。"""
        self._repository = repository

    def revise(self, case_id: str, expected_revision: int, patch: CaseRevisionPatch) -> VideoCase:
        """校验patch具有真实业务字段后按expected_revision修订案例。"""
        self._validate_identity(patch.reason, patch.actor_user_id)
        changed_fields = patch.model_fields_set & _BUSINESS_FIELDS
        if not changed_fields:
            raise DomainError("invalid_case_patch")
        if "title" in changed_fields and (patch.title is None or not patch.title.strip()):
            raise DomainError("invalid_case_patch")
        if patch.tags is not None and any(not item.strip() for item in patch.tags):
            raise DomainError("invalid_case_patch")
        if patch.views is not None and patch.views < 0:
            raise DomainError("invalid_case_patch")
        if patch.likes is not None and patch.likes < 0:
            raise DomainError("invalid_case_patch")
        return self._repository.revise(case_id, expected_revision, patch)

    def hide(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """隐藏非软删案例；重复动作由仓储在锁校验后按0写处理。"""
        self._validate_identity(reason, actor_user_id)
        return self._repository.hide(case_id, expected_revision, reason, actor_user_id)

    def soft_delete(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """软删除案例；重复动作不刷新删除时间。"""
        self._validate_identity(reason, actor_user_id)
        return self._repository.soft_delete(case_id, expected_revision, reason, actor_user_id)

    def restore(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """恢复软删案例；重复动作由仓储在锁校验后按0写处理。"""
        self._validate_identity(reason, actor_user_id)
        return self._repository.restore(case_id, expected_revision, reason, actor_user_id)

    @staticmethod
    def _validate_identity(reason: str, actor_user_id: str) -> None:
        """拒绝无法形成真实审计的空原因或空操作者。"""
        if not reason.strip() or not actor_user_id.strip():
            raise DomainError("invalid_case_patch")
