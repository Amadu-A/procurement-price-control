# app/domain/metallservis_pricing.py
"""Выбор опубликованного тарифа одного исполнения МЕТАЛЛСЕРВИСА в Москве."""

from decimal import Decimal

from app.domain.catalog import fingerprint
from app.domain.specification_quantities import PriceUnavailable, display, number


def caption(terms: dict) -> str:
    parts = [terms.get("label") or terms.get("variant"), terms.get("unit")]
    if terms.get("threshold_t"):
        parts.append(f"цена от {terms['threshold_t']} т одной позиции")
    if terms.get("defective"):
        parts.append("некондиция")
    return " · ".join(filter(None, parts))


def options(offer: dict) -> list[dict]:
    """Адрес строки может меняться, идентификатор зависит от предложения и суммы."""
    terms = offer["source_terms"]
    prices = {n for p in terms.get("prices", []) if (n := number(p))}
    result = []
    for price in sorted(prices):
        amount = display(price)
        cells = sorted(
            {
                o["price_address"]
                for o in terms.get("occurrences", [])
                if o.get("price_address") and number(o.get("price")) == price
            }
        )
        source = str(terms.get("filename") or "")
        if cells:
            source += "!" + ", ".join(cells)
        result.append(
            dict(
                id=fingerprint([str(offer["offer_id"]), amount]),
                amount=amount,
                currency="RUB",
                unit=terms["unit"],
                label=caption(terms),
                basis=source,
                source_url=terms.get("url"),
            )
        )
    return result


def selected(offer: dict) -> Decimal:
    """Нет подстановки первой цены. Даже явный выбор сверяем с актуальным набором."""
    terms = offer["source_terms"]
    if terms.get("check_size"):
        raise PriceUnavailable("Размер МЕТАЛЛСЕРВИСА требует проверки")
    if offer.get("currency") != "RUB" or offer.get("vat_mode") != "included":
        raise PriceUnavailable("Не подтверждена рублёвая цена с НДС")
    rates = options(offer)
    if not rates:
        raise PriceUnavailable("В прайсе нет положительной цены")
    if len(rates) == 1:
        price = Decimal(rates[0]["amount"])
        if offer.get("price_status") != "numeric" or any(
            number(offer.get(k)) != price for k in ("price_with_vat", "listed_price")
        ):
            raise PriceUnavailable("Цена расходится с опубликованным тарифом")
    elif offer.get("price_status") != "missing" or any(
        offer.get(k) is not None for k in ("price_with_vat", "listed_price")
    ):
        raise PriceUnavailable("Опубликовано несколько сумм, единственная цена не подтверждена")
    if key := offer.get("metallservis_tariff_id"):
        for rate in rates:
            if rate["id"] == key:
                return Decimal(rate["amount"])
        raise PriceUnavailable("Выбранная цена отсутствует в текущем прайсе")
    if len(rates) > 1:
        raise PriceUnavailable("Несколько цен МЕТАЛЛСЕРВИСА. Выберите тариф вручную")
    if terms.get("defective"):
        raise PriceUnavailable("Некондиция. Требуется явный выбор")
    return price


def describe(result: dict, offer: dict, amount: Decimal) -> None:
    terms = offer["source_terms"]
    rates = options(offer)
    chosen = next(r for r in rates if Decimal(r["amount"]) == amount)
    result.update(
        discount_percent=None,
        source_url=terms.get("url"),
        source_description=" · ".join(
            filter(
                None,
                [
                    offer["supplier_name"],
                    caption(terms),
                    chosen["basis"],
                    terms.get("book_time"),
                ],
            )
        ),
        raw_price=chosen["amount"],
        raw_unit=chosen["unit"],
        tariff_options=rates,
        tariff_decision=dict(
            provider="metallservis",
            status="resolved",
            tariff_id=chosen["id"],
            manual=bool(offer.get("metallservis_tariff_id")),
        ),
    )
    result["warnings"].append(
        f"{result['source_description']} · {chosen['amount']} ₽/{chosen['unit']} с НДС"
    )
