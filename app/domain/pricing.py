# app/domain/pricing.py
"""Детерминированные цены, скидки и пересчёт упаковок."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.domain import currency as fx_rates
from app.domain import ldrf_pricing, metallservis_pricing, valtec
from app.domain.specification_quantities import (
    OrderUnits,
    PriceUnavailable,
    check_stock,
    money,
    number,
    order_units,
)
from app.domain.specification_quantities import (
    commercial_quantity as commercial_quantity,
)
from app.domain.specification_quantities import (
    unit as normalize_unit,
)

ZERO = Decimal(0)
HUNDRED = Decimal(100)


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


@dataclass(frozen=True)
class Tariff:
    amount: Decimal
    field: str
    basis: str
    rate: Decimal | None
    source_mode: str
    comparable: bool
    warning: str | None = None


def tax(offer: dict, field: str, amount: Decimal, desired: str) -> Tariff:
    selected = offer.get("purchase_price_field")
    term = (offer.get("vat_by_field") or {}).get(field, {})
    fallback = ((offer.get("source_terms") or {}).get("vat_by_field") or {}).get(field)
    if not term and fallback:
        term = fallback if isinstance(fallback, dict) else {"vat_mode": fallback}
    mode, rate = term.get("vat_mode"), term.get("vat_rate")
    if mode is None:
        if field in ("price_with_vat", "price_without_vat"):
            mode = "included" if field == "price_with_vat" else "excluded"
            if offer.get("vat_mode") == "no_vat":
                mode = "no_vat"
            rate = offer.get("vat_rate")
        elif offer.get("source_kind") != "openapi" and (
            selected == field
            or (
                not selected
                and field in ("retail_price", "wholesale_price", "listed_price")
                and sum(
                    offer.get(k) is not None
                    for k in (
                        "retail_price",
                        "wholesale_price",
                        "listed_price",
                        "price_without_vat",
                        "price_with_vat",
                    )
                )
                == 1
            )
            or (field == "listed_price" and selected in (None, "purchase_price", "listed_price"))
        ):
            mode, rate = offer.get("vat_mode"), offer.get("vat_rate")
    mode = mode or "unknown"
    rate = Decimal(str(rate)) if rate is not None else None
    target = "without_vat" if desired == "without_vat" else "with_vat"
    basis = {"included": "with_vat", "excluded": "without_vat", "no_vat": "no_vat"}.get(
        mode, "unknown"
    )
    comparable = basis in (target, "no_vat")
    warning = None
    if not comparable and rate is not None and basis != "unknown":
        multiplier = 1 + rate / HUNDRED
        amount = amount * multiplier if target == "with_vat" else amount / multiplier
        basis, comparable = target, True
    if not comparable:
        warning = (
            "Ставка НДС неизвестна, указана исходная цена без НДС."
            if basis == "without_vat"
            else "Ставка неизвестна, указана исходная цена с НДС."
            if basis == "with_vat"
            else "Налоговые условия выбранной цены неизвестны."
        )
    return Tariff(amount, field, basis, rate, mode, comparable, warning)


def apply_discounts(
    subtotal: Decimal,
    units: OrderUnits,
    rules: list[dict],
    offer: dict,
    field: str,
    desired: str,
) -> tuple[Decimal, list[str], bool, Tariff | None]:
    """Денежная скидка относится к исходному тарифу, окончательная цена имеет свой НДС."""
    if not rules:
        return subtotal, [], False, None
    if len(rules) > 1 and any(rule["stacking_mode"] == "exclusive" for rule in rules):
        if rules[0]["priority"] == rules[1]["priority"]:
            return subtotal, [], True, None
        rules = rules[:1]
    fixed = [r for r in rules if r["discount_type"] == "fixed_price"]
    if fixed:
        if len({r["discount_value"] for r in fixed}) > 1:
            raise PriceUnavailable("В соглашениях указаны разные окончательные договорные цены")
        rule = fixed[0]
        tariff = tax(offer, "contract_price", rule["discount_value"], desired)
        return units.cost(tariff.amount, fixed=True), [str(rule["id"])], False, tariff
    result = subtotal
    for rule in rules:
        value = rule["discount_value"]
        match rule["discount_type"]:
            case "percentage":
                result *= 1 - value / HUNDRED
            case "fixed_amount":
                result -= tax(offer, field, value, desired).amount
        result = max(ZERO, result)
    return result, [str(rule["id"]) for rule in rules], False, None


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


def plan_units(quantity: Decimal, unit: str | None, offer: dict) -> OrderUnits | str:
    """Сохраняем отказ на уровне строки, чтобы остальные позиции остались в расчёте."""
    try:
        return order_units(dict(quantity=quantity, unit=unit), offer, validate_stock=False)
    except PriceUnavailable as error:
        return str(error)


def _conversion(offer: dict, batch: OrderUnits | None) -> dict:
    """В снимке остаются и основания округления, даже если итоговая сумма не изменилась."""
    terms = offer.get("source_terms") or {}
    return {
        "source_unit": offer.get("source_unit", offer.get("product_unit")),
        "pack_quantity": offer.get("pack_quantity"),
        "pack_informational": terms.get("pack_informational"),
        "package_conversion": terms.get("package_conversion"),
        "piece_length_m": terms.get("piece_length_m"),
        "minimum_order_quantity": offer.get("minimum_order_quantity"),
        "order_increment": offer.get("order_increment"),
        "tariff_quantity": batch.tariff_quantity if batch else None,
        "tariff_unit": batch.tariff_unit if batch else None,
        "price_bases": batch.tariff_quantity / batch.basis if batch else None,
    }


def ridan_notes(terms: dict) -> list[str]:
    """Реквизиты одной редакции для расчёта закупки, сметы и примечания в Excel."""
    location = [
        terms.get("filename"),
        terms.get("file"),
        f"лист {terms['sheet']}" if terms.get("sheet") else None,
        terms.get("cell") or (f"строка {terms['row']}" if terms.get("row") else None),
        f"стр. {terms['page']}" if terms.get("page") else None,
    ]
    group = f"Группа {terms['discount']} · " if terms.get("discount") else ""
    notes = [
        " · ".join(filter(None, [terms.get("code"), *location])),
        f"Поставка — {terms.get('availability') or 'не указана'} · {group}скидка не подтверждена.",
    ]
    if terms.get("pack"):
        notes.append(f"В упаковке — {terms['pack']}.")
    if terms.get("min_order"):
        notes.append(f"Минимальный заказ — {terms['min_order']}.")
    if terms.get("warning"):
        notes.append(terms["warning"])
    return list(filter(None, notes))


def estimate(
    quantity: Decimal,
    unit: str | None,
    offer: dict,
    context: dict,
    rules: list[dict],
    *,
    supplier_subtotal: Decimal | None = None,
    order: OrderUnits | str | None = None,
) -> dict[str, Any]:
    offer = fx_rates.for_calculation(offer, context)
    if amount := conditional_amount(offer, context):
        offer = {**offer, "listed_price": amount, "discount_included": True}
    order = plan_units(quantity, unit, offer) if order is None else order
    batch = order if isinstance(order, OrderUnits) else None
    purchase = batch.actual if batch else None
    terms = offer.get("source_terms") or {}
    missing = []
    if isinstance(order, str):
        missing.append(order)
    else:
        try:
            check_stock(offer, order.tariff_quantity)
        except PriceUnavailable as error:
            if terms.get("ldrf"):
                missing.append(str(error))
                batch = purchase = None
            else:
                missing.append("Недостаточно доступного количества")
    if offer.get("vi_unconfirmed"):
        missing.append("Не подтверждено при последнем обновлении")
    if not (offer.get("pack_quantity") or offer.get("order_increment")):
        missing.append("Упаковка и кратность заказа не подтверждены")
    if not applies(offer, context, context["date"]):
        missing.append("Условия предложения не подходят к потребности")
    source_unit = normalize_unit(offer.get("source_unit", offer.get("product_unit")))
    if batch and (
        not source_unit
        or (not batch.converted and not batch.pack and source_unit != normalize_unit(unit))
    ):
        missing.append("Единицы товара и потребности не подтверждены")
    if (
        terms.get("adl")
        and batch
        and normalize_unit((terms.get("chosen") or {}).get("unit")) != batch.tariff_unit
    ):
        missing.append("Единица тарифа АДЛ не соответствует партии")
        batch = purchase = None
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
        and offer.get("region_id")
        and offer.get("quote_region") == offer.get("region_id")
        and (
            "quote_sku" not in offer
            or (offer.get("sku") and str(offer["quote_sku"]) == str(offer["sku"]))
        )
        and ("observed_wholesale" not in offer or number(offer["observed_wholesale"]) == wholesale)
    )
    chosen_wholesale = wholesale is not None and (
        confirmed_api or offer.get("purchase_price_field") == "wholesale_price"
    )
    if api_catalog and not confirmed_api:
        missing.append("Договорная оптовая цена для региона не подтверждена")
    base = offer.get("price_quantity")
    if api_catalog and not confirmed_api:
        batch = None
        purchase = None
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
    if terms.get("metallservis"):
        rules = []
        try:
            known_price = metallservis_pricing.selected(offer)
            basis_field = "price_with_vat"
            if field == "price_without_vat":
                raise PriceUnavailable("Нет подтверждённой ставки НДС для пересчёта")
            price = known_price
        except PriceUnavailable as error:
            missing.append(str(error))
            known_price = price = None
            batch = purchase = None
    if terms.get("newinex") and terms.get("retail_only"):
        # У РРЦ есть техническая копия в listed_price для учёта прайсов.
        # В закупочном плане показываем исходный тариф без стоимости заказа.
        missing.append("РРЦ NEWINEX — ориентир. Закупочные условия не подтверждены")
        basis_field, known_price, price = "retail_price", offer.get("retail_price"), None
        batch = purchase = None
    if terms.get("cnp"):
        missing.append("Розничная цена CNP — ориентир. Закупочные условия не подтверждены")
        batch = purchase = None
    if terms.get("ridan"):
        missing.append("Розничная цена Ридан — ориентир. Закупочные условия не подтверждены")
        missing.extend(ridan_notes(terms))
        if not terms.get("price_date"):
            missing.append("Дата прайса не указана")
        if offer.get("price_status") == "on_request":
            missing.append("Цена по запросу")
        batch = purchase = None
    if terms.get("ldrf"):
        rules = []
        basis_field, known_price = "listed_price", ldrf_pricing.selected(offer)
        if known_price is None:
            missing.append("ЛД — цена по запросу")
            price = None
        elif terms["selected"] != "personal":
            missing.append(ldrf_pricing.LABELS[terms["selected"]] + ". Условия не подтверждены")
            batch = purchase = None
        if batch and terms.get("unconfirmed_price_unit"):
            missing.append("ЛД не подтвердил единицу и базу цены")
            batch = purchase = None
    if (
        terms.get("unconfirmed_client_prices")
        or terms.get("unconfirmed_price")
        or terms.get("currency_assumption")
    ):
        missing.append(terms.get("currency_assumption") or "Закупочная цена не подтверждена")
        known_price = price = None
    goods = batch.cost(known_price) if known_price is not None and batch else None
    discount_base_total = goods
    rule_ids, discount_amount = [], None
    if goods is not None and price is not None:
        discounts = discount_candidates(
            rules, offer, context, batch.tariff_quantity, goods, supplier_subtotal
        )
        if discounts and offer.get("discount_included") is False:
            try:
                total, rule_ids, ambiguous, fixed = apply_discounts(
                    goods, batch, discounts, offer, basis_field, context["tax_comparison_mode"]
                )
            except PriceUnavailable as error:
                missing.append(str(error))
                total, ambiguous, fixed = goods, False, None
            if fixed and not fixed.comparable and fixed.source_mode != "unknown":
                missing.append("Налоговая база договорной цены не подтверждена")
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
    if goods is not None:
        goods = money(goods)
    return {
        "purchase_quantity": purchase,
        "excess_quantity": batch.surplus if batch else None,
        "supplier_quantity": batch.quantity if batch else None,
        "supplier_unit": batch.supplier_unit if batch else None,
        "pack_size": batch.pack if batch else None,
        "pack_content_unit": batch.content_unit if batch else None,
        "price_unit": offer.get("price_unit"),
        "quantity_note": batch.note if batch else None,
        "conversion": _conversion(offer, batch),
        "allocated_quantity": quantity,
        "currency": currency,
        "goods_total": goods,
        "discount_base_total": discount_base_total if goods is not None else None,
        "discount_amount": discount_amount,
        "discount_rule_ids": rule_ids,
        "unit_price": goods / purchase if goods is not None else None,
        "price_basis": field if price is not None else None,
        "source_price": known_price,
        "commercial_price_type": basis_field
        if valuation or terms.get("ldrf") or terms.get("newinex")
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
