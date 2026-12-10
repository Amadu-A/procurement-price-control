# app/domain/specification_prices.py
"""Выбор применимого предложения для предварительной оценки спецификации."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.domain.pricing import applies, apply_discounts, commercial_quantity, discount_candidates
from app.domain.xlsx_profile import normalize_unit

CENT = Decimal(".01")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def unit(value: str | None) -> str:
    result = normalize_unit(value or "").casefold()
    return "м" if result in {"пог. м", "м.п.", "м.п", "м. п.", "метр", "погонный метр"} else result


def quantity(value) -> Decimal | None:
    try:
        number = Decimal(str(value).replace(" ", "").replace(",", "."))
        if number.is_finite() and 0 < number <= Decimal("1e16"):
            return number
    except (InvalidOperation, ValueError):
        pass
    return None


def evaluate(row: dict, offer: dict, rules: list, context: dict) -> dict | None:
    qty = quantity(row["quantity"])
    if offer.get("price_status") in {"invalid", "missing", "on_request"}:
        return None
    if not qty or not applies(offer, context, context["date"]):
        return None
    currency = offer.get("currency")
    if not currency or currency != context["comparison_currency"]:
        return None
    requested, basis_unit = unit(row["unit"]), unit(offer.get("price_unit"))
    basis = offer.get("price_quantity")
    if (
        basis_unit == "упак."
        and requested == unit(offer.get("product_unit"))
        and offer.get("pack_quantity")
    ):
        basis = (basis or 0) * offer["pack_quantity"]
    elif not requested or requested != basis_unit:
        return None
    if not basis or basis <= 0 or commercial_quantity(qty, offer) != qty:
        return None
    if offer.get("available_quantity") is not None and qty > offer["available_quantity"]:
        return None
    api = offer.get("source_kind") == "openapi"
    regional = not api or (
        offer.get("quote_seen")
        and offer.get("quote_region") == offer.get("region_id")
        and offer.get("quote_currency_confirmed")
        and (
            not context.get("organization_guid")
            or context["organization_guid"] == offer.get("organization_guid")
        )
    )
    wholesale = offer.get("wholesale_price") if regional else None
    retail = offer.get("retail_price") if regional else None
    mode = offer.get("vat_mode") or "unknown"
    desired = context["tax_comparison_mode"]
    field = "price_without_vat" if desired == "without_vat" else "price_with_vat"
    taxed = offer.get(field)
    if desired == "estimate" and taxed is None:
        field = "price_without_vat"
        taxed = offer.get(field)
    if wholesale is not None and wholesale > 0:
        raw, kind = wholesale, "wholesale"
    elif retail is not None and retail > 0:
        raw, kind = retail, "retail"
    else:
        raw, kind = (taxed if taxed is not None else offer.get("listed_price")), "catalog"
    if raw is None or raw <= 0:
        return None
    known_tax = (
        "no_vat"
        if mode == "no_vat"
        else ("without_vat" if field == "price_without_vat" else "with_vat")
        if kind == "catalog" and taxed is not None
        else {"included": "with_vat", "excluded": "without_vat"}.get(mode, "unknown")
    )
    if desired != "estimate" and known_tax not in {desired, "no_vat"}:
        return None
    price = raw / basis
    total = price * qty
    percent = None
    # Оптовая колонка общего прайса задаёт базу закупки. Договор подтверждает кабинет или реквизиты соглашения.
    individual = (api and regional) or bool(
        offer.get("contract_guid") and offer["contract_guid"] == context.get("contract_guid")
    )
    contract = price if kind == "wholesale" and individual else None
    if kind != "wholesale" and offer.get("discount_included") is False:
        eligible = discount_candidates(rules, offer, context, qty, total, None)
        adjusted, applied, ambiguous = apply_discounts(total, qty, basis, eligible)
        if ambiguous:
            return None
        if applied:
            chosen = [r for r in eligible if str(r["id"]) in applied]
            if all(r["discount_type"] == "percentage" for r in chosen):
                percent = (1 - adjusted / total) * 100
            price = adjusted / qty
            contract = price if any(r["discount_type"] == "fixed_price" for r in chosen) else None
            kind = "discounted_" + kind
    seen = (
        offer.get("quote_seen")
        if api and kind in {"wholesale", "retail", "discounted_retail"}
        else (offer.get("catalog_seen") or offer.get("created_at"))
    )
    if not seen:
        return None
    seen = seen.date() if isinstance(seen, datetime) else seen
    if not isinstance(seen, date):
        return None
    quoted = money(price)
    return dict(
        supplier_id=str(offer["supplier_id"]),
        supplier_name=offer["supplier_name"],
        offer_id=str(offer["offer_id"]),
        offer_version_id=str(offer["offer_version_id"]),
        contract_price=str(money(contract)) if contract is not None else None,
        retail_price=str(money(retail / basis)) if retail and retail > 0 else None,
        discount_percent=str(percent.normalize()) if percent else None,
        purchase_price=str(quoted),
        total=str(money(quoted * qty)),
        currency=currency,
        price_date=seen.isoformat(),
        price_type=kind,
        is_estimated=contract is None or known_tax == "unknown",
        vat_basis=known_tax,
        source_url=offer.get("product_url"),
        source_description="Цена по прайсу — " + offer["supplier_name"],
    )


def choose_price(row: dict, offers: list, rules: dict, context: dict) -> dict | None:
    choices = [
        value
        for o in offers
        if (value := evaluate(row, o, rules.get(o["supplier_id"], []), context))
    ]
    tax = {v["vat_basis"] for v in choices} - {"no_vat"}
    if len(tax) > 1 or ("unknown" in tax and len({v["vat_basis"] for v in choices}) > 1):
        return None
    return min(
        choices,
        key=lambda v: (Decimal(v["purchase_price"]), v["is_estimated"], v["offer_id"]),
        default=None,
    )
