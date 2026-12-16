# app/domain/specification_onec.py
"""Совместимое обогащение снимка и проекция для 1С без обращения к живому каталогу."""

from decimal import localcontext
from urllib.parse import urlencode, urlsplit

from app.domain.specification_prices import unit_amount
from app.domain.specification_quantities import number
from app.domain.specification_review import local_menu

OFFER_FIELDS = (
    "product_id product_name product_article product_model supplier_id supplier_name offer_id "
    "offer_version_id product_card_url source_url purchase_price supplier_unit supplier_quantity "
    "total currency price_date match_status pricing_eligibility requires_confirmation manual_only "
    "price_type vat_basis vat_rate pack_size actual_quantity excess_quantity refresh_status"
).split()
DIAGNOSTICS = {
    "variants",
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


def links(price):
    card = price.get("product_card_url")
    source = price.get("source_url")
    try:
        parts = urlsplit(source or "")
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or not parts.path.strip("/")
            or any(
                k.lower() in {"key", "token", "api_key", "password", "auth", "signature"}
                for k in (q.split("=")[0] for q in parts.query.split("&"))
            )
        ):
            source = None
    except ValueError:
        source = None
    offer = None
    if card and price.get("offer_id") and price.get("offer_version_id"):
        offer = (
            card
            + "&"
            + urlencode({"offer": price["offer_id"], "version": price["offer_version_id"]})
            + "#offers"
        )
    return dict(offer_url=offer, source_url=source, web_offer_url=None)


def quantities(price, src):
    total = number(price.get("total"))
    actual = number(price.get("actual_quantity"))
    requested = number(src.get("Quantity"))
    with localcontext() as ctx:
        ctx.prec = 64
        return dict(
            source_unit=src.get("Units"),
            source_unit_price=unit_amount(total / actual) if total and actual else None,
            effective_unit_price=unit_amount(total / requested) if total and requested else None,
        )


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
    return "not_found"


def enrich(doc):
    """Фиксирует производные поля рядом с тарифом, не пересчитывает скидки и итоги."""
    summary = doc["pricing_summary"]
    exact = 0
    warnings = []
    for item in doc["items"]:
        src = item.get("source", item)
        p = item["pricing"]
        variants = p.get("variants", [])
        offers = local_menu(variants, p.get("offer_id"))
        selected = next((v for v in offers if v["offer_id"] == p.get("offer_id")), {})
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
        p.update(links(p), **quantities(p, src))
        p["reason_code"] = reason_code(p, first, item.get("characteristic_extraction", {}))
        if p.get("total") is None:
            p["reason"] = (
                p.get("reason")
                or first.get("calculation_error")
                or "Нет подтверждённой стоимости партии"
            )
        p["offers"] = []
        for v in offers:
            entry = {field: v.get(field) for field in OFFER_FIELDS}
            entry.update(links(v), **quantities(v, src))
            entry.update(
                manual_only=bool(v.get("manual_only")),
                status=v.get("original_status", v["match_status"]),
                reason=v.get("calculation_error") or " · ".join(v.get("reasons", [])) or None,
            )
            p["offers"].append(entry)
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
