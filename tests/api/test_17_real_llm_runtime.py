"""卡17组合根与配置：三态互斥、四闸不变、脱敏告警、静态范围与质量门。"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.adapters.dev_llm_stub import DevLLMStub
from app.adapters.openai_compatible_llm import OpenAICompatibleLLM
from app.core.config import Settings
from app.domain.entities import DomainError, Message, MessageRole, StructuredCaseAnalysis
from app.main import (
    UnconfiguredFacade,
    _AuditedOpenAICompatibleLLM,
    _RecordingDevLLMStub,
    build_runtime,
)

_CANARY = "card17-canary-key-9f3a"
_PRICE_SOURCE = "https://llm.example.test/pricing@2026-09-21"


def _settings(**overrides: Any) -> Settings:
    """构造不读取工作区 `.env` 的显式配置（显式值优先于环境变量）。"""
    values: dict[str, Any] = {
        "_env_file": None,
        "app_env": "production",
        "llm_provider": "disabled",
        "jwt_secret": SecretStr("j" * 48),
        "guest_device_hmac_secret": SecretStr("g" * 48),
        "cookie_secure": False,
        "deepseek_api_key": SecretStr(_CANARY),
    }
    values.update(overrides)
    return Settings(**values)


def _dev_settings() -> Settings:
    """返回四闸齐全的development开发桩配置。"""
    return _settings(
        app_env="development",
        llm_provider="dev_stub",
        dev_llm_stub_ack="I_ACCEPT_FAKE_LOCAL_CONTENT",
        data_path="data/dev-llm-stub",
    )


def _real_settings() -> Settings:
    """返回合法真实Provider配置，密钥取deepseek来源。"""
    return _settings(
        llm_provider="openai_compatible",
        llm_base_url="https://llm.example.test/v1",
        llm_api_key_source="deepseek",
        llm_input_price_per_million=1.0,
        llm_output_price_per_million=2.0,
        llm_price_source=_PRICE_SOURCE,
        batch_model="deepseek-chat",
        creative_model="deepseek-chat",
    )


def _database_url(tmp_path: Path, name: str) -> str:
    """返回测试专用SQLite URL。"""
    return f"sqlite:///{(tmp_path / name).as_posix()}"


def _wired_llm(runtime: Any) -> object:
    """从运行时创作服务取出真正接线的LLM实现。"""
    return runtime.facade._creative._trend._llm


def test_17_bg01_default_disabled_and_dev_stub_four_gates_are_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认仍关闭且不装配真实链；卡16四闸矩阵与既有错误逐项不变。"""
    # 为什么清环境：本机DSH会把.env注入进程环境，而“默认值”断言必须只看代码默认。
    for name in ("APP_ENV", "DATA_PATH", "DEV_LLM_STUB_ACK", "LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    default = Settings(_env_file=None)
    assert (default.app_env, default.llm_provider) == ("production", "disabled")
    assert default.llm_base_url == "https://api.deepseek.com/v1"
    assert default.batch_model == "deepseek-chat"
    assert default.creative_model == "deepseek-chat"
    assert default.llm_api_key_source == "deepseek"
    assert default.llm_structured_output_mode == "prompt_json"
    assert default.llm_timeout_seconds == 30
    runtime = build_runtime(default)
    assert isinstance(runtime.facade, UnconfiguredFacade)

    production = build_runtime(_settings(), database_url=_database_url(tmp_path, "prod.sqlite3"))
    assert production.facade._creative is None

    for overrides in (
        {"llm_provider": "dev_stub"},
        {
            "app_env": "production",
            "llm_provider": "dev_stub",
            "dev_llm_stub_ack": "I_ACCEPT_FAKE_LOCAL_CONTENT",
            "data_path": "data/dev-llm-stub",
        },
        {
            "app_env": "development",
            "llm_provider": "dev_stub",
            "dev_llm_stub_ack": "WRONG",
            "data_path": "data/dev-llm-stub",
        },
        {
            "app_env": "development",
            "llm_provider": "dev_stub",
            "dev_llm_stub_ack": "I_ACCEPT_FAKE_LOCAL_CONTENT",
            "data_path": "data",
        },
        {"llm_provider": "openai"},
    ):
        with pytest.raises((DomainError, ValidationError)) as error:
            _settings(**dict(overrides))
        assert "invalid_config_value" in str(error.value)


def test_17_bg01_runtime_wires_exactly_one_provider_and_redacted_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """三模式各自唯一接线，真实WARNING只含provider/model/price source且无canary。"""
    with caplog.at_level(logging.WARNING, logger="app.main"):
        disabled = build_runtime(
            _settings(), database_url=_database_url(tmp_path, "disabled.sqlite3")
        )
        assert disabled.facade._creative is None
        assert [item for item in caplog.records if item.name == "app.main"] == []

        stub_runtime = build_runtime(
            _dev_settings(), database_url=_database_url(tmp_path, "stub.sqlite3")
        )
        assert isinstance(_wired_llm(stub_runtime), _RecordingDevLLMStub)
        assert "llm_provider=dev_stub" in caplog.text

        caplog.clear()
        real_runtime = build_runtime(
            _real_settings(), database_url=_database_url(tmp_path, "real.sqlite3")
        )
        wired = _wired_llm(real_runtime)
        assert isinstance(wired, _AuditedOpenAICompatibleLLM)
        assert isinstance(wired._llm, OpenAICompatibleLLM)
        assert "llm_provider=openai_compatible" in caplog.text
        assert "deepseek-chat" in caplog.text
        assert _PRICE_SOURCE in caplog.text

    for surface in (caplog.text, repr(wired), str(wired)):
        assert _CANARY not in surface
        assert "Authorization" not in surface


def test_17_bg08_dev_stub_contract_and_env_example_safe_defaults() -> None:
    """开发桩零成本确定性语义不变，`.env.example` 只有安全默认与空secret。"""
    stub = DevLLMStub()
    payload = {
        "case_id": "case-1",
        "revision": 1,
        "sources": [
            {
                "kind": "TRANSCRIPT_SEGMENT",
                "source_id": "seg-1",
                "field": "text",
                "value": "主角先示弱再反转。",
            }
        ],
        "active_categories": [{"category_id": "cat-1", "name": "反转", "definition": "意料之外"}],
        "active_terms": [{"term_id": "term-1", "canonical_name": "共情", "definition": "情绪共鸣"}],
    }
    messages = (
        Message(role=MessageRole.SYSTEM, content="系统"),
        Message(role=MessageRole.USER, content=json.dumps(payload, ensure_ascii=False)),
    )
    first = stub.generate_metered(messages, StructuredCaseAnalysis, "CASE_ANALYSIS", "req-1")
    second = stub.generate_metered(messages, StructuredCaseAnalysis, "CASE_ANALYSIS", "req-1")
    assert first == second
    attempt = first.attempts[0]
    assert (attempt.input_tokens, attempt.output_tokens, attempt.estimated_cost) == (0, 0, 0.0)
    assert attempt.zero_consumption_proven is True
    assert attempt.provider_called is True
    assert attempt.retryable is False
    assert attempt.retry_after_seconds is None
    assert first.output.summary.startswith("【开发桩】")

    text_value = Path(".env.example").read_text(encoding="utf-8")
    for expected in (
        "APP_ENV=production",
        "LLM_PROVIDER=disabled",
        "DEV_LLM_STUB_ACK=",
        "DATA_PATH=data/dev-llm-stub",
        "I_ACCEPT_FAKE_LOCAL_CONTENT",
        "LLM_BASE_URL=",
        "LLM_API_KEY=",
        "LLM_API_KEY_SOURCE=deepseek",
        "LLM_INPUT_PRICE_PER_MILLION=",
        "LLM_OUTPUT_PRICE_PER_MILLION=",
        "LLM_PRICE_SOURCE=",
    ):
        assert expected in text_value
    assert "sk-" not in text_value
    assert _CANARY not in text_value
    for line in text_value.splitlines():
        stripped = line.strip()
        if stripped.startswith(("JWT_SECRET=", "GUEST_DEVICE_HMAC_SECRET=")) or stripped.endswith(
            "_API_KEY="
        ):
            assert stripped.endswith("=")


def test_17_bg08_no_forbidden_layers_dependencies_or_new_packages() -> None:
    """真实适配器不依赖agent/service，API不导入仓储，依赖清单逐字不变。"""
    source = Path(inspect.getsourcefile(OpenAICompatibleLLM) or "").read_text(encoding="utf-8")
    assert "app.agents" not in source
    assert "app.services" not in source
    assert "app.repositories" not in source
    assert "verify=False" not in source
    assert "follow_redirects=True" not in source
    assert "trust_env=True" not in source

    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {
        "__future__",
        "collections",
        "dataclasses",
        "hashlib",
        "httpx",
        "json",
        "pydantic",
        "time",
        "typing",
        "app",
    }
    assert "openai" not in imported

    routes = Path("app/api/routes.py").read_text(encoding="utf-8")
    assert "app.repositories" not in routes

    dependencies = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    assert dependencies == [
        "alembic",
        "argon2-cffi==25.1.0",
        "apscheduler",
        "fastapi",
        "faster-whisper==1.2.1",
        "httpx",
        "opencc-python-reimplemented==0.1.7",
        "passlib[bcrypt]",
        "pydantic>=2",
        "pydantic-settings",
        "pytest",
        "pytest-asyncio",
        "pytest-cov",
        "python-jose[cryptography]",
        "ruff",
        "sqlalchemy>=2.0",
        "uvicorn",
    ]


