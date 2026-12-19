"""卡12g自助改密：与登录共享的账户桶限速及可注入单调时钟。"""

from __future__ import annotations

import pytest

from app.services.auth import AuthRateLimiter, TooManyRequestsError


class MonotonicClock:
    """提供可精确推进且不依赖真实等待的单调时钟。"""

    def __init__(self) -> None:
        """从零秒开始记录测试时间。"""
        self.current = 0.0

    def __call__(self) -> float:
        """返回当前测试秒数。"""
        return self.current

    def advance(self, seconds: float) -> None:
        """推进指定秒数，不阻塞测试线程。"""
        self.current += seconds


def test_password_change_account_bucket_shares_login_failures_and_expires_with_fake_clock() -> None:
    """登录错密与改密旧密错合计第5次锁15分钟，其它错误不计，成功清桶，到期恢复。"""
    clock = MonotonicClock()
    limiter = AuthRateLimiter(clock=clock, key_secret=b"p" * 32)
    email = "Shared@Example.test"
    ip = "203.0.113.30"

    # 4次登录错密已占用共享账户桶；第5次改密的旧密错误必须在同一桶触发429。
    for _ in range(4):
        limiter.begin_login(email, ip)
        limiter.login_failed(email, ip, "invalid_credentials")
    limiter.begin_password_change(email)
    with pytest.raises(TooManyRequestsError) as threshold:
        limiter.password_change_failed(email, "invalid_credentials")
    assert threshold.value.retry_after == 900

    # 锁定期内改密预检同样拒绝；该桶不建立登录IP锁定。
    with pytest.raises(TooManyRequestsError) as locked:
        limiter.begin_password_change(email)
    assert locked.value.retry_after == 900
    limiter.begin_login("unrelated@example.test", ip)
    limiter.login_succeeded("unrelated@example.test", ip)

    # 新密不合规等非凭据错误只释放在途占位，不占用第5次计数。
    policy_email = "policy@example.test"
    limiter.begin_password_change(policy_email)
    limiter.password_change_failed(policy_email, "invalid_auth_request")
    for _ in range(4):
        limiter.begin_password_change(policy_email)
        limiter.password_change_failed(policy_email, "invalid_credentials")
    limiter.begin_password_change(policy_email)
    with pytest.raises(TooManyRequestsError) as counted:
        limiter.password_change_failed(policy_email, "invalid_credentials")
    assert counted.value.retry_after == 900

    # 成功改密清账户桶：此前4次失败清零后重新从第1次累计。
    reset_email = "reset@example.test"
    for _ in range(4):
        limiter.begin_password_change(reset_email)
        limiter.password_change_failed(reset_email, "invalid_credentials")
    limiter.begin_password_change(reset_email)
    limiter.password_change_succeeded(reset_email)
    for _ in range(4):
        limiter.begin_password_change(reset_email)
        limiter.password_change_failed(reset_email, "invalid_credentials")
    limiter.begin_password_change(reset_email)
    with pytest.raises(TooManyRequestsError):
        limiter.password_change_failed(reset_email, "invalid_credentials")

    # 到期前1毫秒仍锁，推进满15分钟后恢复并可用新密码登录同一账户。
    clock.advance(899.999)
    with pytest.raises(TooManyRequestsError) as almost:
        limiter.begin_password_change(email)
    assert almost.value.retry_after == 1
    clock.advance(0.001)
    limiter.begin_password_change(email)
    limiter.password_change_succeeded(email)

    # 非法邮箱与未知桶都必须安全return，绝不抛出或建立旁路桶。
    limiter.begin_password_change("not-an-email")
    limiter.password_change_failed("not-an-email", "invalid_credentials")
    limiter.password_change_succeeded("not-an-email")
    limiter.password_change_aborted("not-an-email")
    limiter.password_change_succeeded("never-seen@example.test")
    limiter.password_change_aborted("never-seen@example.test")
    limiter.password_change_failed("fresh@example.test", "invalid_credentials")

    # 有界容量满时改密预检与失败归因都失败关闭。
    capped_clock = MonotonicClock()
    capped = AuthRateLimiter(clock=capped_clock, key_secret=b"q" * 32, max_keys=1)
    capped.check_registration("203.0.113.60")
    with pytest.raises(TooManyRequestsError):
        capped.begin_password_change("cap@example.test")
    with pytest.raises(TooManyRequestsError):
        capped.password_change_failed("cap2@example.test", "invalid_credentials")
