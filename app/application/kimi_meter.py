# app/application/kimi_meter.py
"""Оценка расходов и резерв до отправки платного запроса."""

from decimal import Decimal

from app.application.kimi_port import query


def amounts(metrics: dict, settings, mode: str) -> tuple[Decimal, Decimal]:
    """Отдельно поиск и генерация. Попадания в кеш и рассуждения входят в totals."""
    if mode == "search_basic":
        return Decimal(str(settings.kimi_basic_search_usd)) * metrics.get(
            "basic_search", 0
        ), Decimal(0)
    cached = min(metrics.get("cached_tokens", 0), metrics.get("input_tokens", 0))
    ordinary = metrics.get("input_tokens", 0) - cached
    return (
        Decimal(str(settings.kimi_search_usd)) * metrics.get("web_search_call", 0),
        (
            Decimal(str(settings.kimi_output_usd)) * metrics.get("output_tokens", 0)
            + Decimal(str(settings.kimi_input_usd)) * ordinary
            + Decimal(str(settings.kimi_cached_usd)) * cached
        )
        / 1000000,
    )


def reservation(settings, mode: str, payload: dict) -> Decimal:
    """Консервативная оценка. К входу добавляем запас под контекст серверного поиска."""
    if mode == "search_basic":
        return Decimal(str(settings.kimi_basic_search_usd))
    return sum(
        amounts(
            dict(
                input_tokens=settings.kimi_reserve_input_tokens
                + len(query(payload, lite=True).encode()),
                output_tokens=settings.kimi_max_output_tokens,
                web_search_call=settings.kimi_reserve_search_calls,
            ),
            settings,
            mode,
        )
    )


def free(limit: dict, ceiling: Decimal) -> Decimal:
    return ceiling - Decimal(limit["cost"]) - sum(map(Decimal, limit.get("reserved", {}).values()))
