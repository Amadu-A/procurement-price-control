# app/infrastructure/sources/auth/registry.py
"""Выбор сценария авторизации по точному разрешённому адресу публикации."""

from app.application.supplier_profiles import vi_cabinet
from app.infrastructure.sources.auth import vseinstrumenti


def adapter_for(url: str):
    """Возвращает специальный сценарий только для известной страницы кабинета."""
    return vseinstrumenti if vi_cabinet(url) else None
