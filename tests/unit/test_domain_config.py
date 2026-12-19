"""卡01配置默认值、覆盖、校验和保密测试。"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def config_error_code(exc_info: pytest.ExceptionInfo[ValidationError]) -> str:
    """从配置校验错误上下文提取稳定错误码。"""
    error = exc_info.value.errors()[0]["ctx"]["error"]
    return error.code


def load_settings() -> Settings:
    """禁用项目 .env 后加载配置，保证测试只受显式环境变量影响。"""
    return Settings(_env_file=None)


def test_config_defaults_are_for_closed_testing(monkeypatch: pytest.MonkeyPatch) -> None:
    """封闭测试默认值应固定，但不代表公网配额政策。"""
    for name in (
        "WEEKLY_DAYS",
        "HOT_WINDOW_WEEKS",
        "GUEST_TOTAL_LIMIT",
        "QUOTA_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = load_settings()

    assert settings.weekly_days == 7
    assert settings.hot_window_weeks == 4
    assert settings.guest_total_limit == 5
    assert settings.quota_enabled is False


def test_config_environment_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法环境变量应覆盖模型路由、限额与评分参数。"""
    monkeypatch.setenv("BATCH_MODEL", "batch-test")
    monkeypatch.setenv("CREATIVE_MODEL", "creative-test")
    monkeypatch.setenv("GUEST_TOTAL_LIMIT", "8")
    monkeypatch.setenv("SCORING_VERSION", "score-v2")
    monkeypatch.setenv("SCORING_CATEGORY_WEIGHT", "0.4")
    monkeypatch.setenv("SCORING_HEAT_WEIGHT", "0.2")
    monkeypatch.setenv("SCORING_RELEVANCE_WEIGHT", "0.4")

    settings = load_settings()

    assert settings.batch_model == "batch-test"
    assert settings.creative_model == "creative-test"
    assert settings.guest_total_limit == 8
    assert settings.scoring_version == "score-v2"
    assert settings.scoring_category_weight == pytest.approx(0.4)
    assert settings.scoring_heat_weight == pytest.approx(0.2)
    assert settings.scoring_relevance_weight == pytest.approx(0.4)


def test_config_rejects_non_positive_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """非正窗口或限额应以稳定配置错误码失败。"""
    monkeypatch.setenv("GUEST_TOTAL_LIMIT", "0")

    with pytest.raises(ValidationError) as exc_info:
        load_settings()

    assert config_error_code(exc_info) == "invalid_config_value"


def test_config_rejects_invalid_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    """权重越界或总和不为一时应拒绝配置。"""
    monkeypatch.setenv("SCORING_CATEGORY_WEIGHT", "0.5")
    monkeypatch.setenv("SCORING_HEAT_WEIGHT", "0.3")
    monkeypatch.setenv("SCORING_RELEVANCE_WEIGHT", "0.3")

    with pytest.raises(ValidationError) as exc_info:
        load_settings()

    assert config_error_code(exc_info) == "invalid_config_value"


def test_config_rejects_invalid_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    """不存在的 IANA 时区应拒绝加载。"""
    monkeypatch.setenv("TIMEZONE", "Mars/Olympus")

    with pytest.raises(ValidationError) as exc_info:
        load_settings()

    assert config_error_code(exc_info) == "invalid_config_value"


def test_config_does_not_expose_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置 repr、序列化和其他字段错误均不得泄露密钥。"""
    secret = "card01-test-secret"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    settings = load_settings()

    assert settings.openai_api_key is not None
    assert settings.openai_api_key.get_secret_value() == secret
    assert secret not in repr(settings)
    assert secret not in json.dumps(settings.model_dump(mode="json"))

    monkeypatch.setenv("GUEST_TOTAL_LIMIT", "0")
    with pytest.raises(ValidationError) as exc_info:
        load_settings()
    assert secret not in str(exc_info.value)


def test_quota_policy_key_may_be_none_when_quota_disabled() -> None:
    """关闭配额时允许策略键为空，以表达公网策略尚未批准。"""
    settings = load_settings()

    assert settings.quota_enabled is False
    assert settings.quota_policy_key is None


@pytest.mark.parametrize("value", ["yes", "maybe", "1"])
def test_bilibili_http_rejects_non_boolean_text_before_literal_parse(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """真实HTTP开关非法文本统一使用采集配置错误码。"""
    monkeypatch.setenv("BILIBILI_HTTP_ENABLED", value)
    with pytest.raises(ValidationError) as exc_info:
        load_settings()
    assert config_error_code(exc_info) == "invalid_collection_config"


@pytest.mark.parametrize("secret", [None, "short"])
def test_bilibili_http_requires_long_author_secret_when_enabled(
    monkeypatch: pytest.MonkeyPatch, secret: str | None
) -> None:
    """启用匿名采集时必须提供至少32字节的作者HMAC密钥。"""
    monkeypatch.setenv("BILIBILI_HTTP_ENABLED", "true")
    monkeypatch.delenv("BILIBILI_AUTHOR_HMAC_SECRET", raising=False)
    if secret is not None:
        monkeypatch.setenv("BILIBILI_AUTHOR_HMAC_SECRET", secret)
    with pytest.raises(ValidationError) as exc_info:
        load_settings()
    assert config_error_code(exc_info) == "invalid_collection_config"
