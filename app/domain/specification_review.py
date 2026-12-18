# app/domain/specification_review.py
"""Версии расчёта одной спецификации. Строку определяет порядок в исходнике, а не индекс Mapper."""

from decimal import Decimal

from app.domain.specification_offers import candidate as public_offer
from app.domain.specification_offers import links
from app.domain.specification_online import display_job, sides, suggested, websites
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
        and v.get("offer_id")
        and v.get("offer_version_id")
    ]
    ranked = menu_order(variants, selected)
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
    if not v or not (v.get("product_name") or v.get("product_id")):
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
                article=str(src.get("Article") or ""),
                nearest=hint(near, menu),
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


def totals(rows: list[dict], state: dict, baseline: dict) -> dict:
    """Суммирует выбранные партии. Разделяет доступные и включённые ориентиры."""
    main = extra = available = Decimal("0.00")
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
    return dict(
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
            )
        }
        | public_offer(v, src, frozen=frozen)
        for v in online["web_choices"]
    ]
    # При сравнении двух источников сохраняем совместимую веб-колонку.
    # В общем списке выбранное предложение всегда первое, даже когда оно с сайта.
    combined = online["choices"] + online["web_choices"]
    by_id = {v["offer_id"]: v for v in combined}
    online["choices"] = sorted(by_id.values(), key=lambda v: v["offer_id"] != p["offer_id"])[:3]
    clarify = p["status"] == "reference" or (
        not p["total"]
        and any(
            v["pricing_eligibility"] == "reference_only"
            and v.get("total")
            and not v.get("manual_only")
            for v in options + online["web_choices"]
        )
    )
    return {k: row[k] for k in ("row_id", "excel_row", "name", "quantity", "unit")} | dict(
        article_note=row.get("article_note"),
        automatic_offer_id=row["automatic"]["offer_id"],
        selected_offer_id=p["offer_id"],
        selected_offer_version_id=p["offer_version_id"],
        selected_product_id=p["product_id"],
        selection_source=item["source"],
        reason=p["reason"],
        warnings=p["warnings"],
        nearest=hint(row.get("nearest"), online["choices"]),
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
            p,
            offers=view["choices"],
            nearest=view["nearest"],
            selected_source=view["selected_source"],
            suggested_offer_id=suggested(row, state)["offer_id"],
            local_offer_id=next(
                (v["offer_id"] for v in view["choices"] if v.get("source_type") != "web"), None
            ),
            web_offer_id=next((v["offer_id"] for v in view["web_choices"]), None),
            web_variants=websites(row, state),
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
