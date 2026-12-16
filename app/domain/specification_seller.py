# app/domain/specification_seller.py
"""Публичные тарифы конкретной модификации, без соглашений и без записи в каталог."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid5

from app.domain.catalog import fingerprint
from app.domain.specification_evidence import validate_row
from app.domain.specification_prices import price_offer
from app.domain.specification_profiles import assess_profile, clean_row, norm, profile
from app.domain.specification_quantities import PriceUnavailable, number, unit
from app.domain.specification_review import EMPTY
from app.domain.structured_matching import evaluate


def private_caption(text):
    """Отправлять наружу разрешено только публичную номенклатуру."""
    return len(text) > 520 or bool(
        re.search(
            r"[@\r\n]|https?://|(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[- ]?\d{2}[- ]?\d{2}|\b[0-9a-f]{8}-[0-9a-f-]{27}\b|"
            r"\b(?:заказчик|объект\w*|конфиденц\w*|проект\w* №|адрес|секрет\w*|пароль|телефон|инн|кпп|договор\w*|шифр|для служебного|дсп|ул\.|улица|корпус №)\b",
            text,
            re.I,
        )
    )


def queries(row):
    """Первый запрос без нормализации, второй по обозначению, третий без бренда и кода."""
    name = row["name"]
    if private_caption(name):
        return []
    first = "купить " + name
    p = profile(row)
    code = str(row.get("article") or p.get("model") or p.get("cable_mark") or "")
    original = None
    if code and len(code) <= 80 and not private_caption(code):
        key = code.replace("(", "").replace(")", "")
        if "cores" in p and "section" in p:
            key += " " + p["cores"] + "x" + p["section"]
        original = "купить " + key
    alternative = norm(name)
    for token in [row.get("brand"), row.get("article"), p.get("model"), p.get("series"), "Россия"]:
        if token:
            alternative = re.sub(r"(?<!\w)" + re.escape(norm(token)) + r"(?!\w)", " ", alternative)
    alternative = " ".join(alternative.replace("ответвитесь", "ответвитель").split())
    if not alternative:
        return [first]
    if norm(first) == "купить " + alternative and p:
        alternative = re.sub(r"(?<=\d)x(?=\d)", "×", alternative).replace("(а)", "а")
        if alternative == norm(name):
            alternative += " цена"
    return list(dict.fromkeys(x for x in (first, original, "купить " + alternative) if x))


def check_product(row, card):
    """Один и тот же технический допуск для базы и страницы. SKU не заменяет MPN."""
    src = clean_row(row)
    offer = dict(
        name=card["name"],
        sku=card.get("sku"),
        mpn=card.get("mpn"),
        brand=card.get("brand"),
        manufacturer=card.get("manufacturer"),
        id="external",
    )
    if p := profile(src):
        return assess_profile(src, p, offer, card.get("properties", []))
    candidate = dict(
        name=offer["name"],
        common=[],
        provenance={
            "text_sources": [{"offer_id": offer["id"], "facts": card.get("properties", [])}]
        },
        offer_facts=[offer],
    )
    _, reports = evaluate(
        src,
        {"verified": src.get("facts") or validate_row(src, [])[0]},
        [("single", None)],
        {"single": candidate},
    )
    return reports[0]["offers"][0]


def validate_tariff(card, tariff, region):
    if card.get("conflicts"):
        raise PriceUnavailable("Противоречат данные страницы")
    if tariff.get("restriction"):
        raise PriceUnavailable(tariff["restriction"])
    if tariff.get("availability") == "unavailable":
        raise PriceUnavailable("Товар недоступен")
    if not number(tariff.get("amount")):
        raise PriceUnavailable("На странице нет действующей цены")
    if not tariff.get("unit"):
        raise PriceUnavailable("Не подтверждена единица тарифа")
    if (
        card.get("region")
        and norm(card["region"]) not in norm(region).split(" и ")
        and norm(region) not in norm(card["region"])
    ):
        raise PriceUnavailable("Подтверждена цена другого региона")


def quote(job, row, card, tariff, region, check):
    """Проверка количества и НДС выполняется тем же расчётом, что и для местного тарифа."""
    if not check.get("accepted") and check["pricing_eligibility"] != "reference_only":
        raise PriceUnavailable(" · ".join(check["reasons"][:3]) or "Не подтверждено исполнение")
    validate_tariff(card, tariff, region)
    identity = [
        row["row_id"],
        card["url"],
        card["name"],
        card.get("sku"),
        card.get("mpn"),
        tariff["unit"],
        tariff.get("basis"),
        tariff.get("tier"),
        region,
    ]
    key = str(uuid5(UUID(str(job["id"])), fingerprint(identity)))
    version = str(uuid5(UUID(key), fingerprint([card["checked_at"], tariff])))
    observed = datetime.fromisoformat(card["checked_at"])
    price_unit = unit(tariff["unit"])
    offer = dict(
        supplier_id=None,
        supplier_name=card["seller"],
        offer_id=key,
        offer_version_id=version,
        listed_price=number(tariff["amount"]),
        currency=tariff.get("currency"),
        discount_included=False,
        price_unit=price_unit,
        price_quantity=number(tariff.get("basis") or "1"),
        price_date=observed,
        product_url=card["url"],
        source_type="web",
        source_kind="web",
        technical_match=check,
        minimum_order_quantity=number(tariff.get("minimum")),
        order_increment=number(tariff.get("increment")),
        available_quantity=number(tariff.get("stock")),
        original_name=card["name"],
        vat_mode=tariff.get("vat_mode", "unknown"),
        vat_rate=tariff.get("vat_rate"),
        catalog_parameters=card.get("properties", []),
    )
    if size := tariff.get("pack"):
        if price_unit == unit(size["unit"]):
            offer["pack_quantity"] = Decimal(size["quantity"])
        elif price_unit in ("упак.", "бухта", "рулон", "коробка"):
            offer["source_terms"] = {
                "package_conversion": dict(
                    unit=price_unit, quantity=size["quantity"], content_unit=size["unit"]
                )
            }
    options = job["parameters"]
    if tariff.get("tier") and number(tariff["tier"]) > (number(row["quantity"]) or 0):
        raise PriceUnavailable("Оптовый порог не достигнут")
    value = price_offer(
        row,
        offer,
        [],
        dict(
            date=datetime.now(UTC).date(),
            comparison_currency=options.get("comparison_currency", "RUB"),
            tax_comparison_mode=options.get("tax_comparison_mode", "estimate"),
        ),
    )
    ref = (
        check["pricing_eligibility"] == "reference_only"
        or not card.get("region")
        or not tariff.get("availability")
    )
    if tariff.get("tier") and (value["unit_changed"] or unit(row["unit"]) != price_unit):
        raise PriceUnavailable("Не подтверждена единица порога")
    warnings = [
        card["seller"] + " · " + card["checked_at"],
        "Аналог" if check.get("relation") == "analogue" else "То же изделие",
        *check.get("reasons", []),
        *value["warnings"],
    ]
    if not card.get("region"):
        warnings.append("Регион цены не подтверждён")
    if not tariff.get("availability"):
        warnings.append("Наличие не подтверждено")
    if ref:
        warnings.append("Ориентир для бюджета. Не разрешает заказ.")
    warnings.append("Без доставки. Наличие требуемого объёма нужно согласовать.")
    return (
        EMPTY
        | value
        | dict(
            offer_id=key,
            offer_version_id=version,
            web_version=version,
            selectable=True,
            source_type="web",
            supplier_id=None,
            supplier_sku=card.get("sku"),
            product_name=card["name"],
            product_article=card.get("mpn") or card.get("sku"),
            product_mpn=card.get("mpn"),
            product_id=None,
            product_card_url=None,
            checked_at=card["checked_at"],
            source_description=card["seller"],
            seller_domain=card["domain"],
            region=card.get("region"),
            region_mismatch=not card.get("region") and bool(region),
            conditional=not tariff.get("availability"),
            search_region=region,
            availability=tariff.get("availability"),
            status="reference" if ref else "matched",
            reason=None,
            match_method="web",
            pricing_eligibility="reference_only" if ref else "automatic",
            order_allowed=False,
            requires_confirmation=True,
            mapper_conflicts=row["automatic"].get("mapper_conflicts", []),
            warnings=list(dict.fromkeys(warnings)),
            is_estimated=True,
            estimation_reasons=value["estimation_reasons"] + ["web"],
            reasons=check.get("reasons", []),
            source_url=card["url"],
            raw_tariff=tariff,
        )
    )


def unique(values, local):
    known = {
        (v.get("source_url"), v.get("supplier_sku"), v["purchase_price"], v["supplier_unit"])
        for v in local
        if v.get("source_url")
    }
    seen = set()
    for v in values:
        if (v["source_url"], v["supplier_sku"], v["purchase_price"], v["supplier_unit"]) in known:
            continue
        key = (
            v["seller_domain"],
            v.get("supplier_sku") or v["product_article"] or norm(v["product_name"]),
            v["purchase_price"],
            v["supplier_unit"],
            v["supplier_quantity"],
            v["vat_basis"],
            v["currency"],
            v["pack_size"],
            v["raw_tariff"].get("minimum"),
        )
        if key not in seen:
            seen.add(key)
            yield v
