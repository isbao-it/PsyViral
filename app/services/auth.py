"""身份业务服务：注册登录、凭证验证、撤销、角色与可信主体。"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from threading import RLock

from app.core.config import Settings
from app.domain.entities import (
    AccessTokenClaims,
    AdminBootstrapResult,
    DomainError,
    GuestCredentialClaims,
    GuestDeviceCreate,
    ManagedUser,
    ManagedUserPage,
    PrincipalType,
    Role,
    UsagePrincipal,
    UserAuthRecord,
    UserCreate,
    UserIdentity,
    UserListQuery,
    UserStatus,
)
from app.domain.ports import (
    ClockPort,
    GuestCredentialPort,
    IdentityRepositoryPort,
    JwtPort,
    PasswordHasherPort,
)

_ASCII_EDGE_WHITESPACE = " \t\r\n\v\f"
_LOGGER = logging.getLogger(__name__)

# 卡12e用户拍板：新设密码统一8～128个Unicode code point；改动会影响HTTP与建管脚本。
MIN_PASSWORD_CODEPOINTS = 8
MAX_PASSWORD_CODEPOINTS = 128

_ACCOUNT_WINDOW_SECONDS = 15 * 60
_ACCOUNT_FAILURE_LIMIT = 5
_ACCOUNT_LOCK_SECONDS = 15 * 60
_LOGIN_IP_WINDOW_SECONDS = 5 * 60
_LOGIN_IP_FAILURE_LIMIT = 20
_LOGIN_IP_LOCK_SECONDS = 5 * 60
_REGISTER_IP_WINDOW_SECONDS = 10 * 60
_REGISTER_IP_LIMIT = 10
_MAX_RATE_LIMIT_KEYS = 10_000


class TooManyRequestsError(DomainError):
    """携带安全Retry-After秒数的固定限速领域错误。"""

    def __init__(self, retry_after: int) -> None:
        """创建不含账户、IP或桶键的429错误。

        Args:
            retry_after: 客户端再次尝试前至少等待的正整数秒数。
        """
        self.retry_after = max(1, retry_after)
        super().__init__("too_many_requests")


@dataclass(slots=True)
class _RateBucket:
    """保存单个HMAC键的滑动窗口、锁期与并发在途计数。"""

    window_seconds: float
    timestamps: deque[float] = field(default_factory=deque)
    locked_until: float = 0.0
    in_flight: int = 0


def validate_new_password(password: str) -> str:
    """校验新设密码为8至128个Unicode code point。

    Args:
        password: 尚未传入Argon2id的原始密码。

    Returns:
        通过长度校验的原密码，不做trim或Unicode改写。

    Raises:
        DomainError: 字符数不在用户批准范围内。
    """
    if not MIN_PASSWORD_CODEPOINTS <= len(password) <= MAX_PASSWORD_CODEPOINTS:
        raise DomainError("invalid_auth_request")
    return password


def validate_login_password(password: str) -> str:
    """只限制登录密码上限，以兼容既有短密码。

    Args:
        password: 尚未进入Argon2id验证的原始密码。

    Returns:
        未超过128个Unicode code point的原密码。

    Raises:
        DomainError: 字符数超过登录入口上限。
    """
    if len(password) > MAX_PASSWORD_CODEPOINTS:
        raise DomainError("invalid_auth_request")
    return password


class AuthRateLimiter:
    """为单个应用实例提供有界、线程安全的认证滑动窗口。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        key_secret: bytes | None = None,
        max_keys: int = _MAX_RATE_LIMIT_KEYS,
    ) -> None:
        """保存可注入单调时钟与进程随机HMAC密钥。

        Args:
            clock: 返回单调秒数；测试注入可推进时钟，生产使用monotonic。
            key_secret: 可选测试密钥；生产省略时为每个实例随机生成。
            max_keys: 活跃HMAC键上限，默认来自卡12e冻结契约。
        """
        if max_keys < 1:
            raise ValueError("max_keys_must_be_positive")
        self._clock = clock
        self._key_secret = key_secret or secrets.token_bytes(32)
        self._max_keys = max_keys
        self._buckets: dict[str, _RateBucket] = {}
        self._lock = RLock()

    def begin_login(self, email: str, client_ip: str) -> None:
        """在查库和验密前预检账户/IP锁并预留有界桶容量。

        Args:
            email: 原始登录邮箱；非法邮箱不会建立账户桶。
            client_ip: ASGI直连客户端地址，不接受X-Forwarded-For。

        Raises:
            TooManyRequestsError: 任一桶锁定或容量无法安全预留。
        """
        now = self._clock()
        keys = self._login_keys(email, client_ip)
        with self._lock:
            self._purge_expired(now)
            missing = [item for item in keys if item[0] not in self._buckets]
            if len(self._buckets) + len(missing) > self._max_keys:
                self._raise_limited("capacity", self._capacity_retry_after(now))
            created: list[str] = []
            for key, _, window_seconds in missing:
                self._buckets[key] = _RateBucket(window_seconds=window_seconds)
                created.append(key)
            for key, bucket_kind, _ in keys:
                bucket = self._buckets[key]
                self._prune_bucket(bucket, now)
                if bucket.locked_until > now:
                    for created_key in created:
                        self._discard_if_inactive(created_key)
                    self._raise_limited(bucket_kind, bucket.locked_until - now)
            for key, _, _ in keys:
                self._buckets[key].in_flight += 1

    def login_failed(self, email: str, client_ip: str, error_code: str) -> None:
        """记录可计数登录失败，并在阈值当次转为429。

        Args:
            email: 原始登录邮箱。
            client_ip: ASGI直连客户端地址。
            error_code: 下游认证失败码；只计invalid_credentials/invalid_email。
        """
        now = self._clock()
        all_keys = self._login_keys(email, client_ip)
        counted_kinds = {"login_ip"}
        if error_code == "invalid_credentials":
            counted_kinds.add("account")
        elif error_code != "invalid_email":
            self.login_aborted(email, client_ip)
            return
        blocked: list[tuple[str, float]] = []
        with self._lock:
            for key, bucket_kind, window_seconds in all_keys:
                bucket = self._buckets.get(key)
                if bucket is None:
                    if len(self._buckets) >= self._max_keys:
                        blocked.append(("capacity", self._capacity_retry_after(now)))
                        continue
                    bucket = _RateBucket(window_seconds=window_seconds)
                    self._buckets[key] = bucket
                self._prune_bucket(bucket, now)
                if bucket_kind in counted_kinds:
                    bucket.timestamps.append(now)
                    limit, lock_seconds = self._failure_policy(bucket_kind)
                    if len(bucket.timestamps) >= limit:
                        bucket.locked_until = now + lock_seconds
                        blocked.append((bucket_kind, lock_seconds))
                bucket.in_flight = max(0, bucket.in_flight - 1)
                self._discard_if_inactive(key)
        if blocked:
            bucket_kind, retry_after = max(blocked, key=lambda item: item[1])
            self._raise_limited(bucket_kind, retry_after)

    def login_succeeded(self, email: str, client_ip: str) -> None:
        """成功后清账户桶并仅释放IP在途占位，不清IP失败历史。"""
        keys = self._login_keys(email, client_ip)
        with self._lock:
            for key, bucket_kind, _ in keys:
                bucket = self._buckets.get(key)
                if bucket is None:
                    continue
                if bucket_kind == "account":
                    bucket.timestamps.clear()
                    bucket.locked_until = 0.0
                bucket.in_flight = max(0, bucket.in_flight - 1)
                self._discard_if_inactive(key)

    def login_aborted(self, email: str, client_ip: str) -> None:
        """非计数异常发生时只释放预检占位，不改变失败历史。"""
        with self._lock:
            for key, _, _ in self._login_keys(email, client_ip):
                bucket = self._buckets.get(key)
                if bucket is None:
                    continue
                bucket.in_flight = max(0, bucket.in_flight - 1)
                self._discard_if_inactive(key)

    def begin_password_change(self, email: str) -> None:
        """改密验密前预检并预留与登录共享的账户桶。

        Args:
            email: 已实时认证用户的规范邮箱；非法邮箱不建桶。

        Raises:
            TooManyRequestsError: 账户桶锁定或容量无法安全预留。
        """
        now = self._clock()
        key = self._account_key(email)
        if key is None:
            return
        with self._lock:
            self._purge_expired(now)
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._raise_limited("capacity", self._capacity_retry_after(now))
                bucket = _RateBucket(window_seconds=_ACCOUNT_WINDOW_SECONDS)
                self._buckets[key] = bucket
            self._prune_bucket(bucket, now)
            if bucket.locked_until > now:
                self._discard_if_inactive(key)
                self._raise_limited("account", bucket.locked_until - now)
            bucket.in_flight += 1

    def password_change_failed(self, email: str, error_code: str) -> None:
        """只把旧密码错误计入共享账户桶，第5次当次转429。

        Args:
            email: 已实时认证用户的规范邮箱。
            error_code: 下游失败码；只有invalid_credentials计数，其余只释放占位。
        """
        if error_code != "invalid_credentials":
            self.password_change_aborted(email)
            return
        now = self._clock()
        key = self._account_key(email)
        if key is None:
            return
        blocked: tuple[str, float] | None = None
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    blocked = ("capacity", self._capacity_retry_after(now))
                else:
                    bucket = _RateBucket(window_seconds=_ACCOUNT_WINDOW_SECONDS)
                    self._buckets[key] = bucket
            if bucket is not None:
                self._prune_bucket(bucket, now)
                bucket.timestamps.append(now)
                if len(bucket.timestamps) >= _ACCOUNT_FAILURE_LIMIT:
                    bucket.locked_until = now + _ACCOUNT_LOCK_SECONDS
                    blocked = ("account", _ACCOUNT_LOCK_SECONDS)
                bucket.in_flight = max(0, bucket.in_flight - 1)
                self._discard_if_inactive(key)
        if blocked is not None:
            self._raise_limited(*blocked)

    def password_change_succeeded(self, email: str) -> None:
        """成功改密清共享账户桶并释放在途占位。"""
        key = self._account_key(email)
        if key is None:
            return
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return
            bucket.timestamps.clear()
            bucket.locked_until = 0.0
            bucket.in_flight = max(0, bucket.in_flight - 1)
            self._discard_if_inactive(key)

    def password_change_aborted(self, email: str) -> None:
        """策略、同值、并发失配或内部异常只释放占位，不改变失败历史。"""
        key = self._account_key(email)
        if key is None:
            return
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return
            bucket.in_flight = max(0, bucket.in_flight - 1)
            self._discard_if_inactive(key)

    def check_registration(self, client_ip: str) -> None:
        """记录一次注册请求，第11次起返回窗口剩余秒数。

        Args:
            client_ip: ASGI直连客户端地址。

        Raises:
            TooManyRequestsError: 窗口已满或有界容量无法接纳新IP。
        """
        now = self._clock()
        key = self._hmac_key("register-ip", client_ip)
        with self._lock:
            self._purge_expired(now)
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._raise_limited("capacity", self._capacity_retry_after(now))
                bucket = _RateBucket(window_seconds=_REGISTER_IP_WINDOW_SECONDS)
                self._buckets[key] = bucket
            self._prune_bucket(bucket, now)
            if len(bucket.timestamps) >= _REGISTER_IP_LIMIT:
                retry_after = bucket.timestamps[0] + _REGISTER_IP_WINDOW_SECONDS - now
                self._raise_limited("register_ip", retry_after)
            bucket.timestamps.append(now)

    def _account_key(self, email: str) -> str | None:
        """只生成与登录共享的规范邮箱HMAC账户桶键。"""
        try:
            normalized_email = _normalize_email(email)
        except DomainError:
            return None
        return self._hmac_key("login-account", normalized_email)

    def _login_keys(self, email: str, client_ip: str) -> list[tuple[str, str, float]]:
        """生成不含原始标识的登录桶键及窗口元数据。"""
        keys: list[tuple[str, str, float]] = []
        try:
            normalized_email = _normalize_email(email)
        except DomainError:
            normalized_email = None
        if normalized_email is not None:
            keys.append(
                (
                    self._hmac_key("login-account", normalized_email),
                    "account",
                    _ACCOUNT_WINDOW_SECONDS,
                )
            )
        keys.append(
            (
                self._hmac_key("login-ip", client_ip),
                "login_ip",
                _LOGIN_IP_WINDOW_SECONDS,
            )
        )
        return keys

    def _hmac_key(self, namespace: str, value: str) -> str:
        """用实例随机秘密把邮箱/IP转换为不可逆桶键。"""
        payload = f"{namespace}\0{value}".encode()
        return hmac.new(self._key_secret, payload, hashlib.sha256).hexdigest()

    @staticmethod
    def _failure_policy(bucket_kind: str) -> tuple[int, float]:
        """返回账户或IP失败阈值与锁定秒数。"""
        if bucket_kind == "account":
            return _ACCOUNT_FAILURE_LIMIT, _ACCOUNT_LOCK_SECONDS
        return _LOGIN_IP_FAILURE_LIMIT, _LOGIN_IP_LOCK_SECONDS

    @staticmethod
    def _prune_bucket(bucket: _RateBucket, now: float) -> None:
        """清除滑动窗口外时间戳并释放已到期锁。"""
        cutoff = now - bucket.window_seconds
        while bucket.timestamps and bucket.timestamps[0] <= cutoff:
            bucket.timestamps.popleft()
        if bucket.locked_until <= now:
            bucket.locked_until = 0.0

    def _purge_expired(self, now: float) -> None:
        """先清理全部过期键，为新键腾出冻结容量。"""
        for key in tuple(self._buckets):
            bucket = self._buckets[key]
            self._prune_bucket(bucket, now)
            self._discard_if_inactive(key)

    def _discard_if_inactive(self, key: str) -> None:
        """删除无窗口、无锁且无在途请求的桶。"""
        bucket = self._buckets.get(key)
        if (
            bucket is not None
            and not bucket.timestamps
            and bucket.locked_until == 0.0
            and bucket.in_flight == 0
        ):
            del self._buckets[key]

    def _capacity_retry_after(self, now: float) -> float:
        """计算有界容量最早可能释放的正数等待时间。"""
        candidates: list[float] = []
        for bucket in self._buckets.values():
            if bucket.locked_until > now:
                candidates.append(bucket.locked_until - now)
            if bucket.timestamps:
                candidates.append(bucket.timestamps[0] + bucket.window_seconds - now)
        positive = [candidate for candidate in candidates if candidate > 0]
        return min(positive, default=1.0)

    @staticmethod
    def _raise_limited(bucket_kind: str, retry_after: float) -> None:
        """只记录固定字段并抛出向上取整的安全等待时间。"""
        _LOGGER.warning(
            "auth_rate_limit event=blocked bucket_kind=%s outcome=too_many_requests",
            bucket_kind,
        )
        raise TooManyRequestsError(math.ceil(max(retry_after, 0.001)))


def _normalize_email(email: str) -> str:
    """按MVP规则修剪ASCII边缘空白并规范为ASCII小写。"""
    normalized = email.strip(_ASCII_EDGE_WHITESPACE)
    if (
        not normalized
        or len(normalized) > 254
        or not normalized.isascii()
        or normalized.count("@") != 1
    ):
        raise DomainError("invalid_email")
    local, domain = normalized.split("@")
    if not local or not domain:
        raise DomainError("invalid_email")
    return normalized.lower()


def _public_identity(record: UserAuthRecord) -> UserIdentity:
    """从身份内部记录提取不含秘密和配额字段的公开身份。"""
    return UserIdentity(
        id=record.id,
        normalized_email=record.normalized_email,
        role=record.role,
    )


class AuthService:
    """只通过领域端口编排卡04a身份行为，不接触ORM或SQL。"""

    def __init__(
        self,
        repository: IdentityRepositoryPort,
        password_hasher: PasswordHasherPort,
        jwt_port: JwtPort,
        guest_credential_port: GuestCredentialPort,
        clock: ClockPort,
        settings: Settings,
    ) -> None:
        """注入身份仓储、三类凭证能力、显式时钟与冻结配置。

        Args:
            repository: 用户和游客设备身份仓储。
            password_hasher: 固定Argon2id密码能力。
            jwt_port: 固定HS256访问令牌能力。
            guest_credential_port: 独立HMAC游客凭证能力。
            clock: 返回带时区UTC时间的时钟。
            settings: 卡04认证与封闭测试配额配置。
        """
        self._repository = repository
        self._password_hasher = password_hasher
        self._jwt = jwt_port
        self._guest_credential = guest_credential_port
        self._clock = clock
        self._settings = settings

    def register(self, email: str, password: str) -> UserIdentity:
        """规范邮箱、哈希密码并创建固定USER/enabled/version0用户。

        Args:
            email: 仅支持卡04冻结ASCII规则的邮箱。
            password: 只在当前调用内传给Argon2id的明文密码。

        Returns:
            不含密码哈希、状态、版本和配额字段的用户身份。

        Raises:
            DomainError: 邮箱非法、重复或哈希后端不可用。
        """
        normalized_email = _normalize_email(email)
        password_hash = self._password_hasher.hash(validate_new_password(password))
        record = self._repository.create_user(
            UserCreate(
                id=secrets.token_hex(16),
                normalized_email=normalized_email,
                password_hash=password_hash,
                quota_enabled=self._settings.quota_enabled,
                quota_policy_key=self._settings.quota_policy_key,
            )
        )
        return _public_identity(record)

    def login(self, email: str, password: str) -> tuple[UserIdentity, str]:
        """验证规范邮箱、密码与enabled状态后签发访问令牌。

        Args:
            email: 仅支持卡04冻结ASCII规则的邮箱。
            password: 待验证明文密码。

        Returns:
            脱敏用户身份与新访问令牌。

        Raises:
            DomainError: 邮箱非法，或账号、密码、状态任一不允许登录。
        """
        validate_login_password(password)
        normalized_email = _normalize_email(email)
        record = self._repository.get_user_by_normalized_email(normalized_email)
        if record is None or record.status != "enabled":
            raise DomainError("invalid_credentials")
        if not self._password_hasher.verify(password, record.password_hash):
            raise DomainError("invalid_credentials")
        return _public_identity(record), self._issue_access_token(record)

    def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str,
        rate_limiter: AuthRateLimiter | None = None,
    ) -> str:
        """校验新密策略与当前密码后，单事务换哈希并重签当前访问令牌。

        Args:
            user_id: 已由Cookie令牌实时认证的注册用户ID。
            current_password: 用户提交的当前密码，只在本调用内传给Argon2id。
            new_password: 用户提交的新密码，先过统一8～128 code point策略。
            rate_limiter: 共享账户限速器；只把旧密错误计入login-account桶。

        Returns:
            用提交后版本签发的新访问令牌。

        Raises:
            DomainError: 新密不合规、当前用户失效、旧密错误、同值或CAS失配。
            TooManyRequestsError: 共享账户桶第5次失败或仍处锁定期。
        """
        # 为什么：先做策略与旧密，再CAS换密；只有凭据错误计数，避免策略错误
        # 把用户提前锁死，也避免Argon2成为无限可试的入口。
        validate_new_password(new_password)
        record = self._repository.get_user_by_id(user_id)
        if record is None or record.status != "enabled":
            raise DomainError("invalid_token")
        if rate_limiter is not None:
            rate_limiter.begin_password_change(record.normalized_email)
        try:
            if not self._password_hasher.verify(current_password, record.password_hash):
                raise DomainError("invalid_credentials")
            if new_password == current_password:
                raise DomainError("invalid_auth_request")
            new_hash = self._password_hasher.hash(new_password)
            updated = self._repository.change_password(user_id, record.token_version, new_hash)
        except DomainError as error:
            if rate_limiter is not None:
                rate_limiter.password_change_failed(record.normalized_email, error.code)
            raise
        except Exception:
            if rate_limiter is not None:
                rate_limiter.password_change_aborted(record.normalized_email)
            raise
        if rate_limiter is not None:
            rate_limiter.password_change_succeeded(record.normalized_email)
        return self._issue_access_token(updated)

    def authenticate_user(self, token: str) -> UserIdentity:
        """验签后实时读取用户status、role与token_version。

        Args:
            token: 待验证HS256访问令牌。

        Returns:
            当前数据库角色对应的脱敏用户身份。

        Raises:
            DomainError: 令牌或实时用户状态、撤销版本无效。
        """
        claims = self._jwt.decode(token, self._clock.now())
        record = self._repository.get_user_by_id(claims.sub)
        if (
            record is None
            or record.status != "enabled"
            or record.token_version != claims.token_version
        ):
            raise DomainError("invalid_token")
        return _public_identity(record)

    def revoke_user_tokens(self, user_id: str) -> int:
        """原子递增用户撤销版本，使提交前全部访问令牌失效。

        Args:
            user_id: 可信调用方提供的用户ID。

        Returns:
            数据库提交后的新token_version。

        Raises:
            DomainError: 用户不存在。
        """
        return self._repository.increment_token_version(user_id).token_version

    def issue_guest_credential(self) -> tuple[str, str]:
        """创建随机第一方设备秘密、设备行与无自动TTL游客凭证。

        Returns:
            只交给客户端保存的原始设备秘密和匿名凭证。

        Raises:
            DomainError: 游客凭证配置或设备建档失败。
        """
        raw_device_id = secrets.token_urlsafe(32)
        fingerprint = self._guest_credential.fingerprint(raw_device_id)
        record = self._repository.get_or_create_guest_device(
            GuestDeviceCreate(
                id=secrets.token_hex(16),
                fingerprint_hmac=fingerprint,
                total_limit=self._settings.guest_total_limit,
                policy_version=self._settings.guest_quota_policy_version,
            )
        )
        token = self._guest_credential.encode(
            GuestCredentialClaims(
                device_id=record.id,
                fingerprint_hmac=fingerprint,
                iss=self._settings.jwt_issuer,
                aud=self._settings.jwt_audience,
                iat=self._clock.now(),
            )
        )
        return raw_device_id, token

    def guest_principal(self, raw_device_id: str, token: str) -> UsagePrincipal:
        """验证游客令牌、原始设备秘密与数据库HMAC三方绑定。

        Args:
            raw_device_id: 客户端保存、数据库不落明文的设备秘密。
            token: 绑定服务端设备ID和HMAC摘要的游客凭证。

        Returns:
            只含真实设备主键的GUEST用量主体。

        Raises:
            DomainError: 凭证、设备秘密或数据库记录任一不匹配。
        """
        try:
            claims = self._guest_credential.decode(token, self._clock.now())
            fingerprint = self._guest_credential.fingerprint(raw_device_id)
            record = self._repository.get_guest_device(claims.device_id)
            if (
                record is None
                or not secrets.compare_digest(fingerprint, claims.fingerprint_hmac)
                or not secrets.compare_digest(record.fingerprint_hmac, claims.fingerprint_hmac)
            ):
                raise DomainError("invalid_device_credential")
            return UsagePrincipal(
                principal_type=PrincipalType.GUEST,
                guest_device_id=record.id,
            )
        except DomainError as error:
            if error.code == "invalid_device_credential":
                raise
            raise DomainError("invalid_device_credential") from None

    def user_principal(self, token: str) -> UsagePrincipal:
        """从有效访问令牌构造唯一用户ID的可信USER主体。

        Args:
            token: 待实时验证的用户访问令牌。

        Returns:
            USER类型可信用量主体。
        """
        identity = self.authenticate_user(token)
        return UsagePrincipal(principal_type=PrincipalType.USER, user_id=identity.id)

    def trusted_system_principal(self) -> UsagePrincipal:
        """为仅能直接调用服务层的内部任务构造无用户ID的SYSTEM主体。"""
        return UsagePrincipal(principal_type=PrincipalType.SYSTEM)

    def principal_from_untrusted(
        self,
        principal_type: PrincipalType,
        *,
        user_token: str | None = None,
        raw_device_id: str | None = None,
        guest_token: str | None = None,
    ) -> UsagePrincipal:
        """把外部身份材料转换为可信主体并拒绝客户端指定SYSTEM。

        Args:
            principal_type: 外部声称的USER或GUEST类型。
            user_token: USER类型访问令牌。
            raw_device_id: GUEST类型原始设备秘密。
            guest_token: GUEST类型游客凭证。

        Returns:
            经相应凭证验证的USER或GUEST主体。

        Raises:
            DomainError: SYSTEM伪造、凭证缺失或主体组合非法。
        """
        if principal_type is PrincipalType.SYSTEM:
            raise DomainError("permission_denied")
        if principal_type is PrincipalType.USER and user_token is not None:
            return self.user_principal(user_token)
        if (
            principal_type is PrincipalType.GUEST
            and raw_device_id is not None
            and guest_token is not None
        ):
            return self.guest_principal(raw_device_id, guest_token)
        raise DomainError("principal_mismatch")

    def require_role(self, principal: UsagePrincipal, required_role: Role) -> None:
        """按数据库实时角色执行USER到ADMIN的最小权限检查。

        Args:
            principal: 由本服务凭证方法构造的可信主体。
            required_role: 当前操作要求的最低注册用户角色。

        Raises:
            DomainError: 主体不是有效USER或实时角色不足。
        """
        if principal.principal_type is not PrincipalType.USER or principal.user_id is None:
            raise DomainError("permission_denied")
        record = self._repository.get_user_by_id(principal.user_id)
        if record is None or record.status != "enabled":
            raise DomainError("permission_denied")
        hierarchy = {Role.USER: 0, Role.ADMIN: 1}
        if hierarchy[record.role] < hierarchy[required_role]:
            raise DomainError("permission_denied")

    def _issue_access_token(self, record: UserAuthRecord) -> str:
        """按当前显式时钟和配置期限签发六声明访问令牌。"""
        issued_at = self._clock.now()
        return self._jwt.encode(
            AccessTokenClaims(
                sub=record.id,
                token_version=record.token_version,
                iss=self._settings.jwt_issuer,
                aud=self._settings.jwt_audience,
                iat=issued_at,
                exp=issued_at + timedelta(seconds=self._settings.jwt_access_ttl_seconds),
            )
        )


class AdminUserService:
    """编排管理员引导、列表、授权与危险用户状态变更。"""

    def __init__(
        self,
        repository: IdentityRepositoryPort,
        password_hasher: PasswordHasherPort,
        auth_service: AuthService | None,
        settings: Settings,
    ) -> None:
        """注入身份仓储、Argon2id能力、实时授权服务与配额默认配置。

        Args:
            repository: 执行真库游标、CAS与最后管理员守卫的身份仓储。
            password_hasher: 只在引导调用栈内接收明文的哈希端口。
            auth_service: HTTP调用时执行实时ADMIN复核；本机引导可不装配。
            settings: 新建管理员沿用的服务端配额默认值。
        """
        self._repository = repository
        self._password_hasher = password_hasher
        self._auth = auth_service
        self._settings = settings

    def bootstrap_admin(
        self, email: str, password: str, *, reset_password: bool = False
    ) -> AdminBootstrapResult:
        """规范邮箱并幂等创建、提升或重新启用管理员。

        Args:
            email: 卡04 ASCII规则邮箱，只用于当前调用，不进入日志。
            password: 只传给Argon2id端口的明文密码。
            reset_password: 已有用户是否显式替换密码哈希。

        Returns:
            脱敏管理员投影与实际变化布尔值。

        Side Effects:
            写入users；真实角色、状态或密码变化会原子撤销旧token。
        """
        normalized_email = _normalize_email(email)
        command = UserCreate(
            id=secrets.token_hex(16),
            normalized_email=normalized_email,
            password_hash=self._password_hasher.hash(validate_new_password(password)),
            quota_enabled=self._settings.quota_enabled,
            quota_policy_key=self._settings.quota_policy_key,
        )
        result = self._repository.create_or_promote_admin(
            command, reset_password=reset_password
        )
        _LOGGER.info(
            "admin_user_change",
            extra={
                "event": "admin_bootstrap",
                "actor_user_id": None,
                "target_user_id": result.user.id,
                "field": "role_status_password",
                "old_value": None,
                "new_value": "ADMIN/enabled",
                "outcome": "success",
            },
        )
        return result

    def list_users(
        self, principal: UsagePrincipal, query: UserListQuery
    ) -> ManagedUserPage:
        """实时复核ADMIN后返回稳定分页的脱敏用户列表。

        Args:
            principal: Cookie认证得到的可信USER主体。
            query: 已校验的游标、上限及过滤条件。

        Returns:
            脱敏用户页。
        """
        self._require_admin(principal)
        return self._repository.list_users(query)

    def set_role(
        self,
        principal: UsagePrincipal,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        role: Role,
    ) -> ManagedUser:
        """实时授权后以CAS改变其他用户角色并禁止自我降级。

        Args:
            principal: Cookie认证得到的可信ADMIN主体。
            user_id: 目标用户ID。
            expected_role: 管理员列表中看到的目标角色。
            expected_status: 管理员列表中看到的目标状态。
            role: 唯一要写入的新角色。

        Returns:
            变更后脱敏用户投影。

        Side Effects:
            真实变化写users并撤销目标旧token；结果写脱敏结构化日志。
        """
        self._require_admin(principal)
        if principal.user_id == user_id and role is Role.USER:
            self._log_change(principal, user_id, "role", expected_role.value, role.value, "denied")
            raise DomainError("permission_denied")
        try:
            result = self._repository.set_role(
                user_id, expected_role, expected_status, role
            )
        except DomainError as error:
            self._log_change(
                principal, user_id, "role", expected_role.value, role.value, error.code
            )
            raise
        self._log_change(
            principal, user_id, "role", expected_role.value, result.role.value, "success"
        )
        return result

    def set_status(
        self,
        principal: UsagePrincipal,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        status: UserStatus,
    ) -> ManagedUser:
        """实时授权后以CAS改变其他用户状态并禁止自我停用。

        Args:
            principal: Cookie认证得到的可信ADMIN主体。
            user_id: 目标用户ID。
            expected_role: 管理员列表中看到的目标角色。
            expected_status: 管理员列表中看到的目标状态。
            status: 唯一要写入的新状态。

        Returns:
            变更后脱敏用户投影。

        Side Effects:
            真实变化写users并撤销目标旧token；结果写脱敏结构化日志。
        """
        self._require_admin(principal)
        if principal.user_id == user_id and status is UserStatus.DISABLED:
            self._log_change(
                principal,
                user_id,
                "status",
                expected_status.value,
                status.value,
                "denied",
            )
            raise DomainError("permission_denied")
        try:
            result = self._repository.set_status(
                user_id, expected_role, expected_status, status
            )
        except DomainError as error:
            self._log_change(
                principal,
                user_id,
                "status",
                expected_status.value,
                status.value,
                error.code,
            )
            raise
        self._log_change(
            principal,
            user_id,
            "status",
            expected_status.value,
            result.status.value,
            "success",
        )
        return result

    @staticmethod
    def _log_change(
        principal: UsagePrincipal,
        target_user_id: str,
        field: str,
        old_value: str,
        new_value: str,
        outcome: str,
    ) -> None:
        """只记录允许字段，不把邮箱、秘密或token版本交给日志系统。"""
        _LOGGER.info(
            "admin_user_change",
            extra={
                "event": "admin_user_change",
                "actor_user_id": principal.user_id,
                "target_user_id": target_user_id,
                "field": field,
                "old_value": old_value,
                "new_value": new_value,
                "outcome": outcome,
            },
        )

    def _require_admin(self, principal: UsagePrincipal) -> None:
        """要求HTTP组合根装配真实AuthService并实时复核ADMIN。"""
        if self._auth is None:
            raise DomainError("auth_configuration_invalid")
        self._auth.require_role(principal, Role.ADMIN)
