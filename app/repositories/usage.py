"""用量仓储：真实主体幂等、游客原子预占、结算与释放。"""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import and_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import GuestDevice as GuestDeviceRow
from app.db.models import UsageDaily as UsageDailyRow
from app.db.models import UsageEvent as UsageEventRow
from app.db.session import session_scope
from app.domain.entities import (
    DomainError,
    PrincipalType,
    UsageEvent,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
    UsageStatus,
)
from app.domain.ports import UsageRepositoryPort


def _principal_condition(principal: UsagePrincipal) -> ColumnElement[bool]:
    """构造同时匹配类型与真实主体ID的SQL条件。"""
    if principal.principal_type is PrincipalType.USER:
        return and_(
            UsageEventRow.principal_type == PrincipalType.USER.value,
            UsageEventRow.user_id == principal.user_id,
            UsageEventRow.guest_device_id.is_(None),
        )
    if principal.principal_type is PrincipalType.GUEST:
        return and_(
            UsageEventRow.principal_type == PrincipalType.GUEST.value,
            UsageEventRow.user_id.is_(None),
            UsageEventRow.guest_device_id == principal.guest_device_id,
        )
    return and_(
        UsageEventRow.principal_type == PrincipalType.SYSTEM.value,
        UsageEventRow.user_id.is_(None),
        UsageEventRow.guest_device_id.is_(None),
    )


def _event_projection(row: UsageEventRow) -> UsageEvent:
    """把用量ORM行复制为脱离Session的完整领域投影。"""
    return UsageEvent(
        id=row.id,
        principal_type=PrincipalType(row.principal_type),
        user_id=row.user_id,
        guest_device_id=row.guest_device_id,
        session_id=row.session_id,
        request_id=row.request_id,
        status=UsageStatus(row.status),
        counted_requests=row.counted_requests,
        reserved_tokens=row.reserved_tokens,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        estimated_cost=row.estimated_cost,
        policy_version=row.policy_version,
        created_at=row.created_at,
    )


def _principal_id(principal: UsagePrincipal) -> str:
    """返回日桶使用的多态主体键。"""
    if principal.user_id is not None:
        return principal.user_id
    if principal.guest_device_id is not None:
        return principal.guest_device_id
    return PrincipalType.SYSTEM.value


class UsageRepository(UsageRepositoryPort):
    """使用条件更新和部分唯一键实现不超卖且可重放的用量事件。"""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        """保存每个公开调用创建独立Session的工厂。

        Args:
            factory: 绑定真实SQLite文件库的Session工厂。
        """
        self._factory = factory

    def get_by_request_id(
        self,
        principal: UsagePrincipal,
        request_id: str,
    ) -> UsageEvent | None:
        """按真实主体与请求号读取事件，绝不串到同类型其他主体。

        Args:
            principal: 已通过领域真值表校验的可信主体。
            request_id: 上层提供的幂等请求号。

        Returns:
            匹配事件的领域投影；未命中为None。
        """
        statement = select(UsageEventRow).where(
            _principal_condition(principal),
            UsageEventRow.request_id == request_id,
        )
        with session_scope(self._factory) as database:
            row = database.scalar(statement)
            return None if row is None else _event_projection(row)

    def reserve(self, request: UsageReservation) -> UsageEvent:
        """先原子占游客额度，再在同一事务写入RESERVED事件。

        Args:
            request: 可信主体、幂等键、策略版本和预计token。

        Returns:
            首次创建或同一真实主体重放得到的事件。

        Raises:
            DomainError: 游客额度不足或主体父行不存在。
        """
        existing = self.get_by_request_id(request.principal, request.request_id)
        if existing is not None:
            return existing
        try:
            with session_scope(self._factory) as database:
                if request.principal.principal_type is PrincipalType.GUEST:
                    # 为什么：额度判断和reserved_count+1在一条UPDATE中完成；只有命中
                    # 一行才允许写事件，因此30个连接也不能越过设备总限额。
                    reserved = database.execute(
                        update(GuestDeviceRow)
                        .where(
                            GuestDeviceRow.id == request.principal.guest_device_id,
                            GuestDeviceRow.used_count + GuestDeviceRow.reserved_count
                            < GuestDeviceRow.total_limit,
                        )
                        .values(reserved_count=GuestDeviceRow.reserved_count + 1)
                    )
                    if reserved.rowcount != 1:
                        # 为什么：本事务首条语句就是写入，SQLite写锁已等待前一写者提交。
                        # 同事务回读能确定地区分同键重放与新键满额；不能先回滚再靠定时轮询
                        # 猜提交时机，也不能在UPDATE前加查询而引入过期的WAL读快照。
                        replay = database.scalar(
                            select(UsageEventRow).where(
                                _principal_condition(request.principal),
                                UsageEventRow.request_id == request.request_id,
                            )
                        )
                        if replay is not None:
                            return _event_projection(replay)
                        raise DomainError("quota_exceeded")
                row = UsageEventRow(
                    id=uuid4().hex,
                    principal_type=request.principal.principal_type.value,
                    user_id=request.principal.user_id,
                    guest_device_id=request.principal.guest_device_id,
                    session_id=request.session_id,
                    request_id=request.request_id,
                    status=UsageStatus.RESERVED.value,
                    counted_requests=0,
                    reserved_tokens=request.reserved_tokens,
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost=0,
                    policy_version=request.policy_version,
                )
                database.add(row)
                database.flush()
                result = _event_projection(row)
        except IntegrityError as error:
            # 为什么：唯一索引冲突只能在取得写锁后确定，赢家此时已提交；失败Session
            # 已由session_scope回滚，立即用新事务读取，避免沿用失效Session或旧快照。
            # 游客先占额再撞同键时，回滚也会撤销本次多占的额度，不会重复计数。
            replay = self.get_by_request_id(
                request.principal,
                request.request_id,
            )
            if replay is not None:
                return replay
            raise DomainError("not_found") from error
        return result

    def settle(self, request: UsageSettlement) -> UsageEvent:
        """把一次RESERVED事件结算为终态并只累计一个日桶请求。

        Args:
            request: 可信主体、请求号、显式业务日与真实token成本。

        Returns:
            首次结算或幂等重放得到的SETTLED事件。

        Raises:
            DomainError: 事件不存在、已释放或计数状态不一致。
        """
        with session_scope(self._factory) as database:
            terminal = database.execute(
                update(UsageEventRow)
                .where(
                    _principal_condition(request.principal),
                    UsageEventRow.request_id == request.request_id,
                    UsageEventRow.status == UsageStatus.RESERVED.value,
                )
                .values(
                    status=UsageStatus.SETTLED.value,
                    counted_requests=1,
                    input_tokens=request.input_tokens,
                    output_tokens=request.output_tokens,
                    estimated_cost=request.estimated_cost,
                )
            )
            if terminal.rowcount != 1:
                row = database.scalar(
                    select(UsageEventRow).where(
                        _principal_condition(request.principal),
                        UsageEventRow.request_id == request.request_id,
                    )
                )
                if row is not None and row.status == UsageStatus.SETTLED.value:
                    return _event_projection(row)
                raise DomainError("invalid_usage_transition")
            if request.principal.principal_type is PrincipalType.GUEST:
                guest = database.execute(
                    update(GuestDeviceRow)
                    .where(
                        GuestDeviceRow.id == request.principal.guest_device_id,
                        GuestDeviceRow.reserved_count > 0,
                    )
                    .values(
                        reserved_count=GuestDeviceRow.reserved_count - 1,
                        used_count=GuestDeviceRow.used_count + 1,
                    )
                )
                if guest.rowcount != 1:
                    raise DomainError("invalid_usage_transition")
            self._increment_daily(database, request)
            row = database.scalar(
                select(UsageEventRow).where(
                    _principal_condition(request.principal),
                    UsageEventRow.request_id == request.request_id,
                )
            )
            if row is None:
                raise DomainError("invalid_usage_transition")
            return _event_projection(row)

    def release(self, principal: UsagePrincipal, request_id: str) -> UsageEvent:
        """释放未调用模型的预占，重复释放返回同一RELEASED事件。

        Args:
            principal: 已通过领域真值表校验的可信主体。
            request_id: 要释放的幂等请求号。

        Returns:
            首次释放或重放得到的RELEASED事件。

        Raises:
            DomainError: 事件不存在或已经结算。
        """
        with session_scope(self._factory) as database:
            terminal = database.execute(
                update(UsageEventRow)
                .where(
                    _principal_condition(principal),
                    UsageEventRow.request_id == request_id,
                    UsageEventRow.status == UsageStatus.RESERVED.value,
                )
                .values(status=UsageStatus.RELEASED.value)
            )
            if terminal.rowcount != 1:
                row = database.scalar(
                    select(UsageEventRow).where(
                        _principal_condition(principal),
                        UsageEventRow.request_id == request_id,
                    )
                )
                if row is not None and row.status == UsageStatus.RELEASED.value:
                    return _event_projection(row)
                raise DomainError("invalid_usage_transition")
            if principal.principal_type is PrincipalType.GUEST:
                released = database.execute(
                    update(GuestDeviceRow)
                    .where(
                        GuestDeviceRow.id == principal.guest_device_id,
                        GuestDeviceRow.reserved_count > 0,
                    )
                    .values(reserved_count=GuestDeviceRow.reserved_count - 1)
                )
                if released.rowcount != 1:
                    raise DomainError("invalid_usage_transition")
            row = database.scalar(
                select(UsageEventRow).where(
                    _principal_condition(principal),
                    UsageEventRow.request_id == request_id,
                )
            )
            if row is None:
                raise DomainError("invalid_usage_transition")
            return _event_projection(row)

    @staticmethod
    def _increment_daily(database: Session, request: UsageSettlement) -> None:
        """把首次结算原子累加到显式业务日分桶。"""
        statement = insert(UsageDailyRow).values(
            principal_type=request.principal.principal_type.value,
            principal_id=_principal_id(request.principal),
            business_date=request.business_date,
            request_count=1,
            input_tokens=request.input_tokens,
            output_tokens=request.output_tokens,
            estimated_cost=request.estimated_cost,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[
                UsageDailyRow.principal_type,
                UsageDailyRow.principal_id,
                UsageDailyRow.business_date,
            ],
            set_={
                "request_count": UsageDailyRow.request_count + 1,
                "input_tokens": UsageDailyRow.input_tokens + request.input_tokens,
                "output_tokens": UsageDailyRow.output_tokens + request.output_tokens,
                "estimated_cost": UsageDailyRow.estimated_cost + request.estimated_cost,
            },
        )
        database.execute(statement)
