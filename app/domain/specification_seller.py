# app/domain/specification_seller.py
"""Публичные тарифы конкретной модификации, без соглашений и без записи в каталог."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid5

from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary
from app.domain.specification_characteristic_matching import brand_agrees
from app.domain.specification_evidence import validate_row
from app.domain.specification_prices import money, price_offer
from app.domain.specification_profiles import assess_profile, clean_row, norm, profile
from app.domain.specification_quantities import PriceUnavailable, number, unit
from app.domain.specification_review import EMPTY
from app.domain.structured_matching import evaluate


def _bolt_facts(name: str) -> list[dict]:
    """Свободная маркировка болта в заголовке карточки, в ролях общего справочника."""
    if not re.search(r"\bболт[аы]?\b", name, re.I):
        return []
    d = dictionary()
    result = []
    for role, pattern in (
        (
            "strength",
            r"(?<![\w.,])(?:4[.,][68]|5[.,][68]|6[.,][68]|8[.,]8|9[.,]8|10[.,]9|12[.,]9)(?!\w|[.,]\d|\s*(?:кг|мм|см|г|м)\b)",
        ),
        (
            "coating",
            r"\b(?:без покрытия|оцинкованный|(?:белый |ж[её]лтый |горячий )?цинк|горячее цинкование)\b",
        ),
    ):
        for match in re.finditer(pattern, name, re.I):
            fact, issue = d.fact(d.roles[role], match[0].replace(",", "."), None)
            if not issue:
                result.append(fact)
    return result


def can_replace(row: dict) -> bool:
    return not re.search(
        r"только данн|замена запрещена|без замен|аналог\w* не допуска",
        norm(row["name"] + " " + (row.get("note") or "")),
    )


def check_product(row: dict, card: dict) -> dict:
    """Один и тот же технический допуск для базы и страницы. SKU не заменяет MPN."""
    src = clean_row(row)
    name = card["name"]
    if card.get("variant") and norm(card["variant"]) not in norm(name):
        name += " " + card["variant"]
    offer = dict(
        name=name,
        sku=card.get("sku"),
        mpn=card.get("mpn"),
        brand=card.get("brand"),
        manufacturer=card.get("manufacturer"),
        id="external",
    )
    own = [*card.get("properties", []), *_bolt_facts(offer["name"])]
    required = _bolt_facts(src["name"])
    if not required and (p := profile(src)):
        return assess_profile(src, p, offer, own)
    facts = src.get("facts") or validate_row(src, [])[0]
    if required:
        known = {f["name"] for f in facts}
        facts = [*facts, *(f for f in required if f["name"] not in known)]
    candidate = dict(
        name=offer["name"],
        common=[],
        provenance={"text_sources": [{"offer_id": offer["id"], "facts": own}]},
        offer_facts=[offer],
    )

    def compare(request: dict, required_facts: list[dict]) -> dict:
        _, reports = evaluate(
            request,
            {"verified": required_facts, "profile": {}},
            [("single", None)],
            {"single": candidate},
        )
        return reports[0]["offers"][0]

    result = compare(src, facts)
    # Допускается только ориентир при тех же параметрах и другом изготовителе.
    brand = src.get("brand")
    if (
        brand
        and (offer["brand"] or offer["manufacturer"])
        and not brand_agrees(brand, offer)
        and can_replace(src)
    ):
        definitions = dictionary().definitions
        technical = [
            f
            for f in facts
            if not (
                definitions.get(f["name"], {}).get("role") in {"brand", "maker", "organization"}
                and norm(f["value"]) == norm(brand)
            )
        ]
        alternative = compare(dict(src, brand=""), technical)
        if (
            alternative["accepted"]
            or alternative.get("relation") == "analogue"
            and alternative["pricing_eligibility"] == "reference_only"
        ):
            reason = f"Другой производитель. Требуется {brand}, у продавца {offer['brand'] or offer['manufacturer']}"
            return dict(
                alternative,
                accepted=False,
                relation="analogue",
                pricing_eligibility="reference_only",
                requires_confirmation=True,
                order_allowed=False,
                match_status="preliminary",
                reasons=[reason, *alternative.get("reasons", [])],
                differences=[reason, *alternative.get("differences", [])],
            )
    return result


def validate_tariff(card: dict, tariff: dict, region: str) -> None:
    if card.get("conflicts") or (card.get("tariff_decision") or {}).get("status") in {
        "unknown",
        "ambiguous",
    }:
        raise PriceUnavailable("Противоречат данные страницы")
    if tariff.get("restriction"):
        raise PriceUnavailable(tariff["restriction"])
    if tariff.get("availability") == "unavailable":
        raise PriceUnavailable("Товар недоступен")
    if not number(tariff.get("amount")):
        raise PriceUnavailable("На странице нет действующей цены")
    if not number(tariff.get("basis", "1")) or (
        tariff.get("pack") and not number(tariff["pack"].get("quantity"))
    ):
        raise PriceUnavailable("Не подтверждён размер тарифа или упаковки")
    if not tariff.get("unit"):
        raise PriceUnavailable("Не подтверждена единица тарифа")
    area = tariff.get("region") or card.get("region")
    if area and set(norm(area).split(" и ")).isdisjoint(norm(region).split(" и ")):
        raise PriceUnavailable("Подтверждена цена другого региона")


def _batch(job: dict, row: dict, card: dict, tariff: dict, region: str, check: dict) -> tuple:
    """Сопоставимость стоимости независима от решения о техническом соответствии."""
    validate_tariff(card, tariff, region)
    if tariff.get("region"):
        card = dict(card, region=tariff["region"])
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
    if tariff.get("pack"):
        identity.append(tariff["pack"])
    if tariff.get("seller"):
        identity.append(tariff["seller"])
    key = str(uuid5(UUID(str(job["id"])), fingerprint(identity)))
    version = str(uuid5(UUID(key), fingerprint([card["checked_at"], tariff])))
    observed = datetime.fromisoformat(card["checked_at"])
    price_unit = unit(tariff["unit"])
    seller = card.get("seller") if card.get("seller") != card["domain"] else None
    offer = dict(
        supplier_id=None,
        supplier_name=seller or "",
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
    if rate := number(card.get("cashless_rate")):
        # Условие продавца показываем отдельно. НДС уже мог быть приведён к базе сравнения.
        subtotal = Decimal(value["total"])
        if value["source_vat_mode"] == "excluded" and value["vat_basis"] == "with_vat":
            if number(value["vat_rate"]) == rate:
                value["conditional_total"] = value["total"]
                value["warnings"].append(
                    "Доплата при безналичном расчёте уже учтена в сумме с НДС."
                )
        elif value["source_vat_mode"] != "included":
            value["conditional_total"] = str(money(subtotal * (1 + rate / 100)))
            value["warnings"].append(
                f"До доплаты {subtotal} {value['currency']}. При применимости условия безналичной оплаты {value['conditional_total']} {value['currency']}."
            )
    if tariff.get("tier") and (value["unit_changed"] or unit(row["unit"]) != price_unit):
        raise PriceUnavailable("Не подтверждена единица порога")
    return value, key, version, seller, card, offer


def indicative_batch(
    job: dict, row: dict, card: dict, tariff: dict, region: str, check: dict
) -> dict:
    """Для закрытого списка и Excel, без изменения допуска к заказу или выбранной цены."""
    value, *_ = _batch(job, row, card, tariff, region, check)
    return {
        k: value[k]
        for k in (
            "purchase_price",
            "currency",
            "total",
            "supplier_quantity",
            "supplier_unit",
            "actual_quantity",
            "pack_size",
            "quantity_note",
            "excess_quantity",
            "price_date",
            "contract_price",
            "discount_percent",
            "retail_price",
            "unit_changed",
            "vat_basis",
            "vat_rate",
            "conditional_total",
            "warnings",
        )
        if k in value
    }


def quote(job: dict, row: dict, card: dict, tariff: dict, region: str, check: dict) -> dict:
    """Проверка количества и НДС выполняется тем же расчётом, что и для местного тарифа."""
    if not check.get("accepted") and check["pricing_eligibility"] != "reference_only":
        raise PriceUnavailable(" · ".join(check["reasons"][:3]) or "Не подтверждено исполнение")
    value, key, version, seller, card, offer = _batch(job, row, card, tariff, region, check)
    ref = (
        not seller
        or check["pricing_eligibility"] == "reference_only"
        or not card.get("region")
        or not tariff.get("availability")
        or card.get("surcharges")
    )
    warnings = [
        (seller or card["domain"]) + " · " + card["checked_at"],
        "Аналог" if check.get("relation") == "analogue" else "То же изделие",
        *check.get("reasons", []),
        *value["warnings"],
    ]
    if not seller:
        warnings.append("Наименование продавца не подтверждено, указан домен")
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
            supplier_name=seller,
            supplier_sku=card.get("sku"),
            product_name=card["name"],
            product_article=card.get("mpn") or card.get("sku"),
            product_mpn=card.get("mpn"),
            product_id=None,
            product_card_url=None,
            checked_at=card["checked_at"],
            source_description=seller or card["domain"],
            seller_domain=card["domain"],
            region=card.get("region"),
            region_mismatch=not card.get("region") and bool(region),
            conditional=not tariff.get("availability") or bool(card.get("surcharges")),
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
            raw_price=tariff["amount"],
            raw_unit=(
                f"{tariff['basis']} {tariff['unit']}"
                if offer["price_quantity"] != 1
                else tariff["unit"]
            ),
            web_offer_url=card["url"],
            verified=True,
        )
    )
