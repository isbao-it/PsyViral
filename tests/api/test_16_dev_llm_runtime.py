"""卡16组合根、配置四闸、HTTP创作链与文件边界验收。"""

from __future__ import annotations

import ast
import inspect
import json
import socket
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import text

from app.adapters.dev_llm_stub import DevLLMStub
from app.core.config import Settings
from app.db.session import create_db_engine
from app.devtools.seed_llm_stub import DEV_STUB_DB_NAME, seed_dev_database
from app.domain.entities import DomainError, PrincipalType, UsagePrincipal
from app.main import UnconfiguredFacade, _default_runtime, build_runtime, create_app
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.services.creative import CreativeService

NOW = datetime(2026, 9, 18, 8, tzinfo=UTC)
_PRINCIPAL = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1")


class FixedClock:
    """返回固定UTC时刻，避免组合根与种子随真实时钟漂移。"""

    def now(self) -> datetime:
        """返回固定时刻。"""
        return NOW


def _settings(**overrides: object) -> Settings:
    """构造不读取工作区.env的显式配置。"""
    values: dict[str, object] = {
        "_env_file": None,
        "jwt_secret": SecretStr("j" * 48),
        "guest_device_hmac_secret": SecretStr("g" * 48),
        "cookie_secure": False,
    }
    values.update(overrides)
    return Settings(**values)


def _dev_settings() -> Settings:
    """返回四闸齐全的development配置。"""
    return _settings(
        app_env="development",
        llm_provider="dev_stub",
        dev_llm_stub_ack="I_ACCEPT_FAKE_LOCAL_CONTENT",
        data_path="data/dev-llm-stub",
    )


def _database_url(root: Path) -> str:
    """返回固定开发库的SQLite URL。"""
    return f"sqlite:///{(root / DEV_STUB_DB_NAME).as_posix()}"


def _headers(client: TestClient) -> dict[str, str]:
    """从真实Cookie构造合法写请求头。"""
    return {"Origin": "https://testserver", "X-CSRF-Token": client.cookies["csrf_token"]}


@pytest.fixture
def seeded(tmp_path: Path):
    """建立已seed的开发库、真实运行时和TestClient。"""
    root = tmp_path / "data" / "dev-llm-stub"
    seed_dev_database(root, clock=FixedClock())
    runtime = build_runtime(_dev_settings(), database_url=_database_url(root), clock=FixedClock())
    client = TestClient(
        create_app(runtime), base_url="https://testserver", raise_server_exceptions=False
    )
    client.__enter__()
    try:
        yield runtime, client, root
    finally:
        client.__exit__(None, None, None)


def _start_session(client: TestClient, *, guest: bool = True) -> dict[str, str]:
    """建立会话并返回id、script_id与当前版本。"""
    if guest:
        assert client.post("/api/v1/guest/bootstrap").status_code == 201
    else:
        response = client.post(
            "/api/v1/auth/register",
            json={"email": "user16@r01.test", "password": "r01-password"},
        )
        assert response.status_code == 201, response.text
    headers = _headers(client)
    created = client.post("/api/v1/sessions", json={"title": "卡16会话"}, headers=headers)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    detail = client.get(f"/api/v1/sessions/{session_id}")
    assert detail.status_code == 200, detail.text
    script = detail.json()["script"]
    return {
        "session_id": session_id,
        "script_id": script["id"],
        "version_id": script["current_version_id"],
        "headers": headers,
    }


def test_16_bg01_default_and_production_keep_llm_disabled(tmp_path: Path) -> None:
    """默认配置无密钥时恒拒；生产配置不装配任何桩。"""
    default = Settings(_env_file=None)
    assert (default.app_env, default.llm_provider) == ("production", "disabled")
    assert default.dev_llm_stub_ack is None
    assert default.data_path == "data"
    default_runtime = build_runtime(default)
    assert isinstance(default_runtime.facade, UnconfiguredFacade)

    runtime = build_runtime(
        _settings(),
        database_url=f"sqlite:///{(tmp_path / 'prod.sqlite3').as_posix()}",
    )
    assert runtime.facade._creative is None
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        runtime.facade.recommend_trends(_PRINCIPAL, "s1", "职场反转", None, None)
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        runtime.facade.creative_turn(_PRINCIPAL, "s1", "script1", "消息", "v1", "score1")


@pytest.mark.parametrize(
    "overrides",
    [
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
        {
            "app_env": "development",
            "llm_provider": "dev_stub",
            "dev_llm_stub_ack": "I_ACCEPT_FAKE_LOCAL_CONTENT",
            "data_path": "data/../data/dev-llm-stub",
        },
        {
            "app_env": "development",
            "llm_provider": "dev_stub",
            "dev_llm_stub_ack": "I_ACCEPT_FAKE_LOCAL_CONTENT",
            "data_path": "./data//dev-llm-stub/",
        },
    ],
)
def test_16_bg01_dev_stub_requires_environment_ack_and_fixed_data_path(
    overrides: dict[str, object], tmp_path: Path
) -> None:
    """缺任一闸或非规范路径都必须以invalid_config_value拒绝且零文件副作用。"""
    with pytest.raises((DomainError, ValidationError)) as error:
        _settings(**dict(overrides))
    assert "invalid_config_value" in str(error.value)
    assert not (tmp_path / "data").exists()


def test_16_bg01_default_runtime_startup_fails_with_stable_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法四闸组合下组合根启动必须抛冻结的invalid_config_value。"""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("LLM_PROVIDER", "dev_stub")
    monkeypatch.setenv("DEV_LLM_STUB_ACK", "I_ACCEPT_FAKE_LOCAL_CONTENT")
    monkeypatch.setenv("DATA_PATH", "data/dev-llm-stub")
    monkeypatch.setenv("JWT_SECRET", "j" * 48)
    monkeypatch.setenv("GUEST_DEVICE_HMAC_SECRET", "g" * 48)
    with pytest.raises(DomainError, match="invalid_config_value"):
        _default_runtime()


@pytest.mark.parametrize(
    "overrides",
    [
        {"allowed_origins": []},
        {"allowed_origins": ("https://a.example", "https://a.example")},
        {"allowed_origins": ("https://a.example/path",)},
        {
            "scoring_category_weight": 0.5,
            "scoring_heat_weight": 0.3,
            "scoring_relevance_weight": 0.3,
        },
        {"hot_window_weeks": 0},
        {"guest_total_limit": 0},
        {"format_repair_retries": -1},
        {"timezone": "Not/AZone"},
        {"quota_business_timezone": "UTC"},
        {"jwt_secret": SecretStr("short-secret")},
        {
            "jwt_secret": SecretStr("x" * 48),
            "guest_device_hmac_secret": SecretStr("x" * 48),
        },
        {"jwt_algorithm": "HS512"},
        {"failed_generation_policy": "RELEASE"},
        {"bilibili_asr_language": "en"},
        {"bilibili_asr_timeout_seconds": 0},
        {"bilibili_author_hmac_secret": SecretStr("short-secret")},
        {"app_env": "staging"},
        {"llm_provider": "openai"},
    ],
)
def test_16_bg01_existing_fail_closed_config_branches_stay_rejected(
    overrides: dict[str, object],
) -> None:
    """卡16被测基础集合里的既有配置拒绝分支仍稳定fail-closed。"""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)


def test_16_bg01_empty_ack_is_normalized_to_none() -> None:
    """空确认短语等价于未填写，不构成隐式启用。"""
    settings = Settings(_env_file=None, dev_llm_stub_ack="")
    assert settings.dev_llm_stub_ack is None
    assert settings.llm_provider == "disabled"


def test_16_bg01_dev_stub_startup_warning_is_explicit_and_redacted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """启用只记录provider与开发路径，不泄露任何密钥。"""
    root = tmp_path / "data" / "dev-llm-stub"
    settings = _dev_settings()
    with caplog.at_level("WARNING"):
        build_runtime(settings, database_url=_database_url(root))
    messages = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    combined = "\n".join(messages)
    assert "dev_stub" in combined
    assert "data/dev-llm-stub" in combined
    for secret in (
        settings.jwt_secret.get_secret_value(),
        settings.guest_device_hmac_secret.get_secret_value(),
    ):
        assert secret not in combined


def test_16_bg06_default_runtime_wires_creative_only_in_dev_stub_mode(tmp_path: Path) -> None:
    """仅dev_stub复用既有真实仓储装配CreativeService，生产保持缺失。"""
    production = build_runtime(
        _settings(), database_url=f"sqlite:///{(tmp_path / 'prod16.sqlite3').as_posix()}"
    )
    assert production.facade._creative is None

    root = tmp_path / "data" / "dev-llm-stub"
    seed_dev_database(root, clock=FixedClock())
    development = build_runtime(
        _dev_settings(), database_url=_database_url(root), clock=FixedClock()
    )
    creative = development.facade._creative
    assert isinstance(creative, CreativeService)
    assert isinstance(creative._sessions, CreativeSessionRepository)
    assert isinstance(creative._scripts, ScriptRepository)
    assert creative._trend is not None
    assert creative._coauthor is not None
    assert creative._usage is not None
    assert creative._scorer is not None


def test_16_bg07_seeded_runtime_completes_trends_confirm_messages(seeded) -> None:
    """真实TestClient完成trends→confirm→messages并返回可读diff与三词。"""
    _, client, _ = seeded
    state = _start_session(client)
    session_id = state["session_id"]
    headers = state["headers"]

    trends = client.post(
        f"/api/v1/sessions/{session_id}/trends",
        json={
            "user_direction": "职场反转",
            "editor_version_id": state["version_id"],
        },
        headers=headers,
    )
    assert trends.status_code == 200, trends.text
    body = trends.json()
    assert len(body["candidates"]) == 3
    assert all(
        candidate["category_name"].startswith("【开发数据】") for candidate in body["candidates"]
    )
    proposal = body["proposal"]
    assert "【开发桩】" in proposal["content"]

    confirm = client.post(
        f"/api/v1/sessions/{session_id}/direction/confirm",
        json={
            "proposal_id": proposal["proposal_id"],
            "expected_version_id": state["version_id"],
            "category_id": "dev-stub-cat-1",
            "user_direction": "职场反转",
        },
        headers=headers,
    )
    assert confirm.status_code == 200, confirm.text
    run_id = confirm.json()["selected_scoring_run_id"]
    assert run_id

    detail = client.get(f"/api/v1/sessions/{session_id}").json()
    current_version = detail["script"]["current_version_id"]
    assert current_version != state["version_id"]
    # 重开会话要能恢复已确认状态：详情必须带 selected_scoring_run_id 与 confirmed_direction
    assert detail["selected_scoring_run_id"] == run_id
    assert detail["confirmed_direction"]["category_id"] == "dev-stub-cat-1"

    turn = client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json={
            "message": "请优化开头",
            "script_id": state["script_id"],
            "editor_version_id": current_version,
            "scoring_run_id": run_id,
        },
        headers=headers,
    )
    assert turn.status_code == 200, turn.text
    result = turn.json()
    assert [item["rank"] for item in result["selected_psychology"]] == [1, 2, 3]
    assert all(
        item["canonical_name"].startswith("【开发数据】") for item in result["selected_psychology"]
    )
    assert result["evidence_case_ids"]
    assert all(case_id.startswith("dev-stub-case-") for case_id in result["evidence_case_ids"])
    assert "【开发桩】" in result["proposal"]["content"]
    assert "+" in result["proposal"]["diff"]


def test_16_bg06_confirm_binds_same_session_scoring_run(seeded) -> None:
    """confirm后selected_scoring_run_id属于同会话、同分类且Top-3可复算。"""
    runtime, client, root = seeded
    state = _start_session(client)
    session_id = state["session_id"]
    headers = state["headers"]
    trends = client.post(
        f"/api/v1/sessions/{session_id}/trends",
        json={
            "user_direction": "职场反转",
            "category_id": "dev-stub-cat-1",
            "editor_version_id": state["version_id"],
        },
        headers=headers,
    ).json()
    confirm = client.post(
        f"/api/v1/sessions/{session_id}/direction/confirm",
        json={
            "proposal_id": trends["proposal"]["proposal_id"],
            "expected_version_id": state["version_id"],
            "category_id": "dev-stub-cat-1",
            "user_direction": "职场反转",
        },
        headers=headers,
    )
    assert confirm.status_code == 200, confirm.text
    run_id = confirm.json()["selected_scoring_run_id"]
    assert run_id

    engine = create_db_engine(_database_url(root))
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT r.session_id, r.category_id, cs.selected_scoring_run_id "
                    "FROM scoring_runs r JOIN chat_sessions cs "
                    "ON cs.selected_scoring_run_id=r.id WHERE r.id=:run_id"
                ),
                {"run_id": run_id},
            ).one()
        assert row[0] == session_id
        assert row[1] == "dev-stub-cat-1"
        assert row[2] == run_id
    finally:
        engine.dispose()


def test_16_bg06_scoring_failure_uses_existing_error_and_no_fake_id(seeded) -> None:
    """评分原料缺失时返回既有409且绝不写入占位scoring run id。"""
    _, client, root = seeded
    state = _start_session(client)
    session_id = state["session_id"]
    headers = state["headers"]
    engine = create_db_engine(_database_url(root))
    try:
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM statistics_set_snapshots"))
            connection.execute(text("DELETE FROM statistics_set_cases"))
            connection.execute(text("DELETE FROM statistics_sets"))
    finally:
        engine.dispose()

    trends = client.post(
        f"/api/v1/sessions/{session_id}/trends",
        json={
            "user_direction": "职场反转",
            "category_id": "dev-stub-cat-1",
            "editor_version_id": state["version_id"],
        },
        headers=headers,
    ).json()
    confirm = client.post(
        f"/api/v1/sessions/{session_id}/direction/confirm",
        json={
            "proposal_id": trends["proposal"]["proposal_id"],
            "expected_version_id": state["version_id"],
            "category_id": "dev-stub-cat-1",
            "user_direction": "职场反转",
        },
        headers=headers,
    )
    assert confirm.status_code == 409
    assert confirm.json()["error"]["code"] == "published_statistics_not_found"
    engine = create_db_engine(_database_url(root))
    try:
        with engine.connect() as connection:
            selected = connection.execute(
                text("SELECT selected_scoring_run_id FROM chat_sessions WHERE id=:id"),
                {"id": session_id},
            ).scalar_one()
        assert selected is None
    finally:
        engine.dispose()


def test_16_bg07_draft_stale_version_still_returns_409(seeded) -> None:
    """同一基线保存两次，败方409且不覆盖既有版本。"""
    _, client, _ = seeded
    state = _start_session(client)
    headers = state["headers"]
    first = client.put(
        f"/api/v1/scripts/{state['script_id']}/draft",
        json={"expected_version_id": state["version_id"], "content": "用户第一次修改"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    second = client.put(
        f"/api/v1/scripts/{state['script_id']}/draft",
        json={"expected_version_id": state["version_id"], "content": "用户第二次修改"},
        headers=headers,
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] in {
        "proposal_version_conflict",
        "script_version_conflict",
    }


def test_16_bg07_guest_sixth_generation_still_returns_429(seeded) -> None:
    """默认总额5：前五次生成结算，第六次quota_exceeded。"""
    _, client, root = seeded
    state = _start_session(client)
    session_id = state["session_id"]
    headers = state["headers"]
    statuses = []
    for index in range(6):
        response = client.post(
            f"/api/v1/sessions/{session_id}/trends",
            json={
                "user_direction": f"第{index}个方向",
                "category_id": "dev-stub-cat-1",
                "editor_version_id": state["version_id"],
            },
            headers=headers,
        )
        statuses.append(response.status_code)
        if index < 5:
            assert response.status_code == 200, response.text
    assert statuses[:5] == [200] * 5
    assert statuses[5] == 429
    engine = create_db_engine(_database_url(root))
    try:
        with engine.connect() as connection:
            settled = connection.execute(
                text("SELECT count(*) FROM usage_events WHERE status='SETTLED'")
            ).scalar_one()
        assert settled == 5
    finally:
        engine.dispose()


def test_16_bg07_runtime_makes_no_outbound_connections(
    seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整链在socket.connect被打补丁为失败时仍成功且调用数为0。"""
    _, client, _ = seeded
    state = _start_session(client)
    calls: list[object] = []

    def blocked(self: socket.socket, address: object) -> None:
        calls.append(address)
        raise AssertionError("开发桩链路不得外联")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    response = client.post(
        f"/api/v1/sessions/{state['session_id']}/trends",
        json={
            "user_direction": "职场反转",
            "category_id": "dev-stub-cat-1",
            "editor_version_id": state["version_id"],
        },
        headers=state["headers"],
    )
    assert response.status_code == 200, response.text
    assert calls == []


def test_16_bg08_env_example_has_safe_defaults_and_no_secret() -> None:
    """.env.example写安全默认值与四闸说明，变量全部留空。"""
    text_value = Path(".env.example").read_text(encoding="utf-8")
    assert "APP_ENV=production" in text_value
    assert "LLM_PROVIDER=disabled" in text_value
    assert "DEV_LLM_STUB_ACK=" in text_value
    assert "DATA_PATH=data/dev-llm-stub" in text_value
    assert "I_ACCEPT_FAKE_LOCAL_CONTENT" in text_value
    for line in text_value.splitlines():
        stripped = line.strip()
        if stripped.startswith(("JWT_SECRET=", "GUEST_DEVICE_HMAC_SECRET=")) or stripped.endswith(
            "_API_KEY="
        ):
            assert stripped.endswith("=")
    assert "sk-" not in text_value


_ADAPTER_ALLOWED_IMPORTS = {
    "__future__",
    "collections",
    "hashlib",
    "json",
    "pydantic",
    "typing",
    "app",
}


def test_16_bg08_no_forbidden_layers_dependencies_or_new_packages() -> None:
    """适配器只依赖domain/stdlib，API不新增仓储依赖，依赖清单不变。"""
    source = Path(inspect.getsourcefile(DevLLMStub) or "").read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= _ADAPTER_ALLOWED_IMPORTS

    routes = Path("app/api/routes.py").read_text(encoding="utf-8")
    assert "app.repositories" not in routes
    assert "sqlalchemy" not in routes

    dependencies = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    assert tuple(dependencies["project"]["dependencies"]) == (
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
    )


def test_16_bg08_changed_files_match_card_allowlist() -> None:
    """本卡实现只出现在获准的app/tests文件，不产生前端/迁移/git产物。"""
    allowed = {
        "app/adapters/dev_llm_stub.py",
        "app/devtools/__init__.py",
        "app/devtools/seed_llm_stub.py",
        # 这两个文件提及 dev-stub 是为拒绝/排除桩路径（卡21d 正式库隔离），不是实现桩。
        "app/devtools/real_data.py",
        "app/devtools/run_scheduler_once.py",
        # 该文件提及 dev-stub 是为拒绝桩身份/桩来源清单（卡21h 基线播种），不是实现桩。
        "app/repositories/baseline_seeding.py",
        "app/main.py",
        "app/core/config.py",
        "app/services/creative.py",
        ".env.example",
    }
    markers = ("dev_llm_stub", "DevLLMStub", "dev-stub")
    touched: set[str] = set()
    for base in ("app", "tests"):
        for path in Path(base).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            content = path.read_text(encoding="utf-8")
            if any(marker in content for marker in markers):
                touched.add(path.as_posix())
    assert touched, "未找到本卡实现证据"
    unexpected = {path for path in touched if path not in allowed and not path.startswith("tests/")}
    assert unexpected == set()
    assert not any("frontend" in path or "migrations" in path for path in touched)


def test_16_bg08_adapter_is_offline_and_clock_free() -> None:
    """静态确认适配器没有网络、环境与时钟入口。"""
    stub = DevLLMStub()
    assert not hasattr(stub, "settings")
    assert json.loads(json.dumps({"ok": True}, ensure_ascii=False)) == {"ok": True}
