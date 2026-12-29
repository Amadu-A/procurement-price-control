# app/domain/specification_onec.py
"""Совместимое обогащение снимка и проекция для 1С без обращения к живому каталогу."""

from app.domain.specification_offers import (
    OFFER_FIELDS as OFFER_FIELDS,
)
from app.domain.specification_offers import (
    candidate,
)
from app.domain.specification_offers import (
    links as links,
)
from app.domain.specification_offers import (
    quantities as quantities,
)
from app.domain.specification_review import local_menu

DIAGNOSTICS = {
    "variants",
    "display_offer",
    "unconfirmed",
    "automatic_pricing",
    "web_variants",
    "comparison",
    "mapper_conflicts",
    "local_offer_id",
    "web_offer_id",
    "suggested_offer_id",
    "needs_source",
    "unpriced_exact_offers",
}


def reason_code(p, details, extraction):
    if p.get("total") is not None:
        return (
            "saved_after_failure"
            if p.get("quote_warning")
            else "reference"
            if p.get("status") == "reference"
            else "priced"
        )
    if p.get("status") == "cleared":
        return "cleared"
    if details.get("refresh_status") in ("withdrawn", "failed"):
        return "source_failed"
    reason = (details.get("calculation_error") or p.get("reason") or "").lower()
    if any(
        w in reason
        for w in (
            "фасов",
            "блок по",
            "упаков",
            "пересч",
            "бухт",
            "единиц",
            "кратност",
            "намотк",
            "длины",
        )
    ):
        return "unknown_package"
    if p.get("status") == "no_price":
        if any(w in reason for w in ("валют", "количеств", "ндс", "курс", "минимал", "неприменим")):
            return "inapplicable_tariff"
        return "no_price"
    if details or p.get("match_status") == "conflict":
        return "unconfirmed"
    if extraction.get("status") == "error" and not extraction.get("requirements"):
        return "extraction_failed"
    if p.get("search_warning"):
        return "source_failed"
    return "not_found"


def enrich(doc):
    """Фиксирует производные поля рядом с тарифом, не пересчитывает скидки и итоги."""
    summary = doc["pricing_summary"]
    exact = 0
    warnings = [summary["warning"]] if summary.get("warning") else []
    for item in doc["items"]:
        src = item.get("source", item)
        p = item["pricing"]
        offers = p.get("offers")
        # Архивные документы до введения общей проекции не содержат полного списка.
        if offers is None or any("selectable" not in o for o in offers):
            offers = [
                candidate(v, src, frozen=p.get("approval_status") == "approved")
                for v in local_menu(p.get("variants", []), p.get("offer_id"))
            ]
        p["offers"] = offers
        selected = next(
            (v for v in offers + p.get("web_offers", []) if v["offer_id"] == p.get("offer_id")), {}
        )
        first = selected or (offers[0] if offers else {})
        if p.get("total") and p.get("currency") != summary["currency"]:
            raise ValueError("Разные валюты в сумме документа")
        exact += bool(
            p.get("total") and p.get("match_status") == "exact" and p.get("status") != "reference"
        )
        for field in ("last_checked_at", "refresh_status"):
            if not p.get(field):
                p[field] = selected.get(field)
        if p.get("refresh_status") == "updated" and selected.get("checked_at"):
            p["last_checked_at"] = selected["checked_at"]
        p["stale_warning"] = next(
            (
                s
                for s in p.get("warnings", [])
                if any(
                    word in s.casefold()
                    for word in ("устар", "сохранён", "давност", "не удалось", "истёк")
                )
            ),
            None,
        )
        if p["stale_warning"]:
            warnings.append(p["stale_warning"])
        for key in (
            "source_url",
            "product_card_url",
            "product_mpn",
            "supplier_sku",
            "raw_price",
            "raw_unit",
            "calculation_error",
            "web_offer_url",
        ):
            if not p.get(key) and selected.get(key) is not None:
                p[key] = selected[key]
        p.update(links(p), **quantities(p, src))
        p["reason_code"] = reason_code(p, first, item.get("characteristic_extraction", {}))
        if p.get("total") is None:
            p["reason"] = (
                p.get("reason")
                or first.get("calculation_error")
                or "Нет подтверждённой стоимости партии"
            )
    summary.update(exact_priced=exact, warnings=list(dict.fromkeys(warnings)))
    return doc


def compact(doc):
    """Удаляет только зарезервированные поля сервиса. Вложенность Mapper сохраняется."""
    result = {k: v for k, v in doc.items() if k not in ("review", "items")}
    result["items"] = []
    for item in doc["items"]:
        original = {
            k: v
            for k, v in item.items()
            if k not in ("characteristic_extraction", "web_observations", "pricing")
        }
        original["pricing"] = {k: v for k, v in item["pricing"].items() if k not in DIAGNOSTICS}
        result["items"].append(original)
    return result
