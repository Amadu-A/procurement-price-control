# app/infrastructure/database/adl_rates.py
"""Совместимость ранее подготовленных отчётов с общим хранилищем."""

from app.infrastructure.database.currencies import ensure_rate, rate_for, today

__all__ = ["ensure_rate", "rate_for", "today"]
