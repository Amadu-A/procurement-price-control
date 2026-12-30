# app/domain/specification_variants.py
"""Сравнение найденных предложений вне множества, разрешённого закупочным расчётом."""

from decimal import Decimal
from html import unescape

from app.domain import ldrf_pricing, metallservis_pricing
from app.domain.catalog import fingerprint
from app.domain.pricing import applies
from app.domain.specification_decisions import mapper_issues
from app.domain.specification_prices import (
    best_price,
    choose_price,
    mark_cnp_reference,
    mark_ridan_reference,
    source_tariffs,
    unit_amount,
)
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
        -len(check.get("conflicting_characteristics", ())) if check.get("checks") else 0,
        len(roles) if check.get("checks") else 0,
        bool(check.get("article_evidence") in ("field", "title")),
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


def _prioritize_executions(items, identity):
    """Сначала по одному продавцу каждого изделия и исполнения в порядке релевантности."""
    seen = set()
    first, rest = [], []
    for item in items:
        pid, execution = identity(item)
        key = pid, tuple(sorted(execution.items()))
        (rest if key in seen else first).append(item)
        seen.add(key)
    return first + rest


def shortlist(extraction: dict) -> list[tuple]:
    """Ограничиваем чтение коммерческих данных уже после технической проверки."""
    selected = []
    for c in extraction.get("candidates", ()):
        for check in c["offers"]:
            if check.get("replacement_blocked"):
                continue
            roles = set(check.get("confirmed_roles", ()))
            if not check["accepted"] and check.get("pricing_eligibility") != "reference_only":
                if any(
                    s.startswith(("Работа по", "Требуется изготовление", "Недостаточно исходных"))
                    for s in check.get("source_conflicts", ())
                ):
                    continue
                if (
                    extraction.get("profile")
                    and "type" not in roles
                    and not check.get("article_evidence")
                ):
                    continue
                if not extraction.get("profile") and not (
                    roles & _IDENTIFIERS or "type" in roles or {"cores", "section"} <= roles
                ):
                    continue
                if (
                    not extraction.get("profile")
                    and not check.get("checks")
                    and any(
                        f["name"] in {"Марка", "Модель", "Артикул"} for f in extraction["verified"]
                    )
                    and not roles & _IDENTIFIERS
                ):
                    continue
            selected.append((c["product_id"], check))
    ordered = sorted(selected, key=lambda pair: relevance(pair[1]), reverse=True)
    if (extraction.get("article_decision") or {}).get("kind") in {
        "conflict",
        "ambiguous",
        "insufficient",
    }:
        ordered = _prioritize_executions(
            ordered, lambda pair: (pair[0], pair[1].get("execution", {}))
        )
    return [
        v
        for i, v in enumerate(ordered)
        if i < 16 or v[1].get("pricing_eligibility") == "reference_only" or v[1]["accepted"]
    ]


def _tariff(offer: dict, context: dict, calculated: dict | None = None) -> dict:
    """Показываем доступный тариф без суммы при неподтверждённом пересчёте."""
    if (offer.get("source_details") or {}).get("profile") == "valtec_public":
        return {}
    terms = offer.get("source_terms") or {}
    if terms.get("unconfirmed_client_prices") or terms.get("currency_assumption"):
        return {}
    if terms.get("metallservis"):
        if not calculated:
            return {}
        return dict(
            calculated, purchase_price=calculated["raw_price"], supplier_unit=calculated["raw_unit"]
        )
    if terms.get("ridan"):
        if calculated:
            return calculated
        if terms.get("price_kind") in {"blocked", "conflict", "on_request", "missing"}:
            unavailable = {}
            mark_ridan_reference(unavailable, offer)
            return unavailable
    if fx := terms.get("valuation"):
        if calculated:
            return calculated
        tariff = dict(
            valuation=fx,
            purchase_price=fx.get("rub") or fx.get("original"),
            supplier_unit=fx.get("unit"),
            currency="RUB" if fx.get("rub") else fx.get("currency"),
            warnings=[terms["assessment"]],
        )
        if terms.get("cnp"):
            mark_cnp_reference(tariff, offer["supplier_name"])
            tariff["price_date"] = fx.get("price_date")
            if terms.get("unconfirmed_price_unit"):
                tariff["supplier_unit"] = None
        if terms.get("ridan"):
            if not fx.get("rub"):
                tariff["currency"] = fx.get("original_currency") or fx.get("currency")
            mark_ridan_reference(tariff, offer)
        return tariff
    if (offer.get("source_terms") or {}).get("adl"):
        # У АДЛ цена одной штуки может быть недействительна для этой партии.
        return calculated or {}
    if (
        offer.get("refresh_status") == "withdrawn"
        or not applies(offer, context, context["date"])
        or offer.get("price_status")
        in (
            "missing",
            "invalid",
            "on_request",
        )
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
    seen = (
        offer.get("quote_seen")
        if quote
        else offer.get("price_date") or offer.get("catalog_seen") or offer.get("created_at")
    )
    result = dict(
        price_date=seen.isoformat()[:10]
        if seen and (quote or not offer.get("undated_price"))
        else None,
        purchase_price=unit_amount(base.amount),
        currency=offer.get("currency"),
        supplier_unit=mass_pack(offer) or label,
        source_type="openapi_products" if quote else "price_list",
    )
    if terms.get("ridan"):
        result.update(
            currency=offer.get("currency") or terms.get("original_currency"),
            vat_basis=base.basis,
            source_vat_mode=base.source_mode,
            vat_comparable=base.comparable,
        )
        mark_ridan_reference(result, offer)
    if terms.get("ldrf"):
        title = ldrf_pricing.LABELS[terms["selected"]]
        result.update(
            price_date=offer["price_date"].isoformat() if offer.get("price_date") else None,
            supplier_unit=None if terms.get("unconfirmed_price_unit") else label,
            source_description=f"{title} — {offer['supplier_name']}",
            warnings=[title],
        )
    return result


def technical_key(offer: dict) -> str:
    """Цена может меняться отдельно от товара и параметров, на которых основан допуск."""
    terms = offer.get("source_terms") or {}
    extra = []
    if terms.get("metallservis"):
        extra = [
            terms.get(k) for k in ("variant", "unit", "threshold_t", "defective", "check_size")
        ]
    return fingerprint(
        [
            offer.get(k)
            for k in (
                "product_id",
                "supplier_id",
                "source_id",
                "sku",
                "original_name",
                "supplier_article",
                "mpn_raw",
                "card_model",
                "manufacturer_id",
                "catalog_parameters",
            )
        ]
        + extra
    )


def threshold_key(offer: dict, rules: dict) -> str | None:
    """Отличает пересечение порога своей корзиной от изменения внешнего тарифа или соглашения."""
    entries = rules.get(offer["supplier_id"], [])
    if not any(r.get("amount_basis") == "supplier_total" and r.get("min_amount") for r in entries):
        return None
    base = {
        k: offer.get(k)
        for k in (
            "listed_price",
            "contract_price",
            "retail_price",
            "wholesale_price",
            "price_with_vat",
            "price_without_vat",
            "source_terms",
            "quote_seen",
            "price_date",
            "payment_terms",
            "delivery_terms",
            "contract_guid",
            "organization_guid",
        )
    }
    return fingerprint([base, sorted(entries, key=lambda r: str(r["id"]))])


def menu_order(variants: list[dict], selected: str | None) -> list[dict]:
    """После проверки оставляет текущий выбор и лучшие тарифы по тем же правилам, что автомат."""
    eligible = [v for v in variants if v.get("selectable")]
    options = [v for v in eligible if v["offer_id"] == selected]
    rest = [v for v in eligible if v["offer_id"] != selected]

    def level(v: dict) -> tuple:
        """Ценовые ориентиры всегда идут после применимых предложений."""
        return (
            v["pricing_eligibility"] == "reference_only",
            v["match_status"] != "exact",
            len(v["unconfirmed_characteristics"]),
            v.get("article_evidence") not in {"field", "title", "variant"},
            len(v.get("differences", [])),
        )

    while rest and len(options) < 3:
        rank = min(map(level, rest))
        group = [v for v in rest if level(v) == rank]
        choice = best_price([dict(v, warnings=list(v["warnings"])) for v in group])
        if (
            len(options) == 2
            and any(o.get("split_delivery") for o in options)
            and (whole := [v for v in group if not v.get("split_delivery")])
        ):
            choice = best_price([dict(v, warnings=list(v["warnings"])) for v in whole])
        options.append(choice)
        rest = [v for v in rest if v["offer_id"] != choice["offer_id"]]
    return options


def _metallservis(row, check, offer, context, data, value):
    terms = offer["source_terms"]
    label = metallservis_pricing.caption(terms)
    data["search_note"] = " · ".join(filter(None, (label, data.get("search_note"))))
    data["source_url"] = terms.get("url")
    if value:
        data.update(
            tariff_options=value["tariff_options"], tariff_decision=value["tariff_decision"]
        )
        return
    prices = metallservis_pricing.options(offer)
    for rate in prices:
        preview = choose_price(
            row,
            [dict(offer, technical_match=check, metallservis_tariff_id=rate["id"])],
            {},
            context,
        )
        rate["total"] = preview["total"] if preview else None
    data.update(
        currency=offer.get("currency"),
        pricing_eligibility="excluded",
        tariff_options=prices,
        tariff_decision=dict(
            provider="metallservis",
            manual=True,
            status="ambiguous" if len(prices) > 1 else "unknown",
        ),
        warnings=[label, *(f"{r['amount']} ₽/{r['unit']} с НДС · {r['basis']}" for r in prices)],
    )


def _variant(row, pid, check, offer, rules, context, origin, chosen):
    reasons = []
    terms = offer.get("source_terms") or {}
    if (
        (
            terms.get("cnp")
            or terms.get("ridan")
            or (terms.get("newinex") and terms.get("retail_only"))
            or terms.get("ldrf")
            and terms.get("selected") in {"moc", "retail"}
        )
        and check.get("pricing_eligibility", "automatic") == "automatic"
        and check.get("accepted")
    ):
        check = dict(check, pricing_eligibility="reference_only")
    if offer.get("vi_unconfirmed"):
        check = dict(
            check,
            manual_only=True,
            pricing_eligibility="excluded",
            order_allowed=False,
            requires_confirmation=True,
            reasons=[*check.get("reasons", []), "Не подтверждено при последнем обновлении"],
        )
    if chosen.get("total") and chosen["offer_id"] == str(offer["offer_id"]):
        value = dict(chosen)
    else:
        value = choose_price(
            row, [offer | {"technical_match": check}], rules, context, reasons=reasons
        )
    raw = _tariff(offer, context, value)
    tariff = value or raw
    source = {"agreement": "Соглашение", "openapi_products": "API"}.get(
        tariff.get("source_type"), "Прайс"
    )
    if tariff.get("discount_rule_ids") and source != "Соглашение":
        source += " и соглашение"
    origins = check.get("found_by", [])
    labels = {
        "Article": "артикулу",
        "Caption": "коду в названии",
        "configuration": "исполнению",
        "name": "наименованию",
    }
    search_note = "Найдено по " + " и ".join(labels[k] for k in origins) if origins else ""
    actual = check.get("found_article") or offer.get("mpn_raw") or offer.get("supplier_article")
    if requested := check.get("requested_article"):
        field = "Запрошено" if row.get("article") else "Подсказка из названия"
        search_note += f" · {field} {requested} · В предложении {actual or 'код не указан'}"
    data = dict(
        product_id=pid,
        found_by=check.get("found_by", []),
        requested_article=check.get("requested_article"),
        found_article=actual,
        search_note=search_note or None,
        source_id=str(offer.get("source_id") or ""),
        source_kind=offer.get("source_kind"),
        source_revision=offer.get("source_revision"),
        refresh_key=offer.get("refresh_key"),
        refresh_status=offer.get("refresh_status"),
        checked_at=offer.get("checked_at"),
        calculation_error=" · ".join(reasons) or None,
        offer_id=str(offer["offer_id"]),
        offer_version_id=str(offer["offer_version_id"]),
        supplier_id=str(offer["supplier_id"]),
        technical_key=technical_key(offer),
        threshold_key=threshold_key(offer, rules),
        relation=check.get("relation", "same"),
        differences=check.get("differences", []),
        article_evidence=check.get("article_evidence"),
        source_url=tariff.get("source_url")
        or (None if terms.get("ridan") else offer.get("product_url")),
        split_delivery=tariff.get("split_delivery", False),
        technical_comment=check.get("technical_comment", ""),
        product_name=unescape(offer.get("original_name") or ""),
        product_article=offer.get("supplier_article") or offer.get("mpn_raw"),
        product_model=offer.get("card_model"),
        product_mpn=offer.get("mpn_raw") or offer.get("card_mpn"),
        raw_price=raw.get("purchase_price"),
        raw_unit=raw.get("supplier_unit"),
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
        **({"valuation": tariff["valuation"]} if tariff.get("valuation") else {}),
    )
    for k in (
        "purchase_price",
        "contract_price",
        "retail_price",
        "vat_basis",
        "currency",
        "supplier_unit",
        "supplier_quantity",
        "total",
        "quantity_note",
        "price_date",
        "price_type",
        "vat_comparable",
        "source_type",
        "source_field",
        "source_vat_mode",
        "vat_rate",
        "unit_changed",
        "excess_quantity",
        "actual_quantity",
        "pack_size",
        "is_estimated",
        "discount_rule_ids",
        "discount_percent",
        "quote_warning",
        "last_checked_at",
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
    if "thermo_query" in check:
        data["thermo_query"] = check["thermo_query"]
    if not value and offer.get("refresh_status") == "withdrawn":
        data["calculation_error"] = "Поставщик отозвал тариф. Актуальной цены нет"
    if not value:
        data["raw_price"] = data["purchase_price"]
        data["raw_unit"] = data["supplier_unit"]
        data["quote_warning"] = context.get("quote_errors", {}).get(data["offer_id"])
    if terms.get("metallservis"):
        _metallservis(row, check, offer, context, data, value)
    return data, value


def compare(row, item, price, candidates, offers, allowed, rules, context, origin):
    """Оценка не влияет на пороги скидок штатного расчёта и запросы котировок."""
    decision = item.get("characteristic_extraction", {}).get("article_decision") or {}
    issues = mapper_issues(row, item.get("onec"))
    price["mapper_conflicts"] = issues
    price["warnings"].extend(issues)
    price.update(
        pricing_eligibility="automatic" if price["total"] else "excluded",
        order_allowed=bool(
            price["total"]
            and price["match_status"] == "exact"
            and not price.get("unconfirmed_characteristics")
            and not decision.get("warnings")
            and not issues
            and not price.get("is_estimated")
        ),
        requires_confirmation=bool(
            issues
            or price["match_status"] != "exact"
            or price.get("unconfirmed_characteristics")
            or decision.get("warnings")
            or not price["total"]
            or price.get("is_estimated")
        ),
    )
    lookup = {str(o["offer_id"]): o for pid, _ in candidates for o in offers.get(pid, ())}
    choices = [
        (pid, check, lookup[check["id"]]) for pid, check in candidates if check["id"] in lookup
    ]
    accepted_ids = {str(o["offer_id"]) for o in allowed}
    # Сохраняем выбранный вариант даже при множестве эквивалентных предложений.
    for o in allowed:
        if str(o["offer_id"]) == price["offer_id"] or str(o["offer_id"]) not in lookup:
            choices.insert(
                0,
                (
                    str(o.get("product_id") or price["product_id"]),
                    o.get("technical_match") or {"accepted": True},
                    o,
                ),
            )
    ranked = []
    seen = set()
    for pid, check, o in choices:
        key = (str(o["offer_id"]), str(o["offer_version_id"]))
        if key in seen:
            continue
        seen.add(key)
        v, value = _variant(row, pid, check, o, rules, context, origin, price)
        if v["pricing_eligibility"] == "reference_only":
            v.update(is_estimated=True, order_allowed=False, requires_confirmation=True)
        if issues:
            v.update(order_allowed=False, requires_confirmation=True)
        v["selectable"] = bool(
            value
            and (
                (
                    v["offer_id"] in accepted_ids
                    and check.get("accepted")
                    and v["match_status"] in {"exact", "preliminary"}
                    and v["pricing_eligibility"] == "automatic"
                )
                or v["pricing_eligibility"] == "reference_only"
            )
        )
        rank = (
            v["offer_id"] == price["offer_id"],
            *relevance(check),
            bool(value),
            bool(v["purchase_price"]),
        )
        ranked.append((rank, v, value))
    variants = []
    reference = None
    for _, v, value in sorted(ranked, key=lambda t: t[0], reverse=True):
        if (
            value
            and v["pricing_eligibility"] == "reference_only"
            and not reference
            and not price["total"]
        ):
            reference = (v, value)
        variants.append(v)
    if decision.get("kind") in {"conflict", "ambiguous", "insufficient"}:
        executions = {check["id"]: check.get("execution", {}) for _, check in candidates}
        variants = _prioritize_executions(
            variants, lambda v: (v["product_id"], executions.get(v["offer_id"], {}))
        )
    price["variants"] = variants
    if reference:
        v, value = reference
        if v.get("relation") == "analogue":
            v = menu_order(variants, None)[0]
            value = next(x for _, o, x in ranked if o["offer_id"] == v["offer_id"])
        price["pricing_eligibility"] = "reference_only"
        if context.get("budget"):
            price.update(
                value,
                product_id=v["product_id"],
                status="reference",
                reason=" · ".join(v["reasons"]) or _REFERENCE,
                match_method="name",
                is_estimated=True,
                order_allowed=False,
                requires_confirmation=True,
                warnings=[_REFERENCE, *v["reasons"], *issues, *value["warnings"]],
                estimation_reasons=[*value["estimation_reasons"], "reference_only"],
            )
        return Decimal(value["total"])
    return None
