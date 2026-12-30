# app/domain/cnp.py
"""Серии одного поставщика CNP и даты действия по Москве."""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

INN = "7733256341"
KPP = "771401001"
BASE = "https://www.cnprussia.ru/price/"
RETAIL = "cnp_retail_rf_by"
SPARES = "cnp_spares"
TITLES = {RETAIL: "Оборудование РФ и РБ", SPARES: "Запасные части"}
MOSCOW = ZoneInfo("Europe/Moscow")


def activation(stamp: str) -> datetime:
    return datetime.combine(date.fromisoformat(stamp), time.min, MOSCOW).astimezone(UTC)


def editions(published: dict, moment: datetime) -> tuple[str | None, list[str]]:
    """Последняя вступившая в силу редакция и все будущие по возрастанию."""
    ordered = sorted(published)
    current = [stamp for stamp in ordered if activation(stamp) <= moment]
    return (current[-1] if current else None), ordered[len(current) :]
