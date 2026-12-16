# app/application/specification_refresh.py
"""Ограничение обращений коротким списком и контроль свежести перед фиксацией версии."""

from datetime import UTC, datetime, timedelta

from app.domain.catalog import fingerprint
from app.domain.specification_review import choice, current

WITHDRAWN = "Поставщик не предоставил действующий тариф для этого SKU"


def channel(offer: dict, context: dict) -> str | None:
    """Прайс общий для источника. Один ответ products относится к одному SKU в заданном регионе."""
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
    return fingerprint(
        [
            channel(offer, context),
            terms,
            sorted(rules.get(offer["supplier_id"], []), key=lambda r: str(r["id"])),
        ]
    )


def annotate(offers: dict, rules: dict, context: dict, checks: dict) -> None:
    """Помечает чтение сохранённой цены отдельно от удачной проверки у поставщика."""
    for group in offers.values():
        for o in group:
            key = channel(o, context)
            check = checks.get(key, {})
            error = check.get("error")
            o["refresh_status"] = "saved" if key else "file"
            o["refresh_key"] = commercial_key(o, rules, context)
            o["checked_at"] = check.get("at")
            if check:
                o["refresh_status"] = "failed" if error else "updated"
            if error == WITHDRAWN:
                o["refresh_status"] = "withdrawn"
            elif error:
                context["quote_errors"][str(o["offer_id"])] = error


async def request_price(refresh, job, offer, key, attempt):
    """Идемпотентность ограничена расчётом либо конкретной сверкой условий."""
    try:
        error = await refresh(job, dict(offer, request_key=fingerprint([key, attempt])))
    except (TimeoutError, ConnectionError, OSError):
        error = "Нет ответа поставщика"
    return dict(at=datetime.now(UTC).isoformat(), error=error)


async def update_selected(
    service, job, rows, state, draft, request, offers, rules, ids, connection, context
):
    """Перечитывает условия после внешней проверки. Подменить строку или товар запросом нельзя."""
    if not job["parameters"].get("refresh") or not service.refresh:
        return offers, rules
    cutoff = datetime.now(UTC) - timedelta(hours=service.settings.spec_quote_ttl_hours)
    index = {str(o["offer_id"]): o for group in offers.values() for o in group}
    checks = {}
    todo = {}
    for row in rows:
        k = row["row_id"]
        if request["action"] != "approve" and k != request["row_id"]:
            continue
        p = current(row, draft)["price"]
        oid = p.get("offer_id")
        if not oid or p.get("source_type") == "web" or not (o := index.get(oid)):
            continue
        v = choice(row, oid)
        if str(o["product_id"]) != v["product_id"] or not (key := channel(o, context)):
            continue
        old = current(row, state)["price"]
        last = old if old.get("offer_id") == oid and old.get("refresh_key") else v
        if (
            last.get("refresh_key") != commercial_key(o, rules, context)
            or not last.get("checked_at")
            or datetime.fromisoformat(last["checked_at"]) < cutoff
            or last.get("refresh_status") == "failed"
        ):
            todo[key] = (o, last.get("refresh_key"))
        else:
            checks[key] = dict(
                at=last["checked_at"],
                error=WITHDRAWN if last.get("refresh_status") == "withdrawn" else None,
            )
    for key, (o, shown) in todo.items():
        # При подтверждении изменений повторно читаем БД, но не повторяем уже сделанный запрос.
        attempt = [state["revision"], request["action"], request.get("row_id"), shown]
        checks[key] = await request_price(service.refresh, job, o, key, attempt)
    if todo:
        offers, rules = await service.catalog.commercial(ids, connection=connection)
    for group in offers.values():
        for o in group:
            if channel(o, context) in checks:
                context["quote_errors"].pop(str(o["offer_id"]), None)
                annotate({"selected": [o]}, rules, context, checks)
    return offers, rules
