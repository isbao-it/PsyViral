"""卡04a定向性能基线；无批准SLA，只记录真实原始耗时。"""

from __future__ import annotations

import json
import math
import platform
import secrets
import sqlite3
import statistics
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from argon2 import extract_parameters
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.core.config import Settings
from app.domain.entities import UsageReservation, UsageSettlement
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.auth import AuthService


def _measure(operation) -> list[float]:  # type: ignore[no-untyped-def]
    """按perf_counter_ns记录一次操作的30个毫秒耗时。"""
    values = []
    for _ in range(30):
        started = perf_counter_ns()
        operation()
        values.append((perf_counter_ns() - started) / 1_000_000)
    return values


def _summary(values: list[float]) -> dict[str, object]:
    """返回30个原始值、median与nearest-rank p95。"""
    rank = math.ceil(0.95 * len(values))
    return {
        "raw_ms": [round(value, 6) for value in values],
        "median_ms": round(statistics.median(values), 6),
        "p95_ms": round(sorted(values)[rank - 1], 6),
    }


def test_auth_usage_directed_performance(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
    password: str,
) -> None:
    """测量真Argon2、含库读JWT验证和GUEST预占结算各30次并复核落库。"""
    settings = Settings(
        _env_file=None,
        jwt_secret=secrets.token_urlsafe(48),
        guest_device_hmac_secret=secrets.token_urlsafe(48),
        jwt_access_ttl_seconds=60,
        guest_total_limit=33,
    )

    class FixedClock:
        """为性能样本提供不会漂移的显式UTC时间。"""

        def now(self) -> Any:
            """返回固定时间。"""
            from datetime import UTC, datetime

            return datetime(2026, 9, 16, tzinfo=UTC)

    clock = FixedClock()
    hasher = Argon2PasswordHasher()
    service = AuthService(
        repository=IdentityRepository(auth_factory),
        password_hasher=hasher,
        jwt_port=JoseJwtAdapter(settings),
        guest_credential_port=HmacGuestCredentialAdapter(settings),
        clock=clock,
        settings=settings,
    )
    service.register("perf@example.com", password)
    _, access_token = service.login("perf@example.com", password)
    password_hash = hasher.hash(password)
    raw_device_id, guest_token = service.issue_guest_credential()
    guest = service.guest_principal(raw_device_id, guest_token)
    usage = UsageRepository(auth_factory)

    for _ in range(3):
        assert hasher.verify(password, password_hash)
        assert service.authenticate_user(access_token).normalized_email == "perf@example.com"
    argon_ms = _measure(lambda: hasher.verify(password, password_hash))
    jwt_ms = _measure(lambda: service.authenticate_user(access_token))

    request_index = 0

    def reserve_and_settle() -> None:
        nonlocal request_index
        request_id = f"perf-{request_index}"
        request_index += 1
        usage.reserve(
            UsageReservation(
                principal=guest,
                request_id=request_id,
                policy_version=settings.guest_quota_policy_version,
            )
        )
        usage.settle(
            UsageSettlement(
                principal=guest,
                request_id=request_id,
                business_date="2026-09-16",
                input_tokens=1,
                output_tokens=1,
                estimated_cost=0.125,
            )
        )

    for _ in range(3):
        reserve_and_settle()
    usage_ms = _measure(reserve_and_settle)

    with auth_db.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM usage_events")).scalar_one() == 33
        assert (
            connection.execute(
                text("SELECT count(*) FROM usage_events WHERE status='SETTLED'")
            ).scalar_one()
            == 33
        )
        assert connection.execute(
            text("SELECT used_count,reserved_count,total_limit FROM guest_devices")
        ).one() == (33, 0, 33)
        assert connection.execute(
            text(
                "SELECT request_count,input_tokens,output_tokens,estimated_cost "
                "FROM usage_daily WHERE principal_type='GUEST'"
            )
        ).one() == (33, 33, 33, 4.125)

    parameters = extract_parameters(password_hash)
    database_path = Path(str(auth_db.url.database))
    evidence = {
        "argon2_verify": _summary(argon_ms),
        "jwt_verify_with_database_read": _summary(jwt_ms),
        "guest_reserve_settle": _summary(usage_ms),
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "sqlite": sqlite3.sqlite_version,
            "database_bytes": database_path.stat().st_size,
        },
        "argon2": {
            "type": parameters.type.name,
            "memory_cost_kib": parameters.memory_cost,
            "time_cost": parameters.time_cost,
            "parallelism": parameters.parallelism,
            "hash_len": parameters.hash_len,
            "salt_len": parameters.salt_len,
        },
    }
    print("PERF_AUTH=" + json.dumps(evidence, ensure_ascii=False, sort_keys=True))
