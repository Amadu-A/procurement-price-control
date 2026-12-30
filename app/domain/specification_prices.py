# app/domain/specification_prices.py
"""Расчёт одного предложения и выбор стоимости всей партии на согласованной налоговой базе."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from zoneinfo import ZoneInfo

from app.domain import currency as fx_rates
from app.domain import ldrf_pricing, metallservis_matching, metallservis_pricing, valtec
from app.domain.adl_pricing import evaluate as evaluate_adl
from app.domain.fiztech_pricing import evaluate, requested_row
from app.domain.pricing import (
    HUNDRED,
    Tariff,
    applies,
    apply_discounts,
    conditional_amount,
    discount_candidates,
    needs_public_retail,
    ridan_notes,
    tax,
)
from app.domain.specification_quantities import (
    OrderUnits,
    PriceUnavailable,
    display,
    number,
    order_units,
    unit,
)
from app.domain.specification_quantities import (
    money as money,
)

ZERO = Decimal(0)


def mark_cnp_reference(tariff: dict, supplier: str) -> None:
    """Помечает оценку ЦБ и исходный тариф до подтверждения расчётной единицы."""
    tariff.update(
        discount_percent=None,
        source_description=f"Розничная цена · ориентир — {supplier}",
        order_allowed=False,
    )
    tariff["warnings"].append("При оплате в рублях уточните курс CNP на день платежа.")


def mark_ridan_reference(tariff: dict, offer: dict) -> None:
    """Показываем розницу и место публикации, не назначая договорную скидку."""
    terms = offer["source_terms"]
    url = terms.get("url") or ""
    tariff.update(
        price_date=terms.get("price_date"),
        discount_percent=None,
        order_allowed=False,
        is_estimated=True,
        source_description=f"Розничная цена · ориентир — {offer['supplier_name']}",
        source_url=url
        if url.startswith("https://ridan.ru/") and not re.search(r"[\\\s]", url)
        else None,
    )
    if terms.get("unconfirmed_price_unit"):
        tariff["supplier_unit"] = None
    tariff.setdefault("warnings", []).extend(ridan_notes(terms))


def unit_amount(value: Decimal | None) -> str | None:
    if value is None:
        return None
    cents = money(value)
    return (
        str(cents)
        if cents == value
        else display(value.quantize(Decimal("1e-12"), rounding=ROUND_HALF_UP))
    )


def source_tariffs(offer: dict, context: dict):
    if (offer.get("source_terms") or {}).get("unconfirmed_price"):
        if offer["source_terms"].get("source_currency") == "у.е.":
            raise PriceUnavailable("Не подтверждены валюта условной единицы и курс пересчёта")
        if offer["source_terms"].get("discount_basis") == "supplier_base":
            raise PriceUnavailable("Дилерская цена не подтверждена поставщиком")
        if offer["source_terms"].get("base_without_vat"):
            raise PriceUnavailable("Не подтверждена закупочная скидка поставщика")
        raise PriceUnavailable("Аномально низкая цена поставщика требует подтверждения")
    if (offer.get("source_terms") or {}).get("unconfirmed_client_prices"):
        raise PriceUnavailable("Розница и акция для клиента не подтверждены как закупочная цена")
    desired = context["tax_comparison_mode"]
    terms = offer.get("source_terms") or {}
    if terms.get("newinex"):
        # Роль определяется заголовком листа. Техническая копия РРЦ в
        # listed_price не образует второго тарифа, OEM остаётся справочной.
        retail_only = terms.get("retail_only")
        field = "retail_price" if retail_only else "listed_price"
        if not (amount := number(offer.get(field))):
            raise PriceUnavailable("В прайсе NEWINEX нет основной цены")
        base = tax(offer, field, amount, desired)
        if retail_only:
            return base, base, "retail", False
        return base, None, "base", False
    if terms.get("metallservis"):
        amount = metallservis_pricing.selected(offer)
        return tax(offer, "price_with_vat", amount, desired), None, "catalog", False
    if terms.get("ridan"):
        # Это две налоговые колонки одного тарифа, не два предложения.
        pair = ("price_with_vat", "price_without_vat")
        if desired == "without_vat":
            pair = pair[::-1]
        for field in (*pair, "listed_price"):
            if amount := number(offer.get(field)):
                retail = tax(offer, field, amount, desired)
                return retail, retail, "retail", False
        raise PriceUnavailable("Ридан не указал числовую цену")
    if terms.get("ldrf"):
        amount = ldrf_pricing.selected(offer)
        if amount is None:
            raise PriceUnavailable("ЛД — цена по запросу")
        kind = "base" if terms["selected"] == "personal" else "catalog"
        return tax(offer, "listed_price", amount, desired), None, kind, False
    api = offer.get("source_kind") == "openapi"
    observed = offer.get("quote_seen")
    regional = bool(
        api
        and offer.get("source_adapter") == "vi_openapi"
        and observed
        and offer.get("quote_region")
        and offer["quote_region"] == offer.get("region_id")
        and offer.get("quote_currency_confirmed")
        and offer.get("sku")
        and str(offer["sku"]) == str(offer.get("quote_sku"))
        and (
            not context.get("organization_guid")
            or context["organization_guid"] == offer.get("organization_guid")
        )
    )
    retail = number(offer.get("retail_price"))
    if api and (not regional or retail != number(offer.get("observed_retail"))):
        retail = None
    wholesale = number(offer.get("wholesale_price"))
    role = offer.get("purchase_price_field")
    if role == "retail_price" and not retail and not api:
        retail = number(offer.get("listed_price"))
    r = tax(offer, "retail_price", retail, desired) if retail else None
    if not api and (amount := conditional_amount(offer, context)):
        return tax(offer, "listed_price", amount, desired), r, "contract", False
    if needs_public_retail(offer, context):
        if r:
            return r, r, "retail", False
        raise PriceUnavailable("Получатель персональной цены не подтверждён для этой закупки")
    contract = bool(
        (regional and wholesale == number(offer.get("observed_wholesale")))
        or (
            not api
            and (
                (
                    offer.get("contract_guid")
                    and offer["contract_guid"] == context.get("contract_guid")
                )
                or (
                    offer.get("organization_guid")
                    and offer["organization_guid"] == context.get("organization_guid")
                )
            )
        )
    )
    if contract and not api and role == "purchase_price":
        if amount := number(offer.get("listed_price")):
            return tax(offer, "purchase_price", amount, desired), r, "contract", False
        for field in ("price_with_vat", "price_without_vat"):
            if amount := number(offer.get(field)):
                return tax(offer, field, amount, desired), r, "contract", False
    if wholesale and contract:
        return tax(offer, "wholesale_price", wholesale, desired), r, "contract", api
    if not api and offer.get("discount_included") and terms.get("discount_percent") is not None:
        field = "price_without_vat" if desired == "without_vat" else "price_with_vat"
        if desired == "without_vat" and (net := number(terms.get("retail_without_vat_rub"))):
            r = tax(offer, "price_without_vat", net, desired)
        alternate = "price_with_vat" if desired == "without_vat" else "price_without_vat"
        for candidate in (field, "listed_price", alternate):
            if amount := number(offer.get(candidate)):
                kind = (
                    "base"
                    if terms.get("discount_basis") == "supplier_base"
                    else "discounted_retail"
                )
                return tax(offer, candidate, amount, desired), r, kind, False
    # Налоговые колонки основного тарифа — его собственные представления.
    # Они не описывают розничную цену соседней колонки.
    preferred = (
        ("price_without_vat", "price_with_vat")
        if desired == "without_vat"
        else ("price_with_vat", "price_without_vat")
    )
    if not api and role == "purchase_price":
        for field in ("listed_price", *preferred):
            if amount := number(offer.get(field)):
                return tax(offer, field, amount, desired), r, "base", False
        raise PriceUnavailable("В прайсе отсутствует выбранная закупочная цена")
    if r:
        return r, r, "retail", api
    designation = (
        "base" if not api and role in {"purchase_price", "listed_price", *preferred} else "catalog"
    )
    for field in preferred:
        if (amount := number(offer.get(field))) is not None:
            return tax(offer, field, amount, desired), None, designation, False
    if amount := number(offer.get("listed_price")):
        return tax(offer, "listed_price", amount, desired), None, designation, False
    if wholesale and not api:
        return tax(offer, "wholesale_price", wholesale, desired), None, "wholesale", False
    raise PriceUnavailable(
        "Отсутствует положительная цена, применимая к организации и региону"
        if api
        else "Отсутствует положительная цена в действующем прайсе"
    )


@dataclass
class AdjustedPrice:
    tariff: Tariff
    kind: str
    total: Decimal
    percent: Decimal = ZERO
    agreement_date: date | None = None
    rule_ids: tuple = ()
    discount_unknown: bool = False
    warning: str | None = None


def apply_agreement(base, kind, units, offer, rules, context, supplier_extra):
    subtotal = units.cost(base.amount)
    regular = AdjustedPrice(base, kind, subtotal)
    terms = offer.get("source_terms") or {}
    if (
        kind in {"discounted_retail", "base"}
        and offer.get("discount_included")
        and terms.get("discount_percent") is not None
    ):
        regular.percent = Decimal(terms["discount_percent"])
    if kind == "contract" or any(terms.get(k) for k in ("ldrf", "cnp", "ridan", "metallservis")):
        return regular
    eligible = discount_candidates(
        rules,
        offer,
        context,
        units.tariff_quantity,
        subtotal,
        supplier_extra + subtotal if base.comparable else None,
    )
    included = offer.get("discount_included")
    before_discount = included is False and (kind == "retail" or offer.get("purchase_price_field"))
    candidates = (
        eligible
        if before_discount
        else [r for r in eligible if r["discount_type"] == "fixed_price"]
    )
    if not candidates:
        regular.discount_unknown = included is None
        return regular
    adjusted, ids, ambiguous, fixed = apply_discounts(
        subtotal, units, candidates, offer, base.field, context["tax_comparison_mode"]
    )
    if ambiguous:
        regular.discount_unknown = True
        regular.warning = "У действующих соглашений совпал приоритет несовместимых правил."
        return regular
    if fixed:
        rule = next(r for r in candidates if str(r["id"]) == ids[0])
        return AdjustedPrice(
            fixed,
            "contract",
            adjusted,
            agreement_date=rule.get("agreement_date"),
            rule_ids=tuple(ids),
        )
    percent = (subtotal - adjusted) * HUNDRED / subtotal if subtotal else ZERO
    return AdjustedPrice(base, "discounted_" + kind, adjusted, percent, rule_ids=tuple(ids))


def standalone_contract(row, offer, rules, context, supplier_extra, failure):
    """Окончательная цена действующего соглашения может существовать без цены в прайсе."""
    dated = [
        r
        for r in rules
        if r["discount_type"] == "fixed_price"
        and r.get("agreement_date")
        and number(r["discount_value"])
    ]
    if not dated:
        raise PriceUnavailable(failure)
    units = order_units(row, offer)
    eligible = []
    for r in dated:
        tariff = tax(offer, "contract_price", r["discount_value"], context["tax_comparison_mode"])
        subtotal = units.cost(tariff.amount, fixed=True)
        if discount_candidates(
            [r],
            offer,
            context,
            units.tariff_quantity,
            subtotal,
            supplier_extra + subtotal if tariff.comparable else None,
        ):
            eligible.append((r, tariff))
    if not eligible:
        raise PriceUnavailable(f"{failure}. Договорная цена неприменима к условиям закупки")
    eligible.sort(key=lambda pair: (-pair[0]["priority"], str(pair[0]["id"])))
    rule, tariff = eligible[0]
    if any(
        other["priority"] == rule["priority"] and value.amount != tariff.amount
        for other, value in eligible[1:]
    ):
        raise PriceUnavailable(
            "В действующих соглашениях указаны разные договорные цены одного приоритета"
        )
    return units, AdjustedPrice(
        tariff,
        "contract",
        units.cost(tariff.amount, fixed=True),
        agreement_date=rule["agreement_date"],
        rule_ids=(str(rule["id"]),),
    )


def _adl_offer(row: dict, offer: dict, day: date) -> tuple[dict, str, OrderUnits]:
    """Цена за единицу зависит от фактической партии и действующего курса, без сетевых обращений."""
    terms = offer["source_terms"]
    units = order_units(row, offer)
    verdict = evaluate_adl(terms, units.tariff_quantity, day)
    note = " ".join(filter(None, [verdict["reason"], verdict["warning"]]))
    if not (amount := verdict["amount"]):
        raise PriceUnavailable(note)
    source = verdict["chosen"]
    if unit(source.get("unit")) != unit(offer.get("price_unit")):
        raise PriceUnavailable("Единица прайса АДЛ не соответствует единице предложения")
    return (
        dict(
            offer,
            currency="RUB",
            retail_price=amount,
            price_without_vat=amount,
            price_status="numeric",
            price_date=date.fromisoformat(verdict["stamp"][:10]),
            product_url=source.get("url") or offer.get("product_url"),
            purchase_price_field="retail_price",
            vat_mode="excluded",
            vat_rate=None,
            vat_by_field={},
            discount_included=False,
            source_terms={**terms, "retail_only": True},
            adl_valuation=verdict["valuation"],
        ),
        note,
        units,
    )


def _check_price_status(offer: dict) -> None:
    if offer.get("price_status") in ("invalid", "missing", "on_request"):
        raise PriceUnavailable(
            "Цена по запросу"
            if offer["price_status"] == "on_request"
            else "В прайсе отсутствует корректная числовая цена"
        )


def price_offer(
    row: dict, offer: dict, rules: list, context: dict, supplier_extra: Decimal = ZERO
) -> dict:
    if offer.get("vi_unconfirmed") and not (offer.get("technical_match") or {}).get("manual_only"):
        raise PriceUnavailable("Не подтверждено при последнем обновлении")
    if offer.get("refresh_status") == "withdrawn":
        raise PriceUnavailable("Поставщик отозвал тариф. Актуальной цены нет")
    if (offer.get("source_details") or {}).get("profile") == "valtec_public":
        raise PriceUnavailable(valtec.LIMITATION)
    if (offer.get("source_terms") or {}).get("metallservis"):
        rules = []
        detail = offer.get("source_details") or {}
        if detail.get("metallservis") and detail.get("params"):
            comparison = metallservis_matching.assess(row, detail)
            if comparison["replacement_blocked"]:
                raise PriceUnavailable(" · ".join(comparison["reasons"]))
            if not (
                comparison["accepted"]
                or (offer.get("technical_match") or {}).get("manual_only")
                or offer.get("metallservis_tariff_id")
            ):
                raise PriceUnavailable("Проверьте исполнение МЕТАЛЛСЕРВИСА вручную")
    if (offer.get("source_terms") or {}).get("cnp"):
        # У CNP нет договорной замены. Без суммы в USD курс не объясняет отказ.
        _check_price_status(offer)
    if (offer.get("source_terms") or {}).get("ridan"):
        terms = offer["source_terms"]
        rules = []
        if terms.get("price_kind") in {"blocked", "conflict"}:
            raise PriceUnavailable(terms.get("warning") or "Цена Ридан требует уточнения")
        _check_price_status(offer)
        if fx_rates.rule(offer) == "unspecified":
            raise PriceUnavailable("Ридан не подтвердил валюту условной единицы и курс пересчёта")
    formula = ""
    offer = fx_rates.for_calculation(offer, context)
    terms = offer.get("source_terms") or {}
    preview = terms.get("valuation")
    if preview and preview.get("error") and not rules:
        raise PriceUnavailable(terms["assessment"])
    if terms.get("currency_assumption"):
        raise PriceUnavailable(terms["currency_assumption"])
    if terms.get("unconfirmed_client_prices"):
        raise PriceUnavailable("Розница и акция для клиента не подтверждены как закупочная цена")
    adl_units = None
    if (offer.get("source_terms") or {}).get("adl"):
        day = (
            offer.get("adl_day")
            or context.get("date")
            or datetime.now(ZoneInfo("Europe/Moscow")).date()
        )
        context = {**context, "date": day}
        offer, formula, adl_units = _adl_offer(row, offer, day)
        rules = []
    if not applies(offer, context, context["date"]):
        raise PriceUnavailable(
            "Предложение не действует для даты, организации, проекта или договора"
        )
    if not offer.get("currency"):
        raise PriceUnavailable("Валюта цены не подтверждена")
    if preview and preview.get("error") and rules:
        rules = [
            r
            for r in rules
            if r.get("currency") == context["comparison_currency"]
            and r["discount_type"] == "fixed_price"
        ]
        if not rules:
            raise PriceUnavailable(terms["assessment"])
        offer = dict(offer, currency=context["comparison_currency"], price_status="missing")
    if offer["currency"] != context["comparison_currency"]:
        raise PriceUnavailable(
            f"Валюта {offer['currency']} отличается от валюты расчёта {context['comparison_currency']}"
        )
    check = offer.get("technical_match") or {}
    newinex_retail = terms.get("newinex") and terms.get("retail_only")
    if newinex_retail:
        _check_price_status(offer)
        if check.get("pricing_eligibility") != "reference_only":
            raise PriceUnavailable("РРЦ NEWINEX доступна только как ориентир")
        rules = []
    if terms.get("ldrf"):
        # Не заменяем снятый тариф договорной ценой или дополнительной скидкой.
        rules = []
        formula = ldrf_pricing.LABELS.get(terms.get("selected"), "")
    if terms.get("fiztech") or terms.get("cnp"):
        rules = []
    if "thermo_query" in check and not (offer.get("source_terms") or {}).get("thermo"):
        raise PriceUnavailable("Не найдена действующая матрица термометров ФИЗТЕХ")
    if thermo := (offer.get("source_terms") or {}).get("thermo"):
        # Повторный расчёт также проверяет сноски действующей версии прайса.
        query = check.get("thermo_query") or requested_row(row)
        if not query:
            raise PriceUnavailable("Не подтверждено исполнение термометра ФИЗТЕХ")
        verdict = evaluate(query, thermo)
        if verdict.conflict or verdict.blocked:
            raise PriceUnavailable(verdict.conflict or verdict.blocked)
        if verdict.unknown and check.get("match_status", "exact") == "exact":
            raise PriceUnavailable("Требуется заново проверить исполнение ФИЗТЕХ")
        if amount := number(offer.get("retail_price")):
            formula = verdict.formula(amount)
            # Розничная цена и её представление «без НДС» относятся к одной ячейке матрицы.
            amount += sum(verdict.additions.values())
            offer = dict(
                offer,
                retail_price=amount,
                price_without_vat=amount,
                purchase_price_field="retail_price",
            )
        rules = []
    try:
        if not terms.get("metallservis"):
            _check_price_status(offer)
        base, retail, kind, from_quote = source_tariffs(offer, context)
    except PriceUnavailable as exc:
        units, applied = standalone_contract(row, offer, rules, context, supplier_extra, str(exc))
        retail, from_quote, discount_base_total = None, False, applied.total
    else:
        if terms.get("ridan"):
            if not base.comparable:
                raise PriceUnavailable(base.warning or "Не подтверждена налоговая база Ридан")
            if check.get("pricing_eligibility") != "reference_only":
                raise PriceUnavailable("Розничная цена Ридан доступна только как ориентир")
        if terms.get("cnp"):
            if terms.get("unconfirmed_price_unit"):
                raise PriceUnavailable(
                    "Поставщик не подтвердил единицу и базу цены. Пересчёт недоступен"
                )
            if check.get("pricing_eligibility") != "reference_only":
                raise PriceUnavailable("Розничная цена CNP доступна только как ориентир")
        quantity_offer = offer
        if offer.get("source_kind") == "openapi" and not from_quote:
            # Для XML берём единицу из собственного предложения. Единица сторонней котировки может отличаться.
            quantity_offer = {
                **offer,
                "price_unit": None,
                "price_quantity": None,
                "available_quantity": None,
            }
        try:
            units = adl_units or order_units(
                row, quantity_offer, catalog_unit=quantity_offer is not offer
            )
        except PriceUnavailable as error:
            if terms.get("ldrf"):
                raise PriceUnavailable(f"{formula}. {error}") from error
            raise
        if (
            terms.get("ldrf")
            and kind == "catalog"
            and check.get("pricing_eligibility") != "reference_only"
        ):
            raise PriceUnavailable(f"{formula}. Закупочные условия ЛД не подтверждены")
        discount_base_total = units.cost(base.amount)
        applied = apply_agreement(base, kind, units, offer, rules, context, supplier_extra)
    base, kind, total = applied.tariff, applied.kind, applied.total
    valuation = fx_rates.selected(offer.get("source_terms") or {}, base.field)
    if valuation:
        if valuation.get("error") or valuation["day"] != context["date"].isoformat():
            raise PriceUnavailable("Нет подтверждённого курса ЦБ на дату оценки")
        formula = valuation.get("assessment") or offer["source_terms"]["assessment"]
    if context["tax_comparison_mode"] != "estimate" and not base.comparable:
        raise PriceUnavailable(base.warning or "Не подтверждена требуемая налоговая база")
    contract = total / units.quantity if kind == "contract" else None
    warnings = [base.warning] if base.warning else []
    if formula:
        warnings.append(formula)
    retail_estimate = bool(
        kind == "retail" and (offer.get("source_terms") or {}).get("retail_only")
    )
    if retail_estimate:
        warnings.append("Использована розничная цена. Закупочные условия не подтверждены.")
    estimated = (
        bool(valuation)
        or not base.comparable
        or kind in ("catalog", "wholesale")
        or applied.discount_unknown
        or retail_estimate
    )
    if kind in ("catalog", "wholesale"):
        warnings.append("Ориентировочная стоимость по прайсу поставщика.")
    if applied.warning:
        warnings.append(applied.warning)
    if applied.discount_unknown:
        warnings.append(
            "Применимость дополнительной скидки не подтверждена. Для оценки применено 0%."
        )
    seen = applied.agreement_date or (
        offer.get("quote_seen")
        if from_quote
        else (offer.get("price_date") or offer.get("catalog_seen") or offer.get("created_at"))
    )
    if not isinstance(seen, date):
        raise PriceUnavailable("Дата источника выбранной цены неизвестна")
    day = seen.date() if isinstance(seen, datetime) else seen
    undated = (
        offer.get("undated_price") or (valuation and not valuation.get("price_date"))
    ) and not (applied.agreement_date or from_quote)
    err = context.get("quote_errors", {}).get(str(offer["offer_id"]))
    if offer.get("vi_unconfirmed"):
        err = "Не подтверждено при последнем обновлении"
        warnings.append(err)
    if err:
        estimated = True
        suffix = "" if undated else f" от {day.isoformat()}"
        warnings.append(f"Обновить не удалось. Использована сохранённая цена{suffix}.")
    result = dict(
        supplier_id=str(offer["supplier_id"]),
        supplier_name=offer["supplier_name"],
        offer_id=str(offer["offer_id"]),
        offer_version_id=str(offer["offer_version_id"]),
        contract_price=unit_amount(contract),
        retail_price=unit_amount(retail.amount * units.price_factor) if retail else None,
        discount_percent=display(applied.percent.quantize(Decimal("1e-10"))),
        purchase_price=unit_amount(total / units.quantity),
        total=str(money(total)),
        currency=offer["currency"],
        price_date=None if undated else day.isoformat(),
        last_checked_at=str(
            (offer.get("quote_seen") if from_quote else offer.get("catalog_seen")) or ""
        )
        or None,
        refresh_status=offer.get("refresh_status"),
        price_type=kind,
        source_field=base.field,
        source_type="agreement"
        if base.field == "contract_price"
        else "openapi_products"
        if from_quote
        else offer.get("source_type") or "price_list",
        is_estimated=estimated,
        vat_basis=base.basis,
        source_vat_mode=base.source_mode,
        vat_rate=display(base.rate) if base.rate is not None else None,
        vat_comparable=base.comparable,
        retail_vat_basis=retail.basis if retail else None,
        retail_vat_rate=display(retail.rate) if retail and retail.rate is not None else None,
        supplier_unit=units.label,
        supplier_quantity=display(units.quantity),
        pack_size=display(units.pack) if units.pack is not None else None,
        actual_quantity=display(units.actual),
        excess_quantity=display(units.surplus),
        quantity_note=units.note,
        unit_changed=units.converted,
        warnings=warnings,
        discount_rule_ids=list(applied.rule_ids),
        discount_base_total=display(discount_base_total),
        source_url=None if base.field == "contract_price" else offer.get("product_url"),
        source_description=(
            ("Соглашение, правило " + ", ".join(applied.rule_ids))
            if base.field == "contract_price"
            else "Котировка OpenAPI"
            if from_quote
            else "Цена по прайсу"
        )
        + " — "
        + offer["supplier_name"],
    )
    if terms.get("cnp"):
        mark_cnp_reference(result, offer["supplier_name"])
    if newinex_retail:
        result.update(
            order_allowed=False,
            discount_percent=None,
            source_description=f"РРЦ · ориентир — {offer['supplier_name']}",
        )
    if terms.get("metallservis"):
        metallservis_pricing.describe(result, offer, base.amount)
    if terms.get("ridan"):
        mark_ridan_reference(result, offer)
    if terms.get("ldrf"):
        result.update(
            discount_percent=None,
            source_description=f"{formula} — {offer['supplier_name']}",
            price_date=offer["price_date"].isoformat() if offer.get("price_date") else None,
        )
    if valuation:
        result.update(valuation=valuation, order_allowed=False)
    if offer.get("adl_valuation"):
        result["valuation"] = offer["adl_valuation"]
    if err:
        result["quote_warning"] = err
    assessment = offer.get("technical_match") or {}
    result["relation"] = assessment.get("relation", "same")
    result["differences"] = assessment.get("differences", [])
    pieces = unit(row["unit"]) == "м" and re.search(
        r"\b(?:кабель|провод)\b", row.get("name", ""), re.I
    )
    split = bool(pieces and units.pack and units.quantity > 1)
    if (
        pieces
        and re.search(
            r"одним отрезком|без разрыва|непрерывн|цельн\w* отрез",
            row.get("name", "") + " " + (row.get("note") or ""),
            re.I,
        )
        and (split or not units.pack)
    ):
        raise PriceUnavailable("Не подтверждена требуемая непрерывная длина")
    if split:
        result["split_delivery"] = True
        warnings.append(
            f"Партия — {display(units.quantity)} отрезков по {display(units.pack)} м. Уточните допустимость раскроя."
        )
    result["match_status"] = assessment.get("match_status", "exact")
    result["unconfirmed_characteristics"] = assessment.get("unconfirmed_characteristics", [])
    result["estimation_reasons"] = [
        name
        for name, applies_here in (
            ("split_delivery", split),
            ("unknown_vat", not base.comparable),
            ("payment_rate", bool(valuation and valuation.get("rule") in {"payment", "madas"})),
            ("cbr_estimate", bool(valuation and valuation.get("rule") not in {"payment", "madas"})),
            ("retail_only", retail_estimate),
            ("unknown_discount", applied.discount_unknown),
            ("catalog_tariff", kind in ("catalog", "wholesale")),
            ("saved_quote", bool(err)),
            ("incomplete_product_match", result["match_status"] == "preliminary"),
        )
        if applies_here
    ]
    if note := assessment.get("technical_comment"):
        result["warnings"].append(note)
    result["is_estimated"] = bool(result["estimation_reasons"])
    return result


def group(offer):
    return (
        str(offer["supplier_id"]),
        offer.get("currency"),
        offer.get("payment_terms"),
        offer.get("delivery_terms"),
        offer.get("contract_guid"),
    )


def choose_price(row, offers, rules, context, *, reasons=None, extras=None):
    choices = []
    exact_unpriced = []
    with localcontext() as precision:
        precision.prec = 64
        for o in offers:
            try:
                value = price_offer(
                    row,
                    o,
                    rules.get(o["supplier_id"], []),
                    context,
                    (extras or {}).get(group(o), ZERO),
                )
            except PriceUnavailable as exc:
                if (o.get("technical_match") or {}).get("match_status", "exact") == "exact":
                    exact_unpriced.append({"offer_id": str(o["offer_id"]), "reason": str(exc)})
                if reasons is not None:
                    msg = f"{o['supplier_name']} — {exc}"
                    if msg not in reasons:
                        reasons.append(msg)
                continue
            choices.append(value)
    if not choices:
        return None

    def evidence_rank(value):
        return value["match_status"] != "exact", len(value["unconfirmed_characteristics"])

    rank = min(map(evidence_rank, choices))
    choices = [c for c in choices if evidence_rank(c) == rank]
    if rank[0] and exact_unpriced:
        for c in choices:
            c["unpriced_exact_offers"] = exact_unpriced
            c["warnings"].append(
                "Цена точного предложения неприменима: "
                + "; ".join(dict.fromkeys(o["reason"] for o in exact_unpriced))
            )
    return best_price(choices)


def best_price(choices: list[dict]) -> dict:
    """Ранжирует один уровень технической достоверности по общей базе НДС и стоимости партии."""
    comparable = [c for c in choices if c["vat_comparable"]]
    if comparable:
        return min(
            comparable,
            key=lambda x: (
                Decimal(x["total"]),
                Decimal(x["excess_quantity"]),
                x["unit_changed"],
                x["is_estimated"],
                x["offer_id"],
            ),
        )

    # При неизвестном налоге разные основания нельзя сортировать по номинальной сумме.
    def basis(value):
        return (
            value.get("seller_domain") or value["supplier_id"],
            value["source_type"],
            value["source_field"],
            value["source_vat_mode"],
            value["vat_rate"],
            value["price_type"],
        )

    same_basis = len({basis(c) for c in choices}) == 1
    if len(choices) > 1 and not same_basis:
        for c in choices:
            c["warnings"].append(
                "Налоговая база альтернатив не подтверждена, суммы разных предложений несопоставимы."
            )
    winner = min(
        choices,
        key=lambda x: (
            x["price_type"] != "contract",
            x["source_vat_mode"] == "unknown",
            Decimal(x["total"]) if same_basis else ZERO,
            Decimal(x["excess_quantity"]),
            x["unit_changed"],
            x["offer_id"],
        ),
    )
    # Сохранённые тарифы XML не должны лишать нас сравнения уже известных котировок
    # одного поставщика. Сам приоритет основания, НДС и технический допуск сохраняются.
    if not same_basis and winner["source_type"] == "openapi_products":
        peers = [c for c in choices if basis(c) == basis(winner)]
        return min(
            peers,
            key=lambda x: (
                Decimal(x["total"]),
                Decimal(x["excess_quantity"]),
                x["unit_changed"],
                x["offer_id"],
            ),
        )
    return winner


def specification_costs(rows, matches, offers, rules, context):
    """Проверяет пороги суммы по реальной закупке каждой строки, без укрупнения упаковок."""
    lines = [
        (str(r["row_id"]), r, offers.get(matches[str(r["row_id"])][0], []))
        for r in rows
        if str(r["row_id"]) in matches
    ]
    aggregate = any(
        r.get("amount_basis") == "supplier_total" and r.get("min_amount")
        for supplier_rules in rules.values()
        for r in supplier_rules
    )
    guaranteed = defaultdict(Decimal)
    minimum = {}
    if aggregate:
        # Покупки, которые попадут к этому поставщику при любом сопоставимом выборе.
        for key, row, options in lines:
            bases = defaultdict(list)
            for o in options:
                value = choose_price(row, [o], {}, context)
                if value and value["vat_comparable"]:
                    bases[group(o)].append(Decimal(value["discount_base_total"]))
            if len(bases) == 1:
                g, amounts = next(iter(bases.items()))
                minimum[key] = g, min(amounts)
                guaranteed[g] += minimum[key][1]
    costs = {}
    allocations = {}
    actual = defaultdict(Decimal)
    for key, row, options in lines:
        extras = guaranteed
        if key in minimum:
            g, amount = minimum[key]
            extras = {**guaranteed, g: guaranteed[g] - amount}
        reasons = []
        best = choose_price(row, options, rules, context, reasons=reasons, extras=extras)
        costs[key] = (
            best,
            "; ".join(reasons) or "Нет действующих предложений поставщиков по товару",
        )
        if aggregate and best and best["vat_comparable"]:
            chosen = next(o for o in options if str(o["offer_id"]) == best["offer_id"])
            amount = Decimal(best["discount_base_total"])
            allocations[key] = chosen, amount
            actual[group(chosen)] += amount
    # Для зафиксированного распределения доступны пороги фактической суммы поставщика.
    for key, row, _ in lines:
        if key in allocations:
            chosen, amount = allocations[key]
            g = group(chosen)
            reasons = []
            best = choose_price(
                row, [chosen], rules, context, reasons=reasons, extras={g: actual[g] - amount}
            )
            previous, _ = costs[key]
            if best and previous and "unpriced_exact_offers" in previous:
                best["unpriced_exact_offers"] = previous["unpriced_exact_offers"]
                best["warnings"] = list(dict.fromkeys(best["warnings"] + previous["warnings"]))
            costs[key] = (best, "; ".join(reasons))
    return costs
