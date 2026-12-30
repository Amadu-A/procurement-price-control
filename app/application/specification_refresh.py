# app/application/specification_refresh.py
"""Версии сохранённых условий для локальной сверки при подтверждении."""

from app.domain.catalog import fingerprint


def channel(offer: dict, context: dict) -> str | None:
    """Прайс общий для источника. Один ответ products относится к одному SKU в заданном регионе."""
    if offer.get("source_adapter") in {"adl", "ldrf", "cnp", "ridan", "metallservis"}:
        return None
    if not offer.get("can_refresh") or not offer.get("source_id"):
        return None
    key = [offer["source_id"], offer.get("source_revision")]
    if offer["source_kind"] == "openapi":
        if not offer.get("sku") or offer["sku"] != offer.get("source_item_key", offer["sku"]):
            return None
        key.extend(
            [
                offer["sku"],
                offer.get("region_id"),
                offer.get("organization_guid"),
                offer.get("contract_guid"),
                offer.get("project_code"),
                *(
                    context.get(k)
                    for k in (
                        "organization_guid",
                        "contract_guid",
                        "project_code",
                        "tax_comparison_mode",
                        "comparison_currency",
                    )
                ),
            ]
        )
    return fingerprint(key)


def commercial_key(offer: dict, rules: dict, context: dict) -> str:
    """Версии самой котировки, источника и скидок для проверки даже в пределах TTL."""
    terms = [
        offer.get(k)
        for k in (
            "offer_version_id",
            "region_id",
            "price_quantity",
            "price_unit",
            "pack_quantity",
            "minimum_order_quantity",
            "order_increment",
            "quote_seen",
            "price_date",
            "catalog_seen",
        )
    ]
    pricing = offer.get("source_terms") or {}
    if pricing.get("valuations") or pricing.get("valuation") or pricing.get("adl"):
        terms.append(pricing.get("valuations") or pricing.get("valuation") or pricing.get("rate"))
    return fingerprint(
        [
            channel(offer, context),
            terms,
            sorted(rules.get(offer["supplier_id"], []), key=lambda r: str(r["id"])),
        ]
    )


def annotate(offers: dict, rules: dict, context: dict) -> None:
    """Сохраняет отпечаток условий без подмены времени наблюдения временем расчёта."""
    for group in offers.values():
        for offer in group:
            offer["refresh_status"] = "saved" if channel(offer, context) else "file"
            offer["refresh_key"] = commercial_key(offer, rules, context)
            offer["checked_at"] = None
