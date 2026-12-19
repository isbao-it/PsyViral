"""卡12e密码策略与进程内认证限速器。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from app.core.config import Settings
from app.domain.entities import DomainError, Role, UserAuthRecord
from app.services.auth import AuthRateLimiter, AuthService, TooManyRequestsError


class MonotonicClock:
    """提供可精确推进且不依赖真实等待的单调时钟。"""

    def __init__(self) -> None:
        """从零开始记录测试秒数。"""
        self.current = 0.0

    def __call__(self) -> float:
        """返回当前测试秒数。"""
        return self.current

    def advance(self, seconds: float) -> None:
        """推进指定秒数，不阻塞测试线程。"""
        self.current += seconds


class RepositorySpy:
    """只实现密码策略测试会触达的身份仓储方法。"""

    def __init__(self, record: UserAuthRecord | None = None) -> None:
        """保存可选登录记录并统计哈希前后的仓储调用。"""
        self.record = record
        self.created = []
        self.lookup_count = 0

    def create_user(self, command):
        """记录创建命令并返回可登录投影。"""
        self.created.append(command)
        return UserAuthRecord(
            id=command.id,
            normalized_email=command.normalized_email,
            password_hash=command.password_hash,
            role=Role.USER,
            status="enabled",
            token_version=0,
            quota_enabled=command.quota_enabled,
            quota_policy_key=command.quota_policy_key,
            created_at=datetime(2026, 9, 19, tzinfo=UTC),
        )

    def get_user_by_normalized_email(self, normalized_email: str):
        """返回固定记录并统计查询次数。"""
        del normalized_email
        self.lookup_count += 1
        return self.record


class HasherSpy:
    """记录密码哈希与验证次数，不执行昂贵Argon2id。"""

    def __init__(self, *, verified: bool = True) -> None:
        """保存固定验证结果。"""
        self.verified = verified
        self.hash_calls = 0
        self.verify_calls = 0

    def hash(self, password: str) -> str:
        """统计调用并返回不含明文的固定哈希占位。"""
        del password
        self.hash_calls += 1
        return "hashed"

    def verify(self, password: str, password_hash: str) -> bool:
        """统计调用并返回固定结果。"""
        del password, password_hash
        self.verify_calls += 1
        return self.verified


class JwtStub:
    """提供登录成功所需的最小JWT端口。"""

    def encode(self, claims) -> str:
        """返回固定令牌。"""
        del claims
        return "token"


class UtcClock:
    """提供AuthService签发令牌所需的固定UTC时间。"""

    def now(self) -> datetime:
        """返回固定UTC时刻。"""
        return datetime(2026, 9, 19, tzinfo=UTC)


def _service(repository: RepositorySpy, hasher: HasherSpy) -> AuthService:
    """装配仅供密码边界测试使用的AuthService。"""
    settings = Settings(jwt_secret="j" * 32, guest_device_hmac_secret="g" * 32)
    return AuthService(repository, hasher, JwtStub(), object(), UtcClock(), settings)


@pytest.mark.parametrize("length", [8, 128])
def test_register_accepts_approved_password_boundaries(length: int) -> None:
    """8与128个Unicode code point在哈希前均被接受。"""
    repository = RepositorySpy()
    hasher = HasherSpy()

    _service(repository, hasher).register("user@example.test", "密" * length)

    assert hasher.hash_calls == 1
    assert len(repository.created) == 1


@pytest.mark.parametrize("password", ["密" * 7, "密" * 129, " " * 7])
def test_register_rejects_password_outside_policy_before_hash(password: str) -> None:
    """7/129字符与不足8字符的空格口令在Argon2id前固定拒绝。"""
    repository = RepositorySpy()
    hasher = HasherSpy()

    with pytest.raises(DomainError, match="invalid_auth_request"):
        _service(repository, hasher).register("user@example.test", password)

    assert hasher.hash_calls == 0
    assert repository.created == []


def test_login_only_enforces_maximum_and_preserves_historical_short_password() -> None:
    """登录允许历史短密码，但129字符必须在verify前拒绝。"""
    record = UserAuthRecord(
        id="user-1",
        normalized_email="user@example.test",
        password_hash="hashed",
        role=Role.USER,
        status="enabled",
        token_version=0,
        quota_enabled=False,
        quota_policy_key=None,
        created_at=datetime(2026, 9, 19, tzinfo=UTC),
    )
    repository = RepositorySpy(record)
    hasher = HasherSpy()
    service = _service(repository, hasher)

    service.login("user@example.test", "short")
    assert hasher.verify_calls == 1

    with pytest.raises(DomainError, match="invalid_auth_request"):
        service.login("user@example.test", "x" * 129)
    assert hasher.verify_calls == 1


def test_account_bucket_locks_on_fifth_failure_and_expires_exactly() -> None:
    """账户第5次失败锁15分钟，到期前1毫秒拒绝、到期恢复。"""
    clock = MonotonicClock()
    limiter = AuthRateLimiter(clock=clock, key_secret=b"a" * 32)
    email = "User@Example.test"

    for _ in range(4):
        limiter.begin_login(email, "203.0.113.7")
        limiter.login_failed(email, "203.0.113.7", "invalid_credentials")
    limiter.begin_login(email, "203.0.113.7")
    with pytest.raises(TooManyRequestsError) as threshold:
        limiter.login_failed(email, "203.0.113.7", "invalid_credentials")
    assert threshold.value.retry_after == 900

    clock.advance(899.999)
    with pytest.raises(TooManyRequestsError) as locked:
        limiter.begin_login(email, "203.0.113.7")
    assert locked.value.retry_after == 1

    clock.advance(0.001)
    limiter.begin_login(email, "203.0.113.7")
    limiter.login_succeeded(email, "203.0.113.7")


def test_success_clears_only_account_bucket_while_ip_failures_remain() -> None:
    """成功登录重置账户失败，但不能替同IP清除喷射记录。"""
    clock = MonotonicClock()
    limiter = AuthRateLimiter(clock=clock, key_secret=b"b" * 32)
    ip = "203.0.113.8"

    for index in range(19):
        email = f"user{index}@example.test"
        limiter.begin_login(email, ip)
        limiter.login_failed(email, ip, "invalid_credentials")
    limiter.begin_login("valid@example.test", ip)
    limiter.login_succeeded("valid@example.test", ip)
    limiter.begin_login("last@example.test", ip)
    with pytest.raises(TooManyRequestsError) as threshold:
        limiter.login_failed("last@example.test", ip, "invalid_credentials")
    assert threshold.value.retry_after == 300


def test_success_resets_account_failure_count_to_zero() -> None:
    """账户成功后此前4次失败清零，后续重新从第1次累计。"""
    limiter = AuthRateLimiter(clock=MonotonicClock(), key_secret=b"h" * 32)
    email = "reset@example.test"
    ip = "203.0.113.10"

    for _ in range(4):
        limiter.begin_login(email, ip)
        limiter.login_failed(email, ip, "invalid_credentials")
    limiter.begin_login(email, ip)
    limiter.login_succeeded(email, ip)

    for _ in range(4):
        limiter.begin_login(email, ip)
        limiter.login_failed(email, ip, "invalid_credentials")
    limiter.begin_login(email, ip)
    with pytest.raises(TooManyRequestsError):
        limiter.login_failed(email, ip, "invalid_credentials")


def test_bad_email_counts_only_ip_and_capacity_fails_closed() -> None:
    """非法邮箱不建账户桶；新键超过有界容量时直接失败关闭。"""
    clock = MonotonicClock()
    limiter = AuthRateLimiter(clock=clock, key_secret=b"c" * 32, max_keys=2)

    limiter.begin_login("bad-email", "203.0.113.1")
    limiter.login_failed("bad-email", "203.0.113.1", "invalid_email")
    limiter.check_registration("203.0.113.2")
    with pytest.raises(TooManyRequestsError):
        limiter.check_registration("203.0.113.3")


def test_registration_window_is_thread_safe_and_allows_only_ten() -> None:
    """同IP并发进入注册门时最多10个成功，不越过冻结阈值。"""
    limiter = AuthRateLimiter(clock=MonotonicClock(), key_secret=b"d" * 32)

    def attempt() -> bool:
        try:
            limiter.check_registration("203.0.113.9")
        except TooManyRequestsError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(lambda _: attempt(), range(20)))

    assert results.count(True) == 10
    assert results.count(False) == 10
