# app/domain/pricing.py
"""Детерминированные цены, скидки и пересчёт упаковок."""

from datetime import date
from decimal import ROUND_CEILING, Decimal
from math import lcm
from typing import Any

from app.domain import currency as fx_rates
from app.domain import valtec
from app.domain.xlsx_profile import normalize_unit

ZERO = Decimal(0)
HUNDRED = Decimal(100)
SCALE = Decimal(100_000_000)


def informational_pack(offer: dict) -> bool:
    """Для розницы за штуку размер транспортной коробки сам по себе не задаёт кратность."""
    terms = offer.get("source_terms") or {}
    if "pack_informational" in terms:
        return bool(terms["pack_informational"])
    return bool(
        terms.get("retail_only")
        and offer.get("pack_quantity")
        and normalize_unit(offer.get("price_unit") or "") == "шт."
        and offer.get("price_quantity") == 1
    )


def commercial_quantity(quantity: Decimal, offer: dict) -> Decimal:
    steps = (
        ("order_increment",) if informational_pack(offer) else ("pack_quantity", "order_increment")
    )
    increments = [offer[k] for k in steps if offer.get(k)]
    minimum = max(quantity, offer.get("minimum_order_quantity") or ZERO)
    if not increments:
        return minimum
    step = Decimal(lcm(*(int(inc * SCALE) for inc in increments))) / SCALE
    return (minimum / step).to_integral_value(rounding=ROUND_CEILING) * step


def applies(terms: dict, context: dict, day: date) -> bool:
    source_terms = terms.get("source_terms") or {}
    if source_terms.get("requires_recipient_match") and not terms.get("organization_guid"):
        return False
    if source_terms.get("personal_recipient") and any(
        context.get(key) and not terms.get(key) for key in ("organization_guid", "contract_guid")
    ):
        return False
    if terms.get("valid_from") and terms["valid_from"] > day:
        return False
    if terms.get("valid_until") and terms["valid_until"] < day:
        return False
    return all(
        not terms.get(key) or terms[key] == context.get(key)
        for key in (
            "organization_guid",
            "project_code",
            "contract_guid",
        )
    )


def discount_candidates(
    rules: list[dict],
    offer: dict,
    context: dict,
    quantity: Decimal,
    subtotal: Decimal,
    supplier_subtotal: Decimal | None,
) -> list[dict]:
    matches = {
        **context,
        **{
            k: offer.get(k)
            for k in ("product_id", "manufacturer_id", "source_id", "source_group_path")
        },
        "article": offer.get("supplier_article"),
    }
    applicable = []
    for rule in rules:
        if (
            not rule["enabled"]
            or not rule["agreement_enabled"]
            or not applies(rule, context, context["date"])
        ):
            continue
        if rule.get("currency") and rule["currency"] != offer.get("currency"):
            continue
        if rule.get("min_quantity") and quantity < rule["min_quantity"]:
            continue
        if rule.get("min_amount"):
            basis = supplier_subtotal if rule["amount_basis"] == "supplier_total" else subtotal
            if basis is None or basis < rule["min_amount"]:
                continue
        if rule["whole_supplier"] or any(
            all(matches.get(name) == value for name, value in scope.items())
            for scope in rule["scopes"]
        ):
            applicable.append(rule)
    return sorted(applicable, key=lambda rule: (-rule["priority"], str(rule["id"])))


def apply_discounts(
    subtotal: Decimal,
    purchase: Decimal,
    basis_quantity: Decimal,
    rules: list[dict],
) -> tuple[Decimal, list[str], bool]:
    if not rules:
        return subtotal, [], False
    if len(rules) > 1 and any(rule["stacking_mode"] == "exclusive" for rule in rules):
        if rules[0]["priority"] == rules[1]["priority"]:
            return subtotal, [], True
        rules = rules[:1]
    result = subtotal
    for rule in rules:
        value = rule["discount_value"]
        match rule["discount_type"]:
            case "percentage":
                result *= 1 - value / HUNDRED
            case "fixed_price":
                result = value * purchase / basis_quantity
            case "fixed_amount":
                result -= value
        result = max(ZERO, result)
    return result, [str(rule["id"]) for rule in rules], False


def conditional_amount(offer: dict, context: dict) -> Decimal | None:
    """Дополнительный тариф допускается только для явно настроенного получателя."""
    terms = offer.get("source_terms") or {}
    tariff = terms.get("conditional_tariff") or {}
    buyer = context.get("organization_guid")
    if buyer and str(buyer) == tariff.get("organization_guid"):
        amount = terms.get("additional_prices", {}).get(tariff.get("label"))
        if amount:
            return Decimal(amount)
    return None


def needs_public_retail(offer: dict, context: dict) -> bool:
    """Розница из персонального прайса при отсутствии применимой персональной цены."""
    if not (offer.get("source_terms") or {}).get("personal_price_without_recipient"):
        return False
    return offer.get("purchase_price_field") == "retail_price" or any(
        context.get(key) and offer.get(key) != context[key]
        for key in ("organization_guid", "contract_guid")
    )


def estimate(
    quantity: Decimal,
    unit: str | None,
    offer: dict,
    context: dict,
    rules: list[dict],
    *,
    supplier_subtotal: Decimal | None = None,
) -> dict[str, Any]:
    offer = fx_rates.for_calculation(offer, context)
    if amount := conditional_amount(offer, context):
        offer = {**offer, "listed_price": amount, "discount_included": True}
    purchase = commercial_quantity(quantity, offer)
    missing = []
    terms = offer.get("source_terms") or {}
    if offer.get("vi_unconfirmed"):
        missing.append("Не подтверждено при последнем обновлении")
    if not (offer.get("pack_quantity") or offer.get("order_increment")):
        missing.append("Упаковка и кратность заказа не подтверждены")
    if not applies(offer, context, context["date"]):
        missing.append("Условия предложения не подходят к потребности")
    if (
        not unit
        or not offer.get("product_unit")
        or unit.casefold() != offer["product_unit"].casefold()
    ):
        missing.append("Единицы товара и потребности не подтверждены")
    terms = offer.get("source_terms") or {}
    if (
        offer.get("available_quantity") is not None
        and purchase > offer["available_quantity"]
        and not (terms.get("vi_products") and terms.get("order"))
    ):
        missing.append("Недостаточно доступного количества")
    if offer.get("required_delivery_date"):
        lead = offer.get("lead_time_days")
        if lead is None or (offer["required_delivery_date"] - context["date"]).days < lead:
            missing.append("Срок поставки не подтверждён")
    if not offer.get("payment_terms"):
        missing.append("Условия оплаты не указаны")
    api_catalog = offer.get("source_kind") == "openapi"
    wholesale = offer.get("wholesale_price")
    confirmed_api = bool(
        api_catalog
        and wholesale is not None
        and offer.get("quote_seen")
        and offer.get("quote_region") == offer.get("region_id")
    )
    chosen_wholesale = wholesale is not None and (
        confirmed_api or offer.get("purchase_price_field") == "wholesale_price"
    )
    if api_catalog and not confirmed_api:
        missing.append("Договорная оптовая цена для региона не подтверждена")
    base = None if api_catalog and not confirmed_api else offer.get("price_quantity")
    if (
        confirmed_api
        and base
        and unit
        and offer.get("price_unit")
        and normalize_unit(unit) != normalize_unit(offer["price_unit"])
    ):
        missing.append("Единица цены отличается от единицы потребности")
    if not base or not offer.get("price_unit"):
        missing.append("Не указано количество, к которому относится цена")
    field = (
        "price_without_vat" if context["tax_comparison_mode"] == "without_vat" else "price_with_vat"
    )
    price = offer.get(field)
    other = "price_with_vat" if field == "price_without_vat" else "price_without_vat"
    alternative = offer.get(other)
    basis_field = field
    mode, rate = offer.get("vat_mode"), offer.get("vat_rate")
    public_retail = needs_public_retail(offer, context)
    if public_retail:
        basis_field = other = "retail_price"
        retail = offer.get("retail_price")
        price, alternative = (retail, None) if field == "price_with_vat" else (None, retail)
    if confirmed_api:
        # API сообщает договорную цену без подтверждения налоговой базы.
        price, alternative, mode, rate = None, None, "unknown", None
    if price is None:
        if mode == "no_vat":
            basis_field = (
                "wholesale_price"
                if chosen_wholesale
                else (other if alternative is not None else "listed_price")
            )
            price = (
                wholesale
                if chosen_wholesale
                else (alternative if alternative is not None else offer.get("listed_price"))
            )
        elif alternative is not None and rate is not None:
            basis_field = other
            multiplier = 1 + rate / HUNDRED
            price = (
                alternative / multiplier
                if field == "price_without_vat"
                else alternative * multiplier
            )
        else:
            missing.append("Цена на выбранной налоговой базе не подтверждена")
    basis_field, known_price = next(
        (
            (k, v)
            for k, v in (
                (basis_field, price),
                ("wholesale_price", wholesale if chosen_wholesale else None),
                ("listed_price", None if public_retail else offer.get("listed_price")),
                (other, alternative),
            )
            if v is not None
        ),
        (field, None),
    )
    valuation = fx_rates.selected(terms, basis_field)
    if (
        terms.get("unconfirmed_client_prices")
        or terms.get("unconfirmed_price")
        or terms.get("currency_assumption")
    ):
        missing.append(terms.get("currency_assumption") or "Закупочная цена не подтверждена")
        known_price = price = None
    goods = known_price * purchase / base if known_price is not None and base else None
    rule_ids, discount_amount = [], None
    if goods is not None and price is not None:
        discounts = discount_candidates(rules, offer, context, purchase, goods, supplier_subtotal)
        if discounts and offer.get("discount_included") is False:
            total, rule_ids, ambiguous = apply_discounts(goods, purchase, base, discounts)
            if ambiguous:
                missing.append("Порядок применения скидок неоднозначен")
            discount_amount = goods - total
            goods = total
        elif discounts and offer.get("discount_included") is None:
            missing.append("Неизвестно, включена ли скидка в цену")
    if valuation and any(
        r["discount_type"] == "fixed_price" and str(r["id"]) in rule_ids for r in rules
    ):
        valuation = None
    if valuation:
        missing.append(valuation.get("assessment") or terms["assessment"])
    currency = (
        offer.get("currency")
        if not confirmed_api or offer.get("quote_currency_confirmed")
        else None
    )
    if (offer.get("source_details") or {}).get("profile") == "valtec_public":
        missing.append(valtec.LIMITATION)
        goods = price = known_price = None
    if not currency:
        missing.append("Валюта предложения неизвестна")
    rate_record = (
        context.get("rates", {}).get(currency)
        if currency != context["comparison_currency"]
        else None
    )
    fx = (
        Decimal(1)
        if currency == context["comparison_currency"]
        else (Decimal(str(rate_record["value"])) if rate_record else None)
    )
    if valuation:
        rate_record = None
        if (
            currency != context["comparison_currency"]
            or valuation.get("error")
            or valuation["day"] != context["date"].isoformat()
        ):
            fx = None
    if currency and fx is None:
        missing.append("Не указан курс валюты")
    return {
        "purchase_quantity": purchase,
        "excess_quantity": purchase - quantity,
        "allocated_quantity": quantity,
        "currency": currency,
        "goods_total": goods,
        "discount_amount": discount_amount,
        "discount_rule_ids": rule_ids,
        "unit_price": goods / purchase if goods is not None else None,
        "price_basis": field if price is not None else None,
        "source_price": known_price,
        "commercial_price_type": basis_field
        if valuation
        else "retail_price"
        if public_retail
        else "wholesale_price"
        if chosen_wholesale
        else "listed_price"
        if api_catalog
        else field,
        "source_price_quantity": base,
        "vat_rate": offer.get("vat_rate"),
        "rate": rate_record,
        **({"valuation": valuation} if valuation else {}),
        "fx": fx,
        "goods_comparison": goods * fx if goods is not None and fx else None,
        "missing": missing,
    }
