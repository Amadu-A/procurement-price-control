# app/domain/specification_variants.py
"""Сравнение найденных предложений вне множества, разрешённого закупочным расчётом."""

from decimal import Decimal

from app.domain.pricing import applies
from app.domain.specification_decisions import mapper_issues
from app.domain.specification_prices import choose_price, source_tariffs, unit_amount
from app.domain.specification_quantities import PriceUnavailable, mass_pack, parameters, unit

_REFERENCE = "Только для бюджета. Требуется подтверждение до заказа."
_DIMENSIONS = {"thread", "length", "diameter", "dn", "cores", "section", "nominal_flow", "max_flow"}
_IDENTIFIERS = {"article", "model", "mark", "series", "cable_mark", "hose"}


def relevance(check: dict) -> tuple:
    roles = set(check.get("confirmed_roles", ()))
    return (
        check.get("accepted", False),
        check.get("pricing_eligibility") == "reference_only",
        "type" in roles,
        "purpose" in roles,
        len(roles & _DIMENSIONS),
        "standard" in roles,
        "valve_type" in roles,
        bool(check.get("evidence_sources")),
        len(roles & _IDENTIFIERS),
        len(roles),
        -len(check.get("conflicting_characteristics", ())),
        -len(check.get("reasons", ())),
    )


def shortlist(extraction: dict) -> list[tuple]:
    """Ограничиваем чтение коммерческих данных уже после технической проверки."""
    selected = []
    for c in extraction.get("candidates", ()):
        for check in c["offers"]:
            roles = set(check.get("confirmed_roles", ()))
            if not check["accepted"]:
                if any(
                    s.startswith(("Работа по", "Требуется изготовление", "Недостаточно исходных"))
                    for s in check.get("source_conflicts", ())
                ):
                    continue
                if not (roles & _IDENTIFIERS or "type" in roles or {"cores", "section"} <= roles):
                    continue
                if (
                    any(f["name"] in {"Марка", "Модель", "Артикул"} for f in extraction["verified"])
                    and not roles & _IDENTIFIERS
                ):
                    continue
            selected.append((c["product_id"], check))
    return sorted(selected, key=lambda pair: relevance(pair[1]), reverse=True)[:16]


def _tariff(offer: dict, context: dict) -> dict:
    """Показываем доступный тариф без суммы при неподтверждённом пересчёте."""
    if not applies(offer, context, context["date"]) or offer.get("price_status") in (
        "missing",
        "invalid",
        "on_request",
    ):
        return {}
    try:
        base, _, _, quote = source_tariffs(offer, context)
    except PriceUnavailable:
        return {}
    label = offer.get("price_unit")
    if offer.get("source_kind") == "openapi" and not quote:
        labels = {unit(p["value"]) for p in parameters(offer).get("unit", [])}
        label = next(iter(labels)) if len(labels) == 1 else None
    elif label and offer.get("price_quantity") and offer["price_quantity"] != 1:
        label = f"{offer['price_quantity']} {label}"
    return dict(
        purchase_price=unit_amount(base.amount),
        currency=offer.get("currency"),
        supplier_unit=mass_pack(offer) or label,
        source_type="openapi_products" if quote else "price_list",
    )


def _variant(row, pid, check, offer, rules, context, origin, chosen):
    reasons = []
    if chosen.get("total") and chosen["offer_id"] == str(offer["offer_id"]):
        value = dict(chosen)
    else:
        value = choose_price(
            row, [offer | {"technical_match": check}], rules, context, reasons=reasons
        )
    tariff = value or _tariff(offer, context)
    source = {"agreement": "Соглашение", "openapi_products": "API"}.get(
        tariff.get("source_type"), "Прайс"
    )
    if tariff.get("discount_rule_ids") and source != "Соглашение":
        source += " и соглашение"
    data = dict(
        product_id=pid,
        offer_id=str(offer["offer_id"]),
        product_name=offer.get("original_name"),
        product_article=offer.get("supplier_article") or offer.get("mpn_raw"),
        product_model=offer.get("card_model"),
        supplier_sku=offer.get("sku"),
        product_card_url=f"{origin}/?product={pid}",
        supplier_name=offer["supplier_name"],
        source=source,
        source_description=tariff.get("source_description"),
        match_status=check.get("match_status", "exact"),
        pricing_eligibility=check.get("pricing_eligibility", "automatic"),
        requires_confirmation=check.get("requires_confirmation", False)
        or not value
        or value.get("is_estimated", False),
        order_allowed=bool(
            value and not value.get("is_estimated") and check.get("order_allowed", True)
        ),
        reasons=check.get("reasons", []) + reasons,
        warnings=tariff.get("warnings", []),
    )
    for k in (
        "purchase_price",
        "currency",
        "supplier_unit",
        "supplier_quantity",
        "total",
        "quantity_note",
        "price_date",
    ):
        data[k] = tariff.get(k)
    for k in (
        "confirmed_characteristics",
        "unconfirmed_characteristics",
        "conflicting_characteristics",
        "source_conflicts",
        "evidence_sources",
    ):
        data[k] = check.get(k, [])
    data["evidence"] = check.get("evidence", {})
    return data, value


def compare(row, item, price, candidates, offers, allowed, rules, context, origin):
    """Оценка не влияет на пороги скидок штатного расчёта и запросы котировок."""
    issues = mapper_issues(row, item.get("onec"))
    price["mapper_conflicts"] = issues
    price["warnings"].extend(issues)
    price.update(
        pricing_eligibility="automatic" if price["total"] else "excluded",
        order_allowed=bool(
            price["total"]
            and price["match_status"] == "exact"
            and not issues
            and not price.get("is_estimated")
        ),
        requires_confirmation=bool(
            issues
            or price["match_status"] != "exact"
            or not price["total"]
            or price.get("is_estimated")
        ),
    )
    lookup = {str(o["offer_id"]): o for pid, _ in candidates for o in offers.get(pid, ())}
    choices = [
        (pid, check, lookup[check["id"]]) for pid, check in candidates if check["id"] in lookup
    ]
    # Сохраняем выбранный вариант даже при множестве эквивалентных предложений.
    for o in allowed:
        if str(o["offer_id"]) == price["offer_id"] or not candidates:
            choices.insert(
                0,
                (
                    str(o.get("product_id") or price["product_id"]),
                    o.get("technical_match") or {"accepted": True},
                    o,
                ),
            )
    ranked = []
    for pid, check, o in choices:
        v, value = _variant(row, pid, check, o, rules, context, origin, price)
        if issues:
            v.update(order_allowed=False, requires_confirmation=True)
        rank = (
            v["offer_id"] == price["offer_id"],
            *relevance(check),
            bool(value),
            bool(v["purchase_price"]),
        )
        ranked.append((rank, v, value))
    variants = []
    seen = set()
    reference = None
    for _, v, value in sorted(ranked, key=lambda t: t[0], reverse=True):
        signature = (v["product_id"], v["supplier_name"], v["product_article"])
        if signature in seen:
            continue
        seen.add(signature)
        if (
            value
            and v["pricing_eligibility"] == "reference_only"
            and not reference
            and not price["total"]
        ):
            reference = (v, value)
        variants.append(v)
        if len(variants) == 5:
            break
    price["variants"] = variants
    if reference:
        v, value = reference
        price["pricing_eligibility"] = "reference_only"
        if context.get("budget"):
            price.update(
                value,
                product_id=v["product_id"],
                status="reference",
                match_method="name",
                is_estimated=True,
                order_allowed=False,
                requires_confirmation=True,
                warnings=[_REFERENCE, *v["reasons"], *issues, *value["warnings"]],
                estimation_reasons=[*value["estimation_reasons"], "reference_only"],
            )
        return Decimal(value["total"])
    return None
