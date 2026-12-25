# app/infrastructure/sources/adl/rates.py
"""Совместимость старого вызова АДЛ с общим справочником."""

from datetime import date
from decimal import Decimal

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.cbr_rates import fetch


def fetch_eur(day: date, timeout: int) -> tuple[Decimal, date, str]:
    bulletin = fetch(day, timeout)
    if "EUR" not in bulletin.quotes:
        raise SourceFormatError("ЦБ РФ не вернул однозначный курс EUR на дату оценки")
    return bulletin.quotes["EUR"].unit, bulletin.effective, bulletin.url
