# tests/test_contracts.py
"""Проверки слоя HTTP, OpenAPI и границ зависимостей."""

import ast
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import create_app
from app.settings import Settings


def test_auth_and_openapi(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get("/login").status_code == 200
        assert client.get("/static/favicon.svg").headers["content-type"].startswith("image/svg+xml")
        paths = client.get("/openapi.json").json()["paths"]
        assert paths["/api/v1/price-lists/upload"]["post"]["responses"]["202"]
        need = "/api/v1/procurements/{ident}"
        description = paths[need + "/preview"]["post"]["description"]
        assert "supplier_quantity" in description and "supplier_unit" in description
        assert "409" in paths[need + "/confirm"]["post"]["description"]
        assert "preview" in paths[need + "/order-plans"]["get"]["description"]
        assert (
            client.post("/api/v1/suppliers", json={"slug": "test", "name": "Тест"}).status_code
            == 401
        )
        assert client.post("/login", data={"password": "bad"}).status_code == 401
        login = client.post(
            "/login",
            data={"password": settings.operator_password.get_secret_value()},
            follow_redirects=False,
        )
        assert login.status_code == 303
        assert "httponly" in login.headers["set-cookie"].lower()
        assert (
            client.post("/api/v1/suppliers", json={"slug": "test", "name": "Тест"}).status_code
            == 403
        )


def test_missing_invalid_secrets_are_rejected(settings, monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "changeme")
    overrides = settings.model_dump(exclude={"postgres_password"})
    try:
        Settings(_env_file=".env.example", **overrides)
    except ValidationError as error:
        assert "POSTGRES_PASSWORD" in str(error)
        assert "changeme" not in str(error)
    else:
        raise AssertionError("Фиктивный пароль принят")


def test_domain_and_application_do_not_import_transport_or_infrastructure():
    forbidden = {"fastapi", "sqlalchemy", "httpx", "aio_pika", "jinja2"}
    for layer in ("domain", "application"):
        for path in Path("app", layer).rglob("*.py"):
            imports = set()
            for statement in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(statement, ast.ImportFrom):
                    imports.add(statement.module or "")
                if isinstance(statement, ast.Import):
                    imports.update(alias.name for alias in statement.names)
            assert not [
                name
                for name in imports
                if name.split(".")[0] in forbidden
                or name.startswith(("app.infrastructure", "app.presentation", "app.composition"))
            ], path
