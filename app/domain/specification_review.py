# app/domain/specification_review.py
"""Версии расчёта одной спецификации. Строку определяет порядок в исходнике, а не индекс Mapper."""

from decimal import Decimal

from app.domain.specification_offers import candidate as public_offer
from app.domain.specification_offers import links, quantities
from app.domain.specification_online import (
    display_job,
    sides,
    suggested,
    visible_local_offer,
    visible_web_offer,
    websites,
)
from app.domain.specification_quantities import number, unit
from app.domain.specification_variants import menu_order

EMPTY = dict.fromkeys(
    (
        "product_id",
        "product_name",
        "product_article",
        "product_mpn",
        "product_card_url",
        "supplier_id",
        "supplier_name",
        "offer_id",
        "offer_version_id",
        "contract_price",
        "retail_price",
        "discount_percent",
        "discount_base_total",
        "purchase_price",
        "total",
        "currency",
        "price_date",
        "price_type",
        "source_url",
        "source_description",
        "similarity_score",
        "match_method",
        "supplier_unit",
        "supplier_quantity",
        "pack_size",
        "actual_quantity",
        "excess_quantity",
        "quantity_note",
        "source_field",
        "source_type",
        "vat_basis",
        "vat_rate",
        "source_vat_mode",
        "retail_vat_basis",
        "retail_vat_rate",
        "vat_comparable",
    )
)

MANUAL = "Предложение выбрано вручную для расчёта спецификации."
CLEARED = "Пользователь оставил позицию без цены."
MANUAL_REFERENCE = "Выбрано вручную · ориентир"
MENU_FIELDS = (
    "contract_price",
    "retail_price",
    "discount_percent",
    "retail_vat_basis",
    "tariff_options",
    "tariff_decision",
    "conditional_total",
    "manual_only",
    "original_status",
    "original_eligibility",
    "conflicts",
    "missing_details",
    "manual_reference",
    "calculation_error",
    "raw_price",
    "raw_unit",
    "quote_warning",
    "refresh_status",
    "checked_at",
    "source",
    "source_kind",
    "source_id",
    "unconfirmed_characteristics",
    "technical_comment",
    "relation",
    "differences",
    "source_url",
    "product_card_url",
    "vat_basis",
    "vat_comparable",
    "split_delivery",
    "unit_changed",
    "actual_quantity",
    "source_conflicts",
    "conflicting_characteristics",
    "offer_id",
    "offer_version_id",
    "product_id",
    "product_name",
    "product_article",
    "product_mpn",
    "product_model",
    "supplier_id",
    "source_type",
    "vat_rate",
    "price_type",
    "supplier_name",
    "supplier_sku",
    "purchase_price",
    "currency",
    "total",
    "supplier_unit",
    "supplier_quantity",
    "quantity_note",
    "pack_size",
    "excess_quantity",
    "price_date",
    "match_status",
    "pricing_eligibility",
    "requires_confirmation",
    "order_allowed",
    "is_estimated",
    "warnings",
    "valuation",
    "reasons",
    "source_description",
)


class InvalidSelection(ValueError):
    """Запрошенное решение не разрешено данными этого задания."""


def local_menu(variants: list[dict], selected: str | None) -> list[dict]:
    """Дополняет коммерческий отбор только уже проверенными кандидатами в порядке релевантности."""
    variants = [
        v
        for v in variants
        if v.get("refresh_status") != "withdrawn"
        and not v.get("replacement_blocked")
        and v.get("offer_id")
        and v.get("offer_version_id")
    ]
    ranked = menu_order(variants, selected)
    # Не скрываем точное изделие без применимого тарифа за тремя ориентирами.
    unpriced = [
        v
        for v in variants
        if not v.get("selectable")
        and v.get("match_status") == "exact"
        and v.get("pricing_eligibility") == "automatic"
        and set(v.get("found_by") or ()) & {"Article", "Caption"}
    ]
    if unpriced and not any(v.get("pricing_eligibility") == "automatic" for v in ranked):
        ranked.insert(1 if selected else 0, unpriced[0])
    result = []
    seen = set()
    for candidate in [*ranked, *variants]:
        oid = candidate.get("offer_id")
        if (
            not oid
            or oid in seen
            or not all(
                candidate.get(k)
                for k in ("technical_key", "product_id", "supplier_id", "offer_version_id")
            )
        ):
            continue
        seen.add(oid)
        v = {
            k: val
            for k, val in candidate.items()
            if k not in ("confirmed_characteristics", "evidence", "evidence_sources")
        }
        if not v.get("selectable"):
            v["reasons"] = v.get("reasons") or []
            conflicts, missing = [], []
            for reason in dict.fromkeys(
                [
                    *(v.get("conflicting_characteristics") or []),
                    *(v.get("source_conflicts") or []),
                    *(v.get("differences") or []),
                ]
            ):
                if any(
                    term in reason.casefold()
                    for term in (
                        "не подтверж",
                        "нет данных",
                        "не указан",
                        "неизвест",
                        "отсутств",
                        "недостаточно",
                    )
                ):
                    missing.append(reason)
                else:
                    conflicts.append(reason)
            if v.get("match_status") == "conflict" and not conflicts and not missing:
                conflicts = (v.get("reasons") or [])[:1] or ["Характеристики не совпадают"]
            v.update(
                manual_only=True,
                original_status=v["match_status"],
                original_eligibility=v["pricing_eligibility"],
                conflicts=conflicts,
                missing_details=missing,
                is_estimated=True,
                order_allowed=False,
                requires_confirmation=True,
            )
            if not v.get("total"):
                v.update(
                    raw_price=v.get("raw_price") or v.get("purchase_price"),
                    raw_unit=v.get("raw_unit") or v.get("supplier_unit"),
                    purchase_price=None,
                    discount_rule_ids=[],
                )
                v["calculation_error"] = (
                    v.get("calculation_error")
                    or " · ".join(v.get("reasons") or [])
                    or "Нет подтверждённой цены партии"
                )
        result.append(v)
        if len(result) == 3:
            break
    return result


def hint(v: dict | None, choices: list[dict]) -> dict | None:
    """Указатель на похожую карточку без доступной для выбора версии тарифа."""
    if not visible_local_offer(v):
        return None
    if v.get("offer_id") and any(x["offer_id"] == v["offer_id"] for x in choices):
        return None
    return dict(
        product_name=v.get("product_name"),
        product_id=v.get("product_id"),
        product_card_url=links(v)["product_card_url"],
        selectable=False,
        reason=v.get("calculation_error")
        or v.get("reason")
        or " · ".join(v.get("reasons") or [])
        or "Нет доступной версии тарифа",
    )


def make_registry(doc: dict, indices: list[int]) -> list[dict]:
    """Фиксирует разрешённые пары товара и тарифа отдельно от тяжёлой диагностики поиска."""
    entries = []
    for i, (item, index) in enumerate(zip(doc["items"], indices, strict=True)):
        src = item.get("source", item)
        price = item["pricing"]
        variants = price["variants"]
        near = price.get("nearest")
        if near and not any(v.get("offer_id") == near.get("offer_id") for v in variants):
            variants = [*variants, near]
        menu = local_menu(variants, price["offer_id"])
        extraction = item.get("characteristic_extraction", {})
        if near is None:
            near = next(
                (
                    v
                    for v in variants
                    if not v.get("selectable")
                    and (
                        v.get("refresh_status") == "withdrawn"
                        or not all(
                            v.get(k)
                            for k in (
                                "technical_key",
                                "offer_id",
                                "offer_version_id",
                                "supplier_id",
                            )
                        )
                    )
                ),
                None,
            )
        if price["total"] and (not menu or menu[0]["offer_id"] != price["offer_id"]):
            raise InvalidSelection("Автоматическое предложение отсутствует в проверенной выдаче")
        entries.append(
            dict(
                row_id=str(i),
                excel_row=index,
                name=src["Caption"],
                quantity=str(src.get("Quantity") or ""),
                unit=str(src.get("Units") or ""),
                facts=item.get("characteristic_extraction", {}).get("evidence", []),
                note=str(src.get("Note") or ""),
                brand=str(src.get("Brand") or ""),
                article=str(src["Article"]) if src.get("Article") is not None else "",
                nearest=hint(near, menu),
                local_error=(
                    extraction.get("status") == "error"
                    or bool(extraction.get("catalog_error"))
                    or (extraction.get("article_decision") or {}).get("kind") == "unavailable"
                ),
                article_note=(
                    item.get("characteristic_extraction", {}).get("article_decision") or {}
                ).get("summary"),
                automatic={k: v for k, v in price.items() if k != "variants"},
                choices=menu,
                menu_version=2,
            )
        )
    return entries


def initial() -> dict:
    """Первый снимок доступен для проверки до утверждения цен."""
    return {"revision": 0, "status": "automatic", "updates": {}}


def current(row: dict, state: dict) -> dict:
    """Читает последнее подтверждённое сервером решение или исходный снимок."""
    return state["updates"].get(
        row["row_id"], {"source": "automatic", "price": suggested(row, state)}
    )


def choice(row: dict, offer_id: str) -> dict:
    """Внешний идентификатор допускается только в пределах меню конкретной строки."""
    for candidate in row["choices"]:
        if candidate["offer_id"] == offer_id and (
            candidate.get("refresh_status") != "withdrawn"
            and (candidate.get("selectable") or candidate.get("manual_only"))
        ):
            return candidate
    raise InvalidSelection("Предложение отсутствует в допустимых вариантах этой строки")


def cleared(row: dict) -> dict:
    """При отказе обнуляет весь набор реквизитов предыдущего тарифа и ссылки."""
    original = row["automatic"]
    return {
        **EMPTY,
        "status": "cleared",
        "reason": CLEARED,
        "match_status": original["match_status"],
        "pricing_eligibility": "excluded",
        "order_allowed": False,
        "requires_confirmation": True,
        "mapper_conflicts": original["mapper_conflicts"],
        "warnings": [],
        "discount_rule_ids": [],
        "unconfirmed_characteristics": [],
        "is_estimated": False,
        "estimation_reasons": [],
        "unit_changed": False,
    }


def display_choice(online: dict, entry: dict, near: dict | None) -> dict:
    """Закрытые списки и книга используют одну пару вариантов из данной ревизии."""
    price = entry["price"]
    local = next(iter(online["choices"]), near)
    if not local and price.get("status") == "no_price" and visible_local_offer(price):
        local = {k: price.get(k) for k in MENU_FIELDS} | dict(
            reason=price.get("reason"), selectable=False
        )
    web = next(iter(online["web_choices"]), None)
    if not web and visible_web_offer(online.get("web_nearest")):
        web = online["web_nearest"]
    if entry["source"] == "cleared":
        local = web = None
    selected = online["selected_source"]
    active = entry["source"] != "automatic" or bool(price.get("total") or price.get("offer_id"))
    if active and selected != "cleared":
        side = selected or ("web" if price.get("source_type") == "web" else "local")
        shown = web if side == "web" else local
        if not shown or any(shown.get(k) != price.get(k) for k in ("offer_id", "offer_version_id")):
            visible = visible_web_offer if side == "web" else visible_local_offer
            shown = {k: price.get(k) for k in MENU_FIELDS} if visible(price) else None
        if side == "web":
            web = shown
        else:
            local = shown
        offer = shown
    else:
        offer = local or web
    return dict(
        display_by_source=dict(local=local, web=web),
        display_offer=offer,
        unconfirmed=bool(offer and not active),
    )


def unconfirmed_amount(offer: dict, currency: str) -> Decimal | None:
    """Только готовый расчёт партии в единицах строки. Сырой тариф никогда не умножаем."""
    decision = offer.get("tariff_decision") or {}
    if decision.get("status") in ("unknown", "ambiguous") or offer.get("currency") != currency:
        return None
    if not number(offer.get("purchase_price")) or not number(offer.get("supplier_quantity")):
        return None
    requested, supplied = unit(offer.get("source_unit")), unit(offer.get("supplier_unit"))
    if not requested or not supplied:
        return None
    if supplied != requested and not (
        number(offer.get("pack_size")) and number(offer.get("actual_quantity"))
    ):
        return None
    return number(offer.get("total"))


def totals(rows: list[dict], state: dict, baseline: dict) -> dict:
    """Суммирует выбранные партии. Разделяет доступные и включённые ориентиры."""
    main = extra = available = pending = Decimal("0.00")
    pending_count = unavailable = 0
    priced = included = references = modified = clarify = preliminary = unknown = 0
    for row in rows:
        item = current(row, state)
        p = item["price"]
        modified += item["source"] != "automatic"
        reference = p["status"] == "reference"
        option = next(
            (
                v
                for v in row["choices"] + websites(row, state)
                if v["pricing_eligibility"] == "reference_only"
                and v.get("total")
                and not v.get("manual_only")
            ),
            None,
        )
        if (reference and p.get("total")) or option:
            references += 1
            available += Decimal((p if reference and p["total"] else option)["total"])
        clarify += reference or bool(not p["total"] and option)
        if p["total"] is None:
            view = present(row, state)
            if view["unconfirmed"]:
                amount = unconfirmed_amount(view["display_offer"], baseline["currency"])
                if amount is None:
                    unavailable += 1
                else:
                    pending += amount
                    pending_count += 1
            continue
        if p["currency"] != baseline["currency"]:
            raise InvalidSelection("Валюта цены отличается от валюты документа")
        priced += 1
        preliminary += p["match_status"] == "preliminary"
        unknown += "unknown_vat" in p["estimation_reasons"]
        if reference:
            included += 1
            extra += Decimal(p["total"])
        else:
            main += Decimal(p["total"])
    snapshot = state.get("currency_snapshot") or baseline.get("currency_snapshot")
    return dict(
        **({"currency_snapshot": snapshot} if snapshot else {}),
        # У прежних заданий предупреждение было только в progress, но не в файле.
        # При утверждении обе проекции должны дать один и тот же снимок итогов.
        **(
            dict(search_mode=baseline["search_mode"], warning=baseline.get("warning"))
            if "search_mode" in baseline
            else {}
        ),
        budget=baseline["budget"],
        currency=baseline["currency"],
        total=len(rows),
        priced=priced,
        unpriced=len(rows) - priced,
        modified=modified,
        clarify=clarify,
        preliminary_priced=preliminary,
        unknown_vat_priced=unknown,
        reference_count=references,
        reference_total=str(available),
        included_reference_count=included,
        included_reference_total=str(extra),
        main_total=str(main),
        budget_total=str(main + extra),
        unconfirmed=str(pending),
        including_unconfirmed=str(main + extra + pending),
        unconfirmed_priced_count=pending_count,
        unconfirmed_unpriced_count=unavailable,
    )


def present(row: dict, state: dict) -> dict:
    """Готовит одну строку без служебных отпечатков и списка всех технических кандидатов."""
    item = current(row, state)
    p = item["price"]
    options = []
    src = {"Quantity": row["quantity"], "Units": row["unit"] or None}
    frozen = state["status"] == "approved"
    for v in row["choices"]:
        selected = p["offer_id"] == v["offer_id"]
        values = v | state.get("quotes", {}).get(row["row_id"], {}).get(v["offer_id"], {})
        if not visible_local_offer(values) and not (frozen and not state.get("display_version")):
            continue
        if selected:
            values = (
                values
                | p
                | {"product_name": v["product_name"], "product_article": v["product_article"]}
            )
        for k in ("source_url", "product_card_url", "product_mpn", "supplier_sku"):
            if not values.get(k) and v.get(k):
                values[k] = v[k]
        options.append(
            {k: values.get(k) for k in MENU_FIELDS} | public_offer(values, src, frozen=frozen)
        )
    options.sort(key=lambda v: v["offer_id"] != p["offer_id"])
    online = sides(row, state, item, options)
    if p.get("manual_reference") and p.get("offer_id"):
        online["selected_source"] = "local"
    if (
        not p.get("total")
        and any(v.get("manual_only") for v in options)
        and not online["web_choices"]
    ):
        online["needs_source"] = False
    primary = next(iter(online["web_choices"]), {})
    online["web_choices"] = [
        {
            k: v.get(k)
            for k in (
                *MENU_FIELDS,
                "checked_at",
                "region",
                "seller_domain",
                "availability",
                "web_version",
                "verified",
                "evidence",
            )
        }
        | public_offer(v, src, frozen=frozen)
        for v in online["web_choices"]
    ]
    for offer in online["web_choices"]:
        if (offer.get("tariff_decision") or {}).get("status") in {"ambiguous", "unknown"}:
            offer.update(raw_price=None, raw_unit=None)
    clarify = p["status"] == "reference" or (
        not p["total"]
        and any(
            v["pricing_eligibility"] == "reference_only"
            and v.get("total")
            and not v.get("manual_only")
            for v in options + online["web_choices"]
        )
    )
    nearest = hint(row.get("nearest"), online["choices"])
    display = display_choice(online, item, nearest)
    web = display["display_by_source"]["web"]
    if (
        web
        and not web.get("verified")
        and primary.get("display_quote")
        and primary["offer_version_id"] == web.get("offer_version_id")
    ):
        estimate = web | primary["display_quote"]
        estimate.update(quantities(estimate, src))
        display["display_by_source"]["web"] = estimate
        if display["display_offer"] is web:
            display["display_offer"] = estimate
    return {k: row[k] for k in ("row_id", "excel_row", "name", "quantity", "unit")} | dict(
        article_note=row.get("article_note"),
        search_warning=row["automatic"].get("search_warning"),
        automatic_offer_id=row["automatic"]["offer_id"],
        selected_offer_id=p["offer_id"],
        selected_offer_version_id=p["offer_version_id"],
        selected_product_id=p["product_id"],
        selection_source=item["source"],
        reason=(
            " · ".join(filter(None, (p["reason"], online["web_reason"])))
            if online["web_status"] == "error" and not p["total"]
            else p["reason"]
        ),
        warnings=p["warnings"],
        nearest=nearest,
        **display,
        manual_reference=bool(p.get("manual_reference")),
        legacy_hint=row.get("legacy_hint"),
        **online,
        match_status=p["match_status"],
        pricing_eligibility=p["pricing_eligibility"],
        requires_confirmation=p["requires_confirmation"],
        order_allowed=p["order_allowed"],
        priced=p["total"] is not None,
        clarify=clarify,
    )


def merge_document(doc: dict, rows: list[dict], state: dict) -> dict:
    """Накладывает решения на полную диагностику, сохраняя исходное предложение и Mapper."""
    summary = totals(rows, state, doc["pricing_summary"])
    doc["pricing_summary"] = summary
    doc["review"] = {
        "revision": state["revision"],
        "status": state["status"],
        "approved_at": state.get("approved_at"),
    }
    if state.get("web"):
        doc["review"]["web"] = display_job(state)
    for row, item in zip(rows, doc["items"], strict=True):
        resolved = current(row, state)
        p = resolved["price"]
        variants = item["pricing"]["variants"]
        for variant in variants:
            variant.update(
                state.get("quotes", {}).get(row["row_id"], {}).get(variant["offer_id"], {})
            )
            if variant["offer_id"] == p["offer_id"]:
                variant.update(
                    {
                        k: p[k]
                        for k in MENU_FIELDS
                        if k in p and k not in {"product_name", "product_article"}
                    }
                )
        view = present(row, state)
        item["pricing"] = dict(
            {k: v for k, v in p.items() if k != "_kimi"},
            reason=view["reason"],
            display_offer=view["display_offer"],
            unconfirmed=view["unconfirmed"],
            offers=view["choices"],
            web_offers=view["web_choices"],
            nearest=view["nearest"],
            selected_source=view["selected_source"],
            suggested_offer_id=suggested(row, state)["offer_id"],
            local_offer_id=next(
                (v["offer_id"] for v in view["choices"] if v.get("source_type") != "web"), None
            ),
            web_offer_id=next((v["offer_id"] for v in view["web_choices"]), None),
            web_variants=[
                {k: x for k, x in v.items() if k != "_kimi"} for v in websites(row, state)
            ],
            comparison=view["comparison"],
            needs_source=view["needs_source"],
            variants=variants,
            automatic_pricing=row["automatic"],
            row_id=row["row_id"],
            excel_row=row["excel_row"],
            selection_source=resolved["source"],
            revision=state["revision"],
            approval_status=state["status"],
        )
    return doc
