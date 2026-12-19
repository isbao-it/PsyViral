"""计量业务服务：服务端策略、会话归属、幂等预占与终决汇总。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from zoneinfo import ZoneInfo

from app.core.config import Settings
from app.domain.entities import (
    DomainError,
    PrincipalType,
    QuotaCheck,
    QuotaDecision,
    QuotaDimension,
    QuotaRejectReason,
    SessionOwner,
    UsageEvent,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
    UsageStatus,
)
from app.domain.ports import (
    IdentityRepositoryPort,
    QuotaPolicyPort,
    SessionRepositoryPort,
    UsageRepositoryPort,
)

_USER_UNLIMITED_POLICY = "user-unlimited-metering-v1"
_SYSTEM_POLICY = "system-metering-v1"


class ServerQuotaPolicy(QuotaPolicyPort):
    """只信任服务端身份记录，并把原子状态迁移委托给用量仓储。"""

    def __init__(
        self,
        usage_repository: UsageRepositoryPort,
        identity_repository: IdentityRepositoryPort,
    ) -> None:
        """注入用量与身份端口，不读取客户端计数或策略。

        Args:
            usage_repository: 提供主体幂等与原子状态机的仓储端口。
            identity_repository: 提供用户配额开关及游客建档策略的身份端口。
        """
        self._usage = usage_repository
        self._identities = identity_repository

    def check(self, request: QuotaCheck) -> QuotaDecision:
        """无副作用地读取服务端策略并返回提示性判定。

        Args:
            request: 可信主体、幂等键、任务类型与预计token。

        Returns:
            不含reservation_id的允许或次数额度拒绝结果。

        Raises:
            DomainError: 主体不存在或配置要求尚未实现的原子策略。
        """
        existing = self._usage.get_by_request_id(request.principal, request.request_id)
        if existing is not None:
            return QuotaDecision(allowed=True)
        if request.principal.principal_type is PrincipalType.GUEST:
            device = self._guest(request.principal)
            if device.used_count + device.reserved_count >= device.total_limit:
                return QuotaDecision(
                    allowed=False,
                    reason=QuotaRejectReason.REQUEST_COUNT_EXCEEDED,
                    dimension=QuotaDimension.REQUEST_COUNT,
                )
            return QuotaDecision(allowed=True)
        if request.principal.principal_type is PrincipalType.USER:
            user = self._user(request.principal)
            # 当前users没有任何可原子预占的预算列；开关开启时无论键名为何都不能免费放行。
            if user.quota_enabled:
                raise DomainError("quota_policy_unavailable")
        return QuotaDecision(allowed=True)

    def reserve(self, request: UsageReservation) -> UsageEvent:
        """以服务端策略版本覆盖来路值后调用数据库原子预占。

        Args:
            request: UsageMeter构造的预占命令。

        Returns:
            新建或主体幂等重放的用量事件。

        Raises:
            DomainError: 策略不可用、主体不存在或原子额度不足。
        """
        existing = self._usage.get_by_request_id(request.principal, request.request_id)
        if existing is not None:
            return existing
        trusted = request.model_copy(
            update={"policy_version": self.policy_version(request.principal)}
        )
        return self._usage.reserve(trusted)

    def settle(self, request: UsageSettlement) -> UsageEvent:
        """把结算命令原样委托给既有仓储状态机。"""
        return self._usage.settle(request)

    def release(self, principal: UsagePrincipal, request_id: str) -> UsageEvent:
        """把确定未调用Provider的预占交给既有仓储释放。"""
        return self._usage.release(principal, request_id)

    def policy_version(self, principal: UsagePrincipal) -> str:
        """返回主体当前持久化或内部冻结的服务端策略版本。

        Args:
            principal: 已认证的USER、GUEST或SYSTEM主体。

        Returns:
            将写入新用量事件的不透明精确版本键。

        Raises:
            DomainError: 主体不存在或用户启用了当前无法原子执行的策略。
        """
        if principal.principal_type is PrincipalType.GUEST:
            return self._guest(principal).policy_version
        if principal.principal_type is PrincipalType.USER:
            user = self._user(principal)
            if user.quota_enabled:
                raise DomainError("quota_policy_unavailable")
            return user.quota_policy_key or _USER_UNLIMITED_POLICY
        return _SYSTEM_POLICY

    def _guest(self, principal: UsagePrincipal):  # type: ignore[no-untyped-def]
        """读取游客建档记录，缺失时统一表现为不存在。"""
        record = self._identities.get_guest_device(principal.guest_device_id or "")
        if record is None:
            raise DomainError("not_found")
        return record

    def _user(self, principal: UsagePrincipal):  # type: ignore[no-untyped-def]
        """读取用户服务端配额配置，缺失时统一表现为不存在。"""
        record = self._identities.get_user_by_id(principal.user_id or "")
        if record is None:
            raise DomainError("not_found")
        return record


class UsageMeter:
    """按归属、幂等、策略、原子预占顺序编排一次生成用量。"""

    def __init__(
        self,
        *,
        policy: QuotaPolicyPort,
        usage_repository: UsageRepositoryPort,
        identity_repository: IdentityRepositoryPort,
        settings: Settings,
        session_repository: SessionRepositoryPort | None = None,
    ) -> None:
        """注入全部领域端口和04b冻结配置。

        Args:
            policy: 服务端策略与原子用量动作端口。
            usage_repository: 只用于主体幂等读取的既有仓储端口。
            identity_repository: 用于选择服务端持久化策略版本。
            settings: 业务日与失败计次冻结配置。
            session_repository: 可选会话归属端口；传session_id时必须提供。
        """
        self._policy = policy
        self._usage = usage_repository
        self._identities = identity_repository
        self._settings = settings
        self._sessions = session_repository
        self._business_zone = ZoneInfo(settings.quota_business_timezone)

    def check(self, request: QuotaCheck) -> QuotaDecision:
        """执行无副作用配额预检，结果不能替代reserve授权。"""
        return self._policy.check(request)

    def reserve(self, request: QuotaCheck, *, session_id: str | None = None) -> UsageEvent:
        """按冻结顺序校验归属、幂等和策略后执行原子预占。

        Args:
            request: 可信主体及本次生成键与预计token。
            session_id: 可选会话ID，必须属于同一主体且未软删。

        Returns:
            新建或幂等重放的RESERVED事件。

        Raises:
            DomainError: 会话/主体不存在、策略不可用或额度不足。
        """
        self._require_owned_session(request.principal, session_id)
        existing = self._usage.get_by_request_id(request.principal, request.request_id)
        if existing is not None:
            return existing
        decision = self._policy.check(request)
        if not decision.allowed:
            if decision.reason is not QuotaRejectReason.REQUEST_COUNT_EXCEEDED:
                raise DomainError("quota_policy_unavailable")
            # 为什么：check只是无副作用提示，不能成为授权终决；若在这里直接
            # 拒绝，并发同键败方会把赢家刚占满额度误判为新请求超限。继续进入
            # 仓储原子reserve后，同键回读赢家，新键才由条件UPDATE判定超限。
        reservation = UsageReservation(
            principal=request.principal,
            request_id=request.request_id,
            policy_version=self._policy_version(request.principal),
            reserved_tokens=request.estimated_tokens,
            session_id=session_id,
        )
        return self._policy.reserve(reservation)

    def settle(
        self,
        principal: UsagePrincipal,
        request_id: str,
        attempts: Sequence[tuple[int, int, float]],
    ) -> UsageEvent:
        """汇总可信模型attempts并按预占时点业务日结算一次。

        Args:
            principal: 已认证的真实用量主体。
            request_id: 已成功预占的幂等键。
            attempts: 每次Provider尝试的输入token、输出token和成本。

        Returns:
            首次SETTLED事件或原终态重放事件。

        Raises:
            DomainError: 输入非法、预占不存在或终态冲突。
        """
        existing = self._usage.get_by_request_id(principal, request_id)
        if existing is None or existing.status is UsageStatus.RELEASED:
            raise DomainError("invalid_usage_transition")
        if existing.status is UsageStatus.SETTLED:
            return existing
        input_tokens, output_tokens, estimated_cost = self._sum_attempts(attempts)
        return self._policy.settle(
            UsageSettlement(
                principal=principal,
                request_id=request_id,
                business_date=existing.created_at.astimezone(self._business_zone)
                .date()
                .isoformat(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=estimated_cost,
            )
        )

    def release(self, principal: UsagePrincipal, request_id: str) -> UsageEvent:
        """释放确定未进入Provider调用的预占事件。"""
        return self._policy.release(principal, request_id)

    def finalize_failure(
        self,
        principal: UsagePrincipal,
        request_id: str,
        *,
        provider_called: bool,
        attempts: Sequence[tuple[int, int, float]] = (),
        zero_consumption_proven: bool = False,
    ) -> UsageEvent:
        """按批准边界把失败请求释放或结算计一次。

        Args:
            principal: 已认证的真实用量主体。
            request_id: 已成功预占的幂等键。
            provider_called: Provider调用是否已经开始。
            attempts: 已知的真实token与成本；遥测未知时传空序列。
            zero_consumption_proven: 已调用但上游能可靠证明零消耗。

        Returns:
            RELEASED或SETTLED终态事件。
        """
        if not provider_called or zero_consumption_proven:
            return self.release(principal, request_id)
        return self.settle(principal, request_id, attempts)

    def _policy_version(self, principal: UsagePrincipal) -> str:
        """只从服务端身份记录选择新事件策略版本。"""
        if isinstance(self._policy, ServerQuotaPolicy):
            return self._policy.policy_version(principal)
        if principal.principal_type is PrincipalType.GUEST:
            guest = self._identities.get_guest_device(principal.guest_device_id or "")
            if guest is None:
                raise DomainError("not_found")
            return guest.policy_version
        if principal.principal_type is PrincipalType.USER:
            user = self._identities.get_user_by_id(principal.user_id or "")
            if user is None:
                raise DomainError("not_found")
            if user.quota_enabled:
                raise DomainError("quota_policy_unavailable")
            return user.quota_policy_key or _USER_UNLIMITED_POLICY
        return _SYSTEM_POLICY

    def _require_owned_session(
        self,
        principal: UsagePrincipal,
        session_id: str | None,
    ) -> None:
        """在任何幂等或策略读取前统一隐藏外来、缺失与软删会话。"""
        if session_id is None:
            return
        if self._sessions is None or principal.principal_type is PrincipalType.SYSTEM:
            raise DomainError("not_found")
        owner = SessionOwner(
            user_id=principal.user_id,
            guest_device_id=principal.guest_device_id,
        )
        if self._sessions.get_owned(session_id, owner) is None:
            raise DomainError("not_found")

    @staticmethod
    def _sum_attempts(
        attempts: Sequence[tuple[int, int, float]],
    ) -> tuple[int, int, float]:
        """严格验证并汇总可信attempts，拒绝隐式数值转换。"""
        input_total = 0
        output_total = 0
        cost_total = 0.0
        try:
            for input_tokens, output_tokens, estimated_cost in attempts:
                if (
                    type(input_tokens) is not int
                    or type(output_tokens) is not int
                    or input_tokens < 0
                    or output_tokens < 0
                    or isinstance(estimated_cost, bool)
                    or not isinstance(estimated_cost, (int, float))
                    or estimated_cost < 0
                    or not math.isfinite(estimated_cost)
                ):
                    raise DomainError("invalid_usage_input")
                input_total += input_tokens
                output_total += output_tokens
                cost_total += float(estimated_cost)
        except (TypeError, ValueError):
            raise DomainError("invalid_usage_input") from None
        return input_total, output_total, cost_total
