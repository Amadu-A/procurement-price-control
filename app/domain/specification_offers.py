# app/domain/specification_offers.py
"""Публичные поля выбранного тарифа и кандидатов одного снимка."""

from decimal import localcontext
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.domain.specification_prices import unit_amount
from app.domain.specification_quantities import number

OFFER_FIELDS = (
    "found_by requested_article found_article search_note "
    "product_id product_name product_article product_model product_mpn supplier_id supplier_name supplier_sku offer_id "
    "offer_version_id product_card_url source_url purchase_price supplier_unit supplier_quantity "
    "total currency price_date match_status pricing_eligibility requires_confirmation manual_only "
    "price_type vat_basis vat_rate pack_size actual_quantity excess_quantity refresh_status "
    "source_type raw_price raw_unit quantity_note order_allowed is_estimated reason warnings differences calculation_error"
).split()


def safe_url(url, *, card=False):
    """Отбрасываем ссылки на главную, произвольные схемы и реквизиты доступа."""
    if not isinstance(url, str) or not url or "\\" in url or any(ord(c) < 32 for c in url):
        return None
    try:
        parts = urlsplit(url)
        keys = {k.casefold() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.port == 0
            or (not parts.path.strip("/") and not (card and "product" in keys))
            or keys
            & {
                "key",
                "token",
                "api_key",
                "api-key",
                "access_token",
                "password",
                "auth",
                "signature",
                "x-amz-signature",
            }
        ):
            return None
    except ValueError:
        return None
    return url


def links(price):
    card = safe_url(price.get("product_card_url"), card=True)
    source = safe_url(price.get("source_url"))
    web = safe_url(price.get("web_offer_url")) or (
        source if price.get("source_type") == "web" else None
    )
    offer = None
    if card and price.get("offer_id") and price.get("offer_version_id"):
        parts = urlsplit(card)
        query = urlencode(
            [
                *parse_qsl(parts.query),
                ("offer", price["offer_id"]),
                ("version", price["offer_version_id"]),
            ]
        )
        offer = urlunsplit(parts._replace(query=query, fragment="offers"))
    return dict(product_card_url=card, offer_url=offer, source_url=source, web_offer_url=web)


def quantities(price, src):
    total = number(price.get("total"))
    actual = number(price.get("actual_quantity"))
    requested = number(src.get("Quantity"))
    with localcontext() as ctx:
        ctx.prec = 64
        return dict(
            source_unit=src.get("Units"),
            source_unit_price=unit_amount(total / actual) if total is not None and actual else None,
            effective_unit_price=unit_amount(total / requested)
            if total is not None and requested
            else None,
        )


def candidate(v, src, *, frozen=False):
    """Единственная проекция цены и возможности выбора для review и документа."""
    item = {k: v.get(k) for k in OFFER_FIELDS}
    if v.get("valuation"):
        item["valuation"] = v["valuation"]
    for key in ("warnings", "differences"):
        item[key] = v.get(key) or []
    for key in ("manual_only", "requires_confirmation", "order_allowed", "is_estimated"):
        item[key] = bool(v.get(key))
    item.update(links(v), **quantities(v, src))
    item.update(
        status=v.get("original_status") or v.get("status") or v["match_status"],
        reason=v.get("calculation_error")
        or v.get("reason")
        or " · ".join(v.get("reasons") or [])
        or None,
        selectable=not frozen
        and bool(v.get("selectable") or v.get("manual_only"))
        and v.get("refresh_status") != "withdrawn",
    )
    decision = v.get("tariff_decision") or {}
    if decision.get("provider") == "metallservis":
        item.update(tariff_decision=decision, tariff_options=v["tariff_options"])
        if decision.get("manual") and not any(r.get("total") for r in v["tariff_options"]):
            item["selectable"] = False
    return item
