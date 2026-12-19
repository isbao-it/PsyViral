"""身份仓储：用户唯一注册、实时身份读取、原子撤销与游客设备建档。"""

from __future__ import annotations

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.db.models import GuestDevice as GuestDeviceRow
from app.db.models import User as UserRow
from app.db.session import session_scope
from app.domain.entities import (
    AdminBootstrapResult,
    DomainError,
    GuestDeviceCreate,
    GuestDeviceRecord,
    ManagedUser,
    ManagedUserPage,
    Role,
    UserAuthRecord,
    UserCreate,
    UserListQuery,
    UserStatus,
)
from app.domain.ports import IdentityRepositoryPort


def _user_projection(row: UserRow) -> UserAuthRecord:
    """把用户ORM行复制为脱离Session的身份内部投影。"""
    return UserAuthRecord(
        id=row.id,
        normalized_email=row.normalized_email,
        password_hash=row.password_hash,
        role=Role(row.role),
        status=row.status,
        token_version=row.token_version,
        quota_enabled=row.quota_enabled,
        quota_policy_key=row.quota_policy_key,
        created_at=row.created_at,
    )


def _guest_projection(row: GuestDeviceRow) -> GuestDeviceRecord:
    """把游客设备ORM行复制为脱离Session的领域投影。"""
    return GuestDeviceRecord(
        id=row.id,
        fingerprint_hmac=row.fingerprint_hmac,
        used_count=row.used_count,
        reserved_count=row.reserved_count,
        total_limit=row.total_limit,
        policy_version=row.policy_version,
        created_at=row.created_at,
        last_seen_at=row.last_seen_at,
    )


def _managed_projection(row: UserRow) -> ManagedUser:
    """把用户ORM行复制为管理员可见的脱敏投影。"""
    return ManagedUser(
        id=row.id,
        normalized_email=row.normalized_email,
        role=Role(row.role),
        status=UserStatus(row.status),
        created_at=row.created_at,
    )


def _raise_admin_write_error(
    database: Session,
    user_id: str,
    expected_role: Role,
    expected_status: UserStatus,
) -> None:
    """在原子UPDATE未命中后按不存在、CAS过期、最后管理员分类。"""
    row = database.scalar(select(UserRow).where(UserRow.id == user_id))
    if row is None:
        raise DomainError("not_found")
    if row.role != expected_role.value or row.status != expected_status.value:
        raise DomainError("revision_conflict")
    raise DomainError("permission_denied")


class IdentityRepository(IdentityRepositoryPort):
    """使用现有users与guest_devices完成卡04a六项身份持久化能力。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每个公开调用创建独立Session的工厂。

        Args:
            factory: 绑定已迁移SQLite文件库的Session工厂。
        """
        self._factory = factory

    def create_user(self, command: UserCreate) -> UserAuthRecord:
        """按服务器固定角色、状态与撤销版本创建注册用户。

        Args:
            command: 已规范化邮箱、密码哈希和服务器配额字段。

        Returns:
            提交成功后的完整身份内部投影。

        Raises:
            DomainError: 邮箱或服务端生成ID触发现有唯一键冲突。
        """
        try:
            with session_scope(self._factory) as database:
                row = UserRow(
                    id=command.id,
                    normalized_email=command.normalized_email,
                    password_hash=command.password_hash,
                    role=Role.USER.value,
                    status="enabled",
                    token_version=0,
                    quota_enabled=command.quota_enabled,
                    quota_policy_key=command.quota_policy_key,
                )
                database.add(row)
                database.flush()
                result = _user_projection(row)
        except IntegrityError:
            # 不保留底层异常链，避免SQL参数把邮箱或哈希带到公开traceback。
            raise DomainError("email_already_registered") from None
        return result

    def get_user_by_normalized_email(self, normalized_email: str) -> UserAuthRecord | None:
        """按规范邮箱读取用户，未命中返回None。

        Args:
            normalized_email: 已由身份服务规范化的ASCII邮箱。

        Returns:
            身份内部投影或None。
        """
        with session_scope(self._factory) as database:
            row = database.scalar(
                select(UserRow).where(UserRow.normalized_email == normalized_email)
            )
            return None if row is None else _user_projection(row)

    def get_user_by_id(self, user_id: str) -> UserAuthRecord | None:
        """按用户ID读取实时身份状态和撤销版本。

        Args:
            user_id: 访问令牌sub或可信内部用户ID。

        Returns:
            身份内部投影或None。
        """
        with session_scope(self._factory) as database:
            row = database.scalar(select(UserRow).where(UserRow.id == user_id))
            return None if row is None else _user_projection(row)

    def increment_token_version(self, user_id: str) -> UserAuthRecord:
        """以单条数据库算术UPDATE递增撤销版本并在提交后返回。

        Args:
            user_id: 要撤销全部现有访问令牌的用户ID。

        Returns:
            含新token_version的身份内部投影。

        Raises:
            DomainError: 用户不存在。
        """
        # 为什么：递增和值返回必须由同一条SQL线性化；先读后写会在多进程下丢更新。
        statement = (
            update(UserRow)
            .where(UserRow.id == user_id)
            .values(token_version=UserRow.token_version + 1)
            .returning(UserRow)
        )
        with session_scope(self._factory) as database:
            row = database.execute(statement).scalar_one_or_none()
            if row is None:
                raise DomainError("invalid_token")
            result = _user_projection(row)
        return result

    def change_password(
        self,
        user_id: str,
        expected_token_version: int,
        password_hash: str,
    ) -> UserAuthRecord:
        """以单条条件UPDATE原子替换密码哈希并递增撤销版本。

        Args:
            user_id: 目标注册用户ID。
            expected_token_version: 调用方读到的当前撤销版本，用于并发CAS。
            password_hash: 已由Argon2id生成的新哈希。

        Returns:
            提交后含+1版本与新哈希的身份内部投影。

        Raises:
            DomainError: 用户不存在、已停用或版本已被并发请求改变。
        """
        # 为什么：换哈希与递增版本必须是同一条SQL的同一次提交；先写哈希再单独递增
        # 会让并发改密互相覆盖，并在两条语句之间留下旧版本仍可用的窗口。
        statement = (
            update(UserRow)
            .where(
                UserRow.id == user_id,
                UserRow.token_version == expected_token_version,
                UserRow.status == "enabled",
            )
            .values(
                password_hash=password_hash,
                token_version=UserRow.token_version + 1,
            )
            .returning(UserRow)
        )
        with session_scope(self._factory) as database:
            row = database.execute(statement).scalar_one_or_none()
            if row is None:
                raise DomainError("invalid_token")
            return _user_projection(row)

    def get_or_create_guest_device(self, command: GuestDeviceCreate) -> GuestDeviceRecord:
        """按设备ID或HMAC取得现有行，否则以零计数创建新设备。

        Args:
            command: 服务端ID、HMAC、总限额与不透明策略版本。

        Returns:
            已有或新建游客设备的领域投影。

        Raises:
            DomainError: ID与HMAC碰撞到不同设备。
        """
        try:
            with session_scope(self._factory) as database:
                existing = database.scalar(
                    select(GuestDeviceRow).where(
                        or_(
                            GuestDeviceRow.id == command.id,
                            GuestDeviceRow.fingerprint_hmac == command.fingerprint_hmac,
                        )
                    )
                )
                if existing is not None:
                    if (
                        existing.id != command.id
                        or existing.fingerprint_hmac != command.fingerprint_hmac
                    ):
                        raise DomainError("invalid_device_credential")
                    return _guest_projection(existing)
                row = GuestDeviceRow(
                    id=command.id,
                    fingerprint_hmac=command.fingerprint_hmac,
                    used_count=0,
                    reserved_count=0,
                    total_limit=command.total_limit,
                    policy_version=command.policy_version,
                )
                database.add(row)
                database.flush()
                result = _guest_projection(row)
        except IntegrityError:
            # 并发创建同一命令时回读胜方；不匹配的唯一冲突仍按坏设备凭证拒绝。
            with session_scope(self._factory) as database:
                row = database.scalar(
                    select(GuestDeviceRow).where(
                        GuestDeviceRow.id == command.id,
                        GuestDeviceRow.fingerprint_hmac == command.fingerprint_hmac,
                    )
                )
                if row is None:
                    raise DomainError("invalid_device_credential") from None
                return _guest_projection(row)
        return result

    def get_guest_device(self, device_id: str) -> GuestDeviceRecord | None:
        """按服务端设备ID读取游客设备。

        Args:
            device_id: 游客凭证内的服务端设备主键。

        Returns:
            游客设备领域投影或None。
        """
        with session_scope(self._factory) as database:
            row = database.scalar(select(GuestDeviceRow).where(GuestDeviceRow.id == device_id))
            return None if row is None else _guest_projection(row)

    def create_or_promote_admin(
        self, command: UserCreate, *, reset_password: bool = False
    ) -> AdminBootstrapResult:
        """在单一事务内幂等创建、提升、启用并按需重置管理员密码。

        Args:
            command: 五字段身份创建命令；已有邮箱仅使用其可变目标值。
            reset_password: 已有账号是否把密码替换为命令中的新哈希。

        Returns:
            脱敏用户与本次实际变化标志。

        Raises:
            DomainError: ID碰撞到其他邮箱或底层唯一约束无法收敛。
        """
        # 为什么：先做冲突忽略INSERT会先取得SQLite写锁；随后读改同处一个事务，
        # 并发同邮箱不会出现两个调用都基于旧状态计算撤销版本的竞态。
        statement = (
            sqlite_insert(UserRow)
            .values(
                id=command.id,
                normalized_email=command.normalized_email,
                password_hash=command.password_hash,
                role=Role.ADMIN.value,
                status=UserStatus.ENABLED.value,
                token_version=0,
                quota_enabled=command.quota_enabled,
                quota_policy_key=command.quota_policy_key,
            )
            .on_conflict_do_nothing()
            .returning(UserRow.id)
        )
        with session_scope(self._factory) as database:
            inserted_id = database.execute(statement).scalar_one_or_none()
            row = database.scalar(
                select(UserRow).where(UserRow.normalized_email == command.normalized_email)
            )
            if row is None:
                raise DomainError("email_already_registered")
            if inserted_id is not None:
                return AdminBootstrapResult(
                    user=_managed_projection(row),
                    created=True,
                    role_changed=False,
                    status_changed=False,
                    password_reset=False,
                )

            role_changed = row.role != Role.ADMIN.value
            status_changed = row.status != UserStatus.ENABLED.value
            password_reset = reset_password and row.password_hash != command.password_hash
            if not (role_changed or status_changed or password_reset):
                return AdminBootstrapResult(
                    user=_managed_projection(row),
                    created=False,
                    role_changed=False,
                    status_changed=False,
                    password_reset=False,
                )
            values: dict[str, object] = {
                "role": Role.ADMIN.value,
                "status": UserStatus.ENABLED.value,
                "token_version": UserRow.token_version + 1,
            }
            if password_reset:
                values["password_hash"] = command.password_hash
            changed = database.execute(
                update(UserRow)
                .where(UserRow.id == row.id)
                .values(**values)
                .returning(UserRow)
            ).scalar_one()
            return AdminBootstrapResult(
                user=_managed_projection(changed),
                created=False,
                role_changed=role_changed,
                status_changed=status_changed,
                password_reset=password_reset,
            )

    def list_users(self, query: UserListQuery) -> ManagedUserPage:
        """按创建时间和ID稳定分页并返回脱敏用户。

        Args:
            query: 已通过领域校验的游标、上限及可选过滤条件。

        Returns:
            至多limit项及存在后页时的末项ID游标。

        Raises:
            DomainError: 游标用户不存在。
        """
        with session_scope(self._factory) as database:
            statement = select(UserRow)
            if query.cursor is not None:
                cursor_id = database.scalar(
                    select(UserRow.id).where(UserRow.id == query.cursor)
                )
                if cursor_id is None:
                    raise DomainError("invalid_auth_request")
                cursor_created_at = (
                    select(UserRow.created_at)
                    .where(UserRow.id == query.cursor)
                    .scalar_subquery()
                )
                # 为什么：SQLite服务端默认时间与Python绑定值可能有不同小数精度；
                # 在数据库内比较同一物理列可避免游标自身被误判为下一页。
                statement = statement.where(
                    or_(
                        UserRow.created_at > cursor_created_at,
                        and_(
                            UserRow.created_at == cursor_created_at,
                            UserRow.id > query.cursor,
                        ),
                    )
                )
            if query.role is not None:
                statement = statement.where(UserRow.role == query.role.value)
            if query.status is not None:
                statement = statement.where(UserRow.status == query.status.value)
            rows = tuple(
                database.scalars(
                    statement.order_by(UserRow.created_at.asc(), UserRow.id.asc()).limit(
                        query.limit + 1
                    )
                )
            )
            has_next = len(rows) > query.limit
            page_rows = rows[: query.limit]
            return ManagedUserPage(
                items=tuple(_managed_projection(row) for row in page_rows),
                next_cursor=page_rows[-1].id if has_next else None,
            )

    def set_role(
        self,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        role: Role,
    ) -> ManagedUser:
        """以单条条件UPDATE修改角色并守卫最后可用管理员。

        Args:
            user_id: 目标用户ID。
            expected_role: 调用方看到的当前角色。
            expected_status: 调用方看到的当前状态。
            role: 唯一要写入的新角色。

        Returns:
            提交后的脱敏用户投影；同值更新0写。
        """
        with session_scope(self._factory) as database:
            if role is expected_role:
                row = database.scalar(
                    select(UserRow).where(
                        UserRow.id == user_id,
                        UserRow.role == expected_role.value,
                        UserRow.status == expected_status.value,
                    )
                )
                if row is None:
                    _raise_admin_write_error(database, user_id, expected_role, expected_status)
                return _managed_projection(row)

            statement = update(UserRow).where(
                UserRow.id == user_id,
                UserRow.role == expected_role.value,
                UserRow.status == expected_status.value,
            )
            if expected_role is Role.ADMIN and expected_status is UserStatus.ENABLED:
                other = aliased(UserRow)
                # 为什么：另一名可用管理员必须成为同一UPDATE的谓词；先count后update
                # 会让两个并发事务都通过检查并把系统管理员降为零。
                statement = statement.where(
                    exists(
                        select(other.id).where(
                            other.id != user_id,
                            other.role == Role.ADMIN.value,
                            other.status == UserStatus.ENABLED.value,
                        )
                    )
                )
            row = database.execute(
                statement.values(
                    role=role.value,
                    token_version=UserRow.token_version + 1,
                ).returning(UserRow)
            ).scalar_one_or_none()
            if row is None:
                _raise_admin_write_error(database, user_id, expected_role, expected_status)
            return _managed_projection(row)

    def set_status(
        self,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        status: UserStatus,
    ) -> ManagedUser:
        """以单条条件UPDATE修改状态并守卫最后可用管理员。

        Args:
            user_id: 目标用户ID。
            expected_role: 调用方看到的当前角色。
            expected_status: 调用方看到的当前状态。
            status: 唯一要写入的新状态。

        Returns:
            提交后的脱敏用户投影；同值更新0写。
        """
        with session_scope(self._factory) as database:
            if status is expected_status:
                row = database.scalar(
                    select(UserRow).where(
                        UserRow.id == user_id,
                        UserRow.role == expected_role.value,
                        UserRow.status == expected_status.value,
                    )
                )
                if row is None:
                    _raise_admin_write_error(database, user_id, expected_role, expected_status)
                return _managed_projection(row)

            statement = update(UserRow).where(
                UserRow.id == user_id,
                UserRow.role == expected_role.value,
                UserRow.status == expected_status.value,
            )
            if expected_role is Role.ADMIN and expected_status is UserStatus.ENABLED:
                other = aliased(UserRow)
                # 为什么：停用最后管理员与角色降级共享同一原子守卫，不能把检查
                # 留在服务层，否则两个独立进程能互相停用成功。
                statement = statement.where(
                    exists(
                        select(other.id).where(
                            other.id != user_id,
                            other.role == Role.ADMIN.value,
                            other.status == UserStatus.ENABLED.value,
                        )
                    )
                )
            row = database.execute(
                statement.values(
                    status=status.value,
                    token_version=UserRow.token_version + 1,
                ).returning(UserRow)
            ).scalar_one_or_none()
            if row is None:
                _raise_admin_write_error(database, user_id, expected_role, expected_status)
            return _managed_projection(row)
