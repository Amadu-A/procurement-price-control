# app/domain/ldrf_pricing.py
"""Тарифы одной коммерческой версии ЛД без обращения к поставщику."""

from decimal import Decimal

from app.domain.specification_quantities import number

LABELS = {
    "personal": "Персональная цена",
    "moc": "МОЦ · ориентир",
    "retail": "РРЦ · ориентир",
}


def tariffs(terms: dict) -> dict[str, Decimal]:
    """Порядок определяет вид тарифа, а не цена или положение в массиве."""
    values = {row["priceType"]: number(row["price"]) for row in terms["prices"]}
    return {key: amount for key in LABELS if (amount := values.get(key)) is not None}


def selected(offer: dict) -> Decimal | None:
    """Не подставляем другую колонку или старую цену при снятии тарифа."""
    terms = offer["source_terms"]
    prices = tariffs(terms)
    key = terms.get("selected")
    if key and key == next(iter(prices), None) and prices[key] == number(offer.get("listed_price")):
        return prices[key]
    return None
