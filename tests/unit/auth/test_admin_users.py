"""卡12c管理员业务服务的授权、自锁与脱敏契约。"""

from datetime import UTC, datetime

import pytest

from app.core.config import Settings
from app.domain.entities import (
    AdminBootstrapResult,
    DomainError,
    ManagedUser,
    ManagedUserPage,
    PrincipalType,
    Role,
    UsagePrincipal,
    UserListQuery,
    UserStatus,
)
from app.services.auth import AdminUserService


class RepositoryStub:
    """记录管理命令且返回固定脱敏投影。"""

    def __init__(self) -> None:
        """初始化调用记录。"""
        self.calls: list[tuple[object, ...]] = []
        self.user = ManagedUser(
            id="target",
            normalized_email="target@example.com",
            role=Role.USER,
            status=UserStatus.ENABLED,
            created_at=datetime(2026, 9, 19, tzinfo=UTC),
        )

    def create_or_promote_admin(self, command, *, reset_password=False):
        """记录引导命令并返回成功结果。"""
        self.calls.append(("bootstrap", command, reset_password))
        return AdminBootstrapResult(
            user=self.user.model_copy(update={"role": Role.ADMIN}),
            created=True,
            role_changed=False,
            status_changed=False,
            password_reset=False,
        )

    def list_users(self, query):
        """记录列表查询。"""
        self.calls.append(("list", query))
        return ManagedUserPage(items=(self.user,), next_cursor=None)

    def set_role(self, user_id, expected_role, expected_status, role):
        """记录角色CAS。"""
        self.calls.append(("role", user_id, expected_role, expected_status, role))
        return self.user.model_copy(update={"role": role})

    def set_status(self, user_id, expected_role, expected_status, status):
        """记录状态CAS。"""
        self.calls.append(("status", user_id, expected_role, expected_status, status))
        return self.user.model_copy(update={"status": status})


class HasherStub:
    """返回不泄漏明文的固定哈希。"""

    def hash(self, password: str) -> str:
        """记录前缀并返回固定哈希。"""
        assert password == "private-password"
        return "argon2-hash"


class AuthStub:
    """记录实时角色检查。"""

    def __init__(self) -> None:
        """初始化检查记录。"""
        self.checked: list[tuple[UsagePrincipal, Role]] = []

    def require_role(self, principal: UsagePrincipal, role: Role) -> None:
        """记录管理入口的ADMIN检查。"""
        self.checked.append((principal, role))


@pytest.fixture
def service() -> tuple[AdminUserService, RepositoryStub, AuthStub]:
    """装配不接触数据库的管理员服务。"""
    repository = RepositoryStub()
    auth = AuthStub()
    return (
        AdminUserService(repository, HasherStub(), auth, Settings()),
        repository,
        auth,
    )


def test_bootstrap_normalizes_email_and_preserves_usercreate_contract(service) -> None:
    """脚本入口复用ASCII邮箱规则且只向仓储交付UserCreate五字段。"""
    admin_service, repository, _ = service
    result = admin_service.bootstrap_admin(" Admin@Example.COM ", "private-password")
    command = repository.calls[0][1]
    assert result.created is True
    assert command.normalized_email == "admin@example.com"
    assert tuple(type(command).model_fields) == (
        "id",
        "normalized_email",
        "password_hash",
        "quota_enabled",
        "quota_policy_key",
    )


def test_admin_commands_require_role_and_reject_self_lock(service) -> None:
    """列表和变更先复核ADMIN，自降与自停在仓储调用前拒绝。"""
    admin_service, repository, auth = service
    principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id="actor")
    page = admin_service.list_users(principal, UserListQuery())
    assert page.items[0].id == "target"
    assert auth.checked[-1] == (principal, Role.ADMIN)

    with pytest.raises(DomainError, match="permission_denied"):
        admin_service.set_role(
            principal,
            "actor",
            Role.ADMIN,
            UserStatus.ENABLED,
            Role.USER,
        )
    with pytest.raises(DomainError, match="permission_denied"):
        admin_service.set_status(
            principal,
            "actor",
            Role.ADMIN,
            UserStatus.ENABLED,
            UserStatus.DISABLED,
        )
    assert not any(call[0] in {"role", "status"} for call in repository.calls)


def test_admin_change_delegates_exact_cas_values(service) -> None:
    """非自身目标把expected状态与单一新值原样交给仓储。"""
    admin_service, repository, _ = service
    principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id="actor")
    changed = admin_service.set_role(
        principal,
        "target",
        Role.USER,
        UserStatus.ENABLED,
        Role.ADMIN,
    )
    assert changed.role is Role.ADMIN
    assert repository.calls[-1] == (
        "role",
        "target",
        Role.USER,
        UserStatus.ENABLED,
        Role.ADMIN,
    )
