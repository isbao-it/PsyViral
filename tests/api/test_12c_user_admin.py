"""卡12c用户管理HTTP、CAS、安全规则与即时token失效。"""

import ast
from collections import Counter
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy import inspect as sa_inspect

from app.main import create_app
from tests.api.test_12_02_auth_cookie_csrf import _runtime

ROOT = Path(__file__).parents[2]


def _admin_client(engine: Engine) -> tuple[TestClient, object]:
    """经真实注册、管理员服务提升和重新登录取得ADMIN客户端。"""
    runtime = _runtime(engine)
    client = TestClient(create_app(runtime), base_url="https://testserver")
    client.__enter__()
    email = "admin-12c@example.com"
    password = "admin-password-12c"
    registered = client.post(
        "/api/v1/auth/register", json={"email": email, "password": password}
    )
    assert registered.status_code == 201
    runtime.facade._admin_users.bootstrap_admin(email, password)
    logged_in = client.post(
        "/api/v1/auth/login", json={"email": email, "password": password}
    )
    assert logged_in.status_code == 200
    return client, runtime


def _csrf(client: TestClient) -> dict[str, str]:
    """返回当前ADMIN Cookie配对的同源CSRF头。"""
    return {
        "Origin": "https://testserver",
        "X-CSRF-Token": client.cookies["csrf_token"],
    }


def test_admin_lists_filters_and_paginates_only_public_fields(migrated_db: Engine) -> None:
    """ADMIN可稳定分页过滤，响应用户字段精确且无内部身份字段。"""
    client, runtime = _admin_client(migrated_db)
    try:
        runtime.facade._auth.register("first@example.com", "first-password")
        runtime.facade._auth.register("second@example.com", "second-password")
        first = client.get("/api/v1/users", params={"limit": 1})
        assert first.status_code == 200, first.text
        assert len(first.json()["items"]) == 1
        assert set(first.json()["items"][0]) == {"id", "email", "role", "status", "created_at"}
        second = client.get(
            "/api/v1/users", params={"limit": 100, "cursor": first.json()["next_cursor"]}
        )
        ids = [item["id"] for item in first.json()["items"] + second.json()["items"]]
        assert len(ids) == len(set(ids)) == 3
        filtered = client.get("/api/v1/users", params={"role": "ADMIN", "status": "enabled"})
        assert [item["email"] for item in filtered.json()["items"]] == ["admin-12c@example.com"]
        for params in ({"limit": 0}, {"limit": 101}, {"cursor": "missing"}, {"role": "ROOT"}):
            response = client.get("/api/v1/users", params=params)
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "invalid_auth_request"
    finally:
        client.__exit__(None, None, None)


def test_patch_requires_single_field_cas_and_csrf(migrated_db: Engine) -> None:
    """PATCH只允许单字段CAS，缺CSRF拒绝且过期/缺目标精确映射。"""
    client, runtime = _admin_client(migrated_db)
    try:
        target = runtime.facade._auth.register("target@example.com", "target-password")
        path = f"/api/v1/users/{target.id}"
        payload = {
            "expected_role": "USER",
            "expected_status": "enabled",
            "role": "ADMIN",
        }
        assert client.patch(path, json=payload).status_code == 403
        changed = client.patch(path, json=payload, headers=_csrf(client))
        assert changed.status_code == 200, changed.text
        assert changed.json()["role"] == "ADMIN"
        assert set(changed.json()) == {"id", "email", "role", "status", "created_at"}

        stale = client.patch(path, json=payload, headers=_csrf(client))
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "revision_conflict"
        missing = client.patch(
            "/api/v1/users/missing",
            json={**payload, "expected_role": "USER"},
            headers=_csrf(client),
        )
        assert missing.status_code == 404
        for invalid in (
            {"expected_role": "ADMIN", "expected_status": "enabled"},
            {
                "expected_role": "ADMIN",
                "expected_status": "enabled",
                "role": "USER",
                "status": "disabled",
            },
            {**payload, "actor": "attacker"},
        ):
            response = client.patch(path, json=invalid, headers=_csrf(client))
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "invalid_auth_request"
    finally:
        client.__exit__(None, None, None)


def test_self_lock_non_admin_and_disabled_token_are_rejected(migrated_db: Engine) -> None:
    """自降0写，USER/GUEST为403，停用后旧token下一请求为401。"""
    client, runtime = _admin_client(migrated_db)
    try:
        admin_id = client.get("/api/v1/auth/me").json()["id"]
        self_change = client.patch(
            f"/api/v1/users/{admin_id}",
            json={
                "expected_role": "ADMIN",
                "expected_status": "enabled",
                "role": "USER",
            },
            headers=_csrf(client),
        )
        assert self_change.status_code == 403

        target_email = "disable-me@example.com"
        target_password = "disable-password"
        target = runtime.facade._auth.register(target_email, target_password)
        target_token = runtime.facade._auth.login(target_email, target_password)[1]
        disabled = client.patch(
            f"/api/v1/users/{target.id}",
            json={
                "expected_role": "USER",
                "expected_status": "enabled",
                "status": "disabled",
            },
            headers=_csrf(client),
        )
        assert disabled.status_code == 200
        client.cookies.set("access_token", target_token)
        assert client.get("/api/v1/auth/me").status_code == 401

        client.cookies.clear()
        user = client.post(
            "/api/v1/auth/register",
            json={"email": "ordinary@example.com", "password": "ordinary-password"},
        )
        assert user.status_code == 201
        assert client.get("/api/v1/users").status_code == 403
        client.cookies.clear()
        assert client.post("/api/v1/guest/bootstrap").status_code == 201
        assert client.get("/api/v1/users").status_code == 403
    finally:
        client.__exit__(None, None, None)


def test_api_layer_and_database_freeze_remain_unchanged(
    migrated_db: Engine, migration_config: Config
) -> None:
    """API不直连低层，真库保持40表、208物理名与0003 head。"""
    for path in sorted((ROOT / "app/api").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = {
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        }
        imports.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        assert not any(
            name == denied or name.startswith(f"{denied}.")
            for name in imports
            for denied in ("app.repositories", "app.db", "sqlalchemy")
        )

    command.upgrade(migration_config, "head")
    migration_config.attributes["connection"].commit()
    inspector = sa_inspect(migrated_db)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    names: set[str] = set()
    counts: Counter[str] = Counter()
    for table in sorted(tables):
        names.add(inspector.get_pk_constraint(table)["name"])
        counts["PK"] += 1
        for constraint in inspector.get_unique_constraints(table):
            names.add(constraint["name"])
            counts["UQ"] += 1
        for index in inspector.get_indexes(table):
            names.add(index["name"])
            counts["UQ" if index.get("unique") else "IX"] += 1
        for constraint in inspector.get_check_constraints(table):
            names.add(constraint["name"])
            counts["CK"] += 1
        for constraint in inspector.get_foreign_keys(table):
            names.add(constraint["name"])
            counts["FK"] += 1
    assert len(tables) == 40
    assert counts == Counter({"PK": 40, "UQ": 35, "IX": 26, "CK": 23, "FK": 84})
    assert len(names) == 208
    with migrated_db.connect() as connection:
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert revision == "0003_usage_event_idempotency_scope"
