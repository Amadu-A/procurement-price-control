# app/domain/specification_recalculation.py
"""Повторная проверка заданных партий по текущим версиям цен без повторного подбора товаров."""

from collections import defaultdict
from decimal import Decimal

from app.domain.specification_online import websites
from app.domain.specification_prices import choose_price, group, specification_costs
from app.domain.specification_review import (
    EMPTY,
    MANUAL,
    MANUAL_REFERENCE,
    InvalidSelection,
    choice,
    cleared,
    current,
)
from app.domain.specification_variants import _REFERENCE, _tariff, technical_key, threshold_key

TERMS = (
    "offer_version_id",
    "purchase_price",
    "raw_price",
    "raw_unit",
    "currency",
    "total",
    "discount_percent",
    "price_date",
    "vat_basis",
    "vat_rate",
    "retail_price",
    "contract_price",
    "supplier_unit",
    "supplier_quantity",
    "excess_quantity",
    "source_type",
    "price_type",
    "source_field",
    "discount_rule_ids",
    "source_vat_mode",
    "pack_size",
    "actual_quantity",
    "is_estimated",
)


def propose(rows: list[dict], state: dict, request: dict) -> tuple[dict, set[str]]:
    """Создаёт кандидат на новую ревизию. Никакие поля цены из HTTP сюда не попадают."""
    draft = dict(state, updates=state["updates"].copy(), quotes=state.get("quotes", {}).copy())
    if request["action"] == "approve":
        return draft, set()
    key = request["row_id"]
    row = next((r for r in rows if r["row_id"] == key), None)
    if row is None:
        raise InvalidSelection("Исходная позиция не найдена")
    old = current(row, state)["price"]
    draft["sides"] = state.get("sides", {}).copy()
    match request["action"]:
        case "reset":
            draft["updates"].pop(key, None)
            draft["sides"].pop(key, None)
        case "clear":
            draft["updates"][key] = {"source": "cleared", "price": cleared(row)}
        case "select":
            selected = next(
                (
                    v
                    for v in websites(row, state)
                    if v["offer_id"] == request["offer_id"] and v["selectable"]
                ),
                None,
            )
            side = "web" if selected else "local"
            selected = selected or choice(row, request["offer_id"])
            decision = selected.get("tariff_decision") or {}
            rate_id = request.get("tariff_id")
            if decision.get("provider") == "metallservis" and decision.get("manual"):
                if not any(r["id"] == rate_id and r["total"] for r in selected["tariff_options"]):
                    raise InvalidSelection("Выберите доступную цену МЕТАЛЛСЕРВИСА в этой строке")
                selected = dict(selected, tariff_decision=dict(decision, tariff_id=rate_id))
            elif rate_id:
                raise InvalidSelection("Предложение не предусматривает выбор тарифа")
            draft["sides"][key] = {**draft["sides"].get(key, {}), side: selected["offer_id"]}
            draft["updates"][key] = {"source": "manual", "price": selected}
        case _:
            raise InvalidSelection("Неизвестная операция")
    new = current(row, draft)["price"]
    return draft, {p["supplier_id"] for p in (old, new) if p.get("supplier_id")}


def threshold_suppliers(rules: dict) -> set[str]:
    return {
        str(s)
        for s, rs in rules.items()
        if any(r.get("amount_basis") == "supplier_total" and r.get("min_amount") for r in rs)
    }


def targets(
    rows: list[dict], state: dict, suppliers: set[str], request: dict, rules: dict | None
) -> set[str]:
    """Читаем изменённую строку и зависимые группы, при утверждении все выбранные товары."""
    threshold = threshold_suppliers(rules or {})
    ids = set()
    for row in rows:
        p = current(row, state)["price"]
        if (
            p.get("source_type") != "web"
            and p["offer_id"]
            and (
                request["action"] == "approve"
                or row["row_id"] == request["row_id"]
                or (p["supplier_id"] in suppliers and p["discount_rule_ids"])
            )
        ):
            ids.add(p["product_id"])
        ids.update(v["product_id"] for v in row["choices"] if v["supplier_id"] in threshold)
    return ids


def validate(row: dict, checked: dict, offer: dict | None) -> None:
    """Новый тариф можно согласовать для того же товара, изменение изделия требует нового поиска."""
    if (
        not offer
        or offer.get("refresh_status") == "withdrawn"
        or str(offer["product_id"]) != checked["product_id"]
        or str(offer["supplier_id"]) != checked["supplier_id"]
    ):
        error = "товар больше не доступен. Выберите другой вариант или оставьте без цены"
    elif technical_key(offer) != checked["technical_key"]:
        error = "изменились сведения о товаре. Повторите подбор или снимите цену"
    else:
        return
    raise InvalidSelection(f"Строка {row['excel_row']} — {error}")


def materialize(row: dict, checked: dict, offer: dict, result: dict, source: str) -> dict:
    """Полностью заменяет тариф и реквизиты выбранного товара, не снимая ограничений заказа."""
    automatic = row["automatic"]
    manual = bool(
        checked.get("manual_only") or result.get("quote_warning") or not result.get("total")
    )
    reference = manual or checked["pricing_eligibility"] == "reference_only"
    issues = automatic["mapper_conflicts"]
    warnings = list(result["warnings"])
    if reference:
        result = dict(
            result,
            is_estimated=True,
            estimation_reasons=[*result["estimation_reasons"], "reference_only"],
        )
        warnings = [_REFERENCE, *checked["reasons"], *warnings]
    warnings.extend(issues)
    if source == "manual":
        warnings.insert(0, MANUAL_REFERENCE if manual else MANUAL)
    if result["unconfirmed_characteristics"] and not reference:
        warnings.extend(checked["reasons"])
    allowed = (
        checked["match_status"] == "exact"
        and not result["unconfirmed_characteristics"]
        and not checked.get("source_conflicts")
        and not reference
        and not issues
        and not result["is_estimated"]
    )
    return {
        **EMPTY,
        **result,
        "product_id": checked["product_id"],
        "product_name": (
            offer.get("original_name")
            if manual
            or (offer.get("source_details") or {}).get("profile") in {"newinex_xlsx", "kipa_xlsx"}
            else None
        )
        or offer.get("card_name")
        or offer.get("original_name"),
        "product_article": offer.get("supplier_article"),
        "product_mpn": offer.get("mpn_raw") or offer.get("card_mpn"),
        "product_card_url": checked["product_card_url"],
        "supplier_sku": offer.get("sku"),
        "status": "reference" if reference else "matched",
        "match_method": automatic.get("match_method") or "name",
        "similarity_score": automatic.get("similarity_score")
        if automatic["product_id"] == checked["product_id"]
        else None,
        "mapper_conflicts": issues,
        "pricing_eligibility": "reference_only" if reference else checked["pricing_eligibility"],
        "source_id": str(offer.get("source_id") or checked.get("source_id") or ""),
        "refresh_key": offer.get("refresh_key", checked.get("refresh_key")),
        "refresh_status": offer.get("refresh_status", checked.get("refresh_status")),
        "checked_at": offer.get("checked_at", checked.get("checked_at")),
        **(
            dict(
                manual_reference=source == "manual",
                original_status=checked.get("original_status", checked["match_status"]),
                original_eligibility=checked.get(
                    "original_eligibility", checked["pricing_eligibility"]
                ),
                original_offer_version_id=checked["offer_version_id"],
                reasons=checked["reasons"],
                conflicts=checked.get("conflicts", []),
                match_status="conflict" if checked.get("conflicts") else "insufficient",
            )
            if manual
            else {}
        ),
        "requires_confirmation": not allowed,
        "order_allowed": allowed,
        "warnings": list(dict.fromkeys(warnings)),
        "reason": result.get("calculation_error")
        or (checked["reasons"][0] if reference and checked["reasons"] else None),
    }


def differences(old: dict, new: dict) -> dict:
    """Сравнивает существенные условия с последним показанным тарифом."""
    return {k: [old.get(k), new.get(k)] for k in TERMS if k in old and old.get(k) != new.get(k)}


def recalculate(
    rows: list[dict],
    state: dict,
    draft: dict,
    request: dict,
    offers: dict,
    rules: dict,
    context: dict,
) -> tuple[set[str], list[dict]]:
    """Пересчитывает выбранные товары и зависимые скидки, оставляя ориентиры вне порогов."""
    key = request.get("row_id")
    approval = request["action"] == "approve"
    changed = {key} if key is not None else set()
    current_offers = {str(o["offer_id"]): o for group_rows in offers.values() for o in group_rows}
    thresholds = threshold_suppliers(rules)
    regular, references, selected = {}, {}, {}
    for row in rows:
        k = row["row_id"]
        p = current(row, draft)["price"]
        if not p["offer_id"] or p.get("source_type") == "web":
            continue
        if (
            not approval
            and key != k
            and p["supplier_id"] not in thresholds
            and not (
                p["discount_rule_ids"]
                and p["offer_id"] in current_offers
                and p["supplier_id"] in context.get("edited_suppliers", {p["supplier_id"]})
            )
        ):
            continue
        checked = choice(row, p["offer_id"])
        original = current_offers.get(p["offer_id"])
        validate(row, checked, original)
        offer = original | {"technical_match": checked}
        decision = checked.get("tariff_decision") or {}
        if decision.get("provider") == "metallservis" and decision.get("manual"):
            rate_id = (p.get("tariff_decision") or {}).get("tariff_id")
            if not rate_id or str(offer["offer_version_id"]) != checked["offer_version_id"]:
                raise InvalidSelection(
                    "Тариф МЕТАЛЛСЕРВИСА требует нового выбора. Повторите подбор"
                )
            offer["metallservis_tariff_id"] = rate_id
        selected[k] = (row, checked, offer)
        bucket = (
            references
            if (
                checked.get("manual_only")
                or checked["pricing_eligibility"] == "reference_only"
                or p["offer_id"] in context.get("quote_errors", {})
            )
            else regular
        )
        bucket[k] = [offer]

    costs = specification_costs(
        [selected[k][0] for k in regular], {k: [k] for k in regular}, regular, rules, context
    )
    for k, options in references.items():
        reasons = []
        value = choose_price(selected[k][0], options, rules, context, reasons=reasons)
        costs[k] = value, " ".join(reasons)
    deltas = []
    for k, (row, checked, offer) in selected.items():
        result, reason = costs[k]
        rate_id = offer.get("metallservis_tariff_id")
        if rate_id:
            if not result:
                raise InvalidSelection(reason or "Выбранный тариф больше недоступен")
            result["tariff_options"] = checked["tariff_options"]
            result["calculation_error"] = None
            checked = dict(
                checked,
                reasons=[r for r in checked["reasons"] if r != checked.get("calculation_error")],
            )
        tariff = _tariff(offer, context, result)
        if result:
            result = dict(
                result, raw_price=tariff.get("purchase_price"), raw_unit=tariff.get("supplier_unit")
            )
        else:
            result = dict(
                offer_id=checked["offer_id"],
                supplier_id=checked["supplier_id"],
                offer_version_id=str(offer["offer_version_id"]),
                supplier_name=offer["supplier_name"],
                supplier_unit=tariff.get("supplier_unit"),
                raw_price=tariff.get("purchase_price"),
                raw_unit=tariff.get("supplier_unit"),
                currency=tariff.get("currency"),
                price_date=tariff.get("price_date"),
                source_type=tariff.get("source_type", "price_list"),
                source_description=offer["supplier_name"],
                source_url=offer.get("product_url"),
                calculation_error=reason or "Нет подтверждённой цены партии",
                warnings=[reason] if reason else [],
                estimation_reasons=[],
                unconfirmed_characteristics=checked.get("unconfirmed_characteristics", []),
                discount_rule_ids=[],
                unit_changed=False,
                quote_warning=context.get("quote_errors", {}).get(checked["offer_id"]),
            )
        entry = current(row, draft)
        source = entry["source"]
        new = materialize(row, checked, offer, result, source)
        previous = current(row, state)["price"]
        # При переключении сравниваем с показанным тарифом нового варианта.
        old = (
            previous
            if previous["offer_id"] == checked["offer_id"]
            else (checked | state.get("quotes", {}).get(k, {}).get(checked["offer_id"], {}))
        )
        delta = differences(old, new)
        if rate_id and request["action"] == "select" and k == key:
            preview = next(r for r in checked["tariff_options"] if r["id"] == rate_id)
            delta = differences({"total": preview["total"]}, new)
        if (
            not approval
            and checked["supplier_id"] in thresholds
            and checked.get("threshold_key") == threshold_key(offer, rules)
            and "offer_version_id" not in delta
        ):
            # Пересечение порога из-за самого выбора ожидаемо и сразу видно в обновлённых строках.
            delta = {
                f: v
                for f, v in delta.items()
                if f
                not in {
                    "price_type",
                    "source_type",
                    "source_field",
                    "discount_rule_ids",
                    "discount_percent",
                    "purchase_price",
                    "total",
                    "contract_price",
                    "is_estimated",
                    "price_date",
                }
            }
        if request["action"] == "select" and k == key and checked.get("conflicts"):
            delta["budget_conflict"] = [row["name"], " · ".join(checked["conflicts"])]
        if new.get("quote_warning") and (approval or k == key):
            delta["saved_price"] = ["Обновить не удалось", new["price_date"] or "Цена отсутствует"]
        if delta:
            deltas.append({"row_id": k, "excel_row": row["excel_row"], "fields": delta})
        active = entry["price"]
        if (
            active is not checked
            and not (k == key and rate_id and request["action"] == "select")
            and not differences(active, new)
            and all(
                active.get(f) == new.get(f)
                for f in (
                    "quote_warning",
                    "refresh_key",
                    "checked_at",
                    "calculation_error",
                    "status",
                )
            )
        ):
            continue
        # После согласования новой версии её тариф остаётся в меню и после clear.
        quote = {
            field: new.get(field)
            for field in (
                *TERMS,
                "quantity_note",
                "calculation_error",
                "warnings",
                "source_url",
                "source_description",
                "refresh_status",
                "checked_at",
                "quote_warning",
                "unit_changed",
                "order_allowed",
                "requires_confirmation",
            )
        }
        if not rate_id:
            draft["quotes"][k] = {**draft["quotes"].get(k, {}), checked["offer_id"]: quote}
        draft["updates"][k] = dict(price=new, source=source)
        changed.add(k)
    if thresholds and not approval:
        changed.update(reprice_options(rows, draft, thresholds, current_offers, rules, context))
    return changed, deltas


def reprice_options(
    rows: list[dict], state: dict, suppliers: set[str], offers: dict, rules: dict, context: dict
) -> set[str]:
    """Считает альтернативу с учётом других выбранных строк, исключая её собственный вклад."""
    bases = defaultdict(Decimal)
    contributions = {}
    changed = set()
    for row in rows:
        p = current(row, state)["price"]
        offer = offers.get(p["offer_id"])
        if offer and p["status"] == "matched" and p["vat_comparable"]:
            amount = Decimal(p["discount_base_total"])
            bases[group(offer)] += amount
            contributions[row["row_id"], group(offer)] = amount
    for row in rows:
        key = row["row_id"]
        updates = state["quotes"].get(key, {}).copy()
        for v in row["choices"]:
            offer = offers.get(v["offer_id"])
            if (
                not offer
                or v["supplier_id"] not in suppliers
                or v.get("manual_only")
                or v["pricing_eligibility"] == "reference_only"
                or v["offer_version_id"] != str(offer["offer_version_id"])
            ):
                continue
            g = group(offer)
            value = choose_price(
                row,
                [offer | {"technical_match": v}],
                rules,
                context,
                extras={g: bases[g] - contributions.get((key, g), Decimal(0))},
            )
            if value:
                quote = {k: value[k] for k in (*TERMS, "quantity_note", "warnings") if k in value}
                quote.update(raw_price=v.get("raw_price"), raw_unit=v.get("raw_unit"))
                if differences(v | updates.get(v["offer_id"], {}), quote):
                    updates[v["offer_id"]] = quote
                    changed.add(key)
        if updates:
            state["quotes"][key] = updates
    return changed
