# app/domain/adl_offers.py
"""Исполнение из книг и акций АДЛ с раздельной историей условий."""

import re
from datetime import date
from decimal import Decimal

from app.domain.adl_models import product_model
from app.domain.adl_pricing import evaluate
from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary


def section_reason(section: str | None, title: str) -> str:
    """Основание для решения в отчёте повторного разбора."""
    prefix = " ".join((section or "").split())
    phrase = prefix.casefold()
    if not phrase:
        return "Нет достоверного раздела"
    if phrase in {"адл", "содержание", "специальные предложения"}:
        return "Служебная метка"
    if re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", " ".join(title.split()).casefold()):
        return "Уже в названии"
    return "Добавлен раздел"


def full_title(section: str | None, title: str) -> str:
    """Добавляем только отсутствующий товарный уровень, не меняя написание позиции."""
    if section and section_reason(section, title) == "Добавлен раздел":
        return f"{' '.join(section.split())} {title.lstrip()}"
    return title


def evaluated(
    terms: dict, rate: dict | None, day: date, quantity: Decimal = Decimal(1)
) -> tuple[dict, Decimal | None, str]:
    terms = {
        **terms,
        "rate": rate if (terms.get("base") or {}).get("currency") == "ADL_UE" else None,
    }
    result = evaluate(terms, quantity=quantity, day=day)
    chosen = result["chosen"]
    promo = bool(chosen and chosen.get("page"))
    label = "Спецпредложение без НДС" if promo else "Розничная цена без НДС"
    terms.update(
        chosen=chosen,
        price_date=result["stamp"][:10] or None,
        warning=result["warning"],
        reason=result["reason"],
        price_status_label=result["reason"] if not result["amount"] else None,
        price_labels={"price_without_vat": label, "retail_price": label},
    )
    return terms, result["amount"], result["status"]


def commercial_key(terms: dict) -> str:
    """Переоценка, перенос ссылки и повторное издание той же книги не меняют исходную цену."""
    fields = (
        "net",
        "currency",
        "formula",
        "status",
        "unit",
        "quantity",
        "suspended",
        "valid_until",
    )
    base = terms.get("base") or {}
    conditions = [
        {k: row.get(k) for k in (*fields, "stamp", "series", "code", "sku")}
        for row in terms.get("promos", [])
    ]
    return fingerprint([{k: base.get(k) for k in fields}, conditions])


def _terms(row: dict) -> dict:
    fields = (
        "series",
        "stamp",
        "url",
        "line_id",
        "unit",
        "status",
        "net",
        "currency",
        "quantity",
        "price_cell",
        "sheet",
        "formula",
        "formula_scope",
        "suspended",
        "valid_until",
        "page",
        "sku",
        "code",
        "gross_source",
        "lot_net",
        "kind",
        "received_at",
        "sha256",
    )
    return {k: row[k] for k in fields if row.get(k) is not None}


def _facts(attributes: dict) -> list:
    result = []
    for name, value in attributes.items():
        if value:
            fact, issue = dictionary().fact(name, str(value))
            result.append(dict(name=name, value=str(value), unit=None) if issue else fact)
    return result


def offer(product: dict, number: int, rate: dict | None, day: date) -> dict:
    base = product["base"]
    promos = product["promos"]
    primary = base or promos[0]
    terms, price, status = evaluated(
        dict(
            adl=True,
            retail_only=True,
            base=_terms(base) if base else None,
            promos=[_terms(p) for p in promos],
        ),
        rate,
        day,
    )
    unit = primary.get("unit")
    sku = primary.get("sku") or None
    attributes = dict(primary.get("attributes") or {})
    for label, field in (("Расход, м³/ч", "flow"), ("Напор, м", "head")):
        if primary.get(field):
            attributes[label] = primary[field]
    original = primary.get("display") or primary["name"]
    title = full_title(primary.get("sheet") or primary.get("pdf_section"), original)
    group = primary.get("sheet") or "Специальные предложения"
    category = ["АДЛ", group]
    if primary.get("group"):
        category.extend(primary["group"])
    values = dict(
        name=title,
        article=sku,
        mpn=sku,
        model=product_model(primary, product["bases"]),
        brand="АДЛ",
        configuration_key=product["key"],
        unit=unit,
        price_unit=unit,
        price_quantity=1,
        retail_price=price,
        price_without_vat=price,
        vat_mode="excluded",
        currency="RUB",
        price_flags={"retail_price": status},
        discount_included=False,
        category_path=category,
        info_url=(terms["chosen"] or primary)["url"],
        is_available_in_source=bool(base or price is not None),
    )
    # В наблюдении и проверке исполнения остаётся строка с уточнениями без общего заголовка.
    raw = dict(
        name=primary.get("item_display") or original,
        adl=True,
        unit=unit,
        param=_facts(attributes),
        source_terms=terms,
        origins=[_terms(p) for p in product["bases"]],
    )
    return dict(
        source_key=product["key"],
        primary=True,
        row=number,
        sheet="АДЛ",
        values=values,
        raw=raw,
        pricing=dict(purchase_price_field="retail_price", vat_mode="excluded", currency="RUB"),
    )
