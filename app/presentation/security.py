# app/presentation/security.py
"""Операторский доступ, проверка запросов браузера и отдельный ключ 1С."""

import hmac
import secrets

from fastapi import HTTPException, Request


def check(value: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(value.encode("utf-8"), expected.encode("utf-8"))


def actor(request: Request, *, onec: bool = False) -> str:
    settings = request.app.state.container.settings
    api_key = request.headers.get("X-API-Key", "")
    if onec and check(api_key, settings.onec_api_key.get_secret_value()):
        return "1c"
    if not request.session.get("operator"):
        raise HTTPException(401, "Требуется вход оператора")
    if request.method not in {"HEAD", "GET", "OPTIONS"}:
        if not check(request.headers.get("X-CSRF-Token", ""), request.session.get("csrf", "")):
            raise HTTPException(403, "Запрос не подтверждён")
    return "operator"


def login(request: Request, password: str) -> bool:
    expected = request.app.state.container.settings.operator_password.get_secret_value()
    if not check(password, expected):
        return False
    request.session.clear()
    request.session.update(operator=True, csrf=secrets.token_urlsafe(32))
    return True
