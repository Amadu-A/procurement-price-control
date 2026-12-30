# app/infrastructure/database/catalog.py
"""Чтение каталога и управление поставщиками и источниками."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    Numeric,
    Text,
    and_,
    case,
    column,
    func,
    insert,
    or_,
    select,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.application.source_ports import SourceConnectionResult
from app.application.supplier_connections import (
    PRIMARY_SOURCE_NAME,
    SourceChange,
    connection_columns,
    robots_policy,
)
from app.application.supplier_enrichment import product_url
from app.application.supplier_profiles import vi_cabinet
from app.application.vi_openapi import ADAPTER, BASE, INN, KPP, MOSCOW
from app.domain import cnp, ldrf_pricing, metallservis, metallservis_pricing, ridan, valtec
from app.domain import currency as fx_rates
from app.domain.adl_offers import evaluated
from app.domain.catalog import normalized
from app.domain.catalog_characteristics import visible_attributes
from app.domain.fiztech_pricing import requested as thermometer_request
from app.domain.kpsr import KV, MATERIAL, characteristic
from app.domain.kpsr_request import FAMILY, requested_mark
from app.domain.kpsr_request import filters as valve_filters
from app.domain.ld_fittings import ld_source_key
from app.domain.source_schedule import PETROVICH, next_check
from app.domain.specification_quantities import number
from app.domain.xlsx_profile import GRANDFAR_PROFILE, KPSR_PROFILE, LD_PRIDE_PROFILE, normalize_unit
from app.infrastructure.database import catalog_stats as stats
from app.infrastructure.database import currencies, ldrf_registration
from app.infrastructure.database.active_offers import active_offer, current_source, offer_tables
from app.infrastructure.database.adl_registration import INN as ADL_INN
from app.infrastructure.database.catalog_cache import CatalogCache
from app.infrastructure.database.catalog_page import CatalogPages
from app.infrastructure.database.fiztech import named_products, thermometer_products
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.product_identity import canonical_id
from app.infrastructure.database.schema import (
    adl_files,
    agreements,
    jobs,
    manufacturers,
    mappings,
    observations,
    offers,
    operations,
    price_lists,
    products,
    requests,
    source_conflicts,
    sources,
    suppliers,
    versions,
)

_NEWINEX_PROFILE = "newinex_xlsx"
_QUOTE_COLUMNS = (
    "price_status",
    "source_terms",
    "price_without_vat",
    "retail_price",
    "wholesale_price",
    "listed_price",
    "vat_mode",
    "price_with_vat",
    "currency",
    "price_unit",
    "price_quantity",
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "payment_terms",
    "delivery_terms",
    "lead_time_days",
    "discount_included",
    "organization_guid",
    "project_code",
    "contract_guid",
    "valid_from",
    "valid_until",
    "vat_rate",
)


def like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def ld_fitting_products(keys):
    """Использует индекс ключа источника, сохраняя исходные варианты артикула на карточке."""
    return (
        select(offers.c.source_item_key, offers.c.product_id)
        .select_from(offer_tables())
        .where(
            sources.c.config["parser"].astext == LD_PRIDE_PROFILE,
            offers.c.source_item_key.in_(keys),
            active_offer(),
        )
    )


def undated_price(listed):
    """Момент получения и дата файла не подтверждают дату действия цены."""
    return and_(
        or_(
            sources.c.config["parser"].astext.in_(
                (GRANDFAR_PROFILE, _NEWINEX_PROFILE, "kipa_xlsx")
            ),
            sources.c.adapter == "ldrf",
        ),
        listed.c.price_date.is_(None),
    ).label("undated_price")


def price_observations(owner, at=None, *, specification=False, current_version=False):
    """Последняя исходная строка прайса и независимый ответ products на момент чтения."""
    raw = observations.c.original_payload
    conditions = [observations.c.offer_id == owner.c.id, observations.c.is_primary]
    if current_version:
        # В плане нельзя заимствовать фасовку даже из прежней версии этого предложения.
        conditions.extend(
            (
                observations.c.source_id == owner.c.source_id,
                observations.c.offer_version_id == owner.c.current_version_id,
            )
        )
    if at is not None:
        conditions.append(observations.c.observed_at <= at)
    else:
        conditions.append(observations.c.id >= owner.c.identity_from_item)
    listed = (
        select(
            price_lists.c.price_date,
            observations.c.source_id.label("observed_source"),
            price_lists.c.summary["published_on"].astext.label("published_on"),
            raw["edition"].astext.label("document_edition"),
            raw["pdf_pages"].label("pdf_pages"),
            price_lists.c.summary["price_region"].astext.label("price_region"),
            observations.c.observed_at.label("catalog_seen"),
            price_lists.c.received_at.label("catalog_received_at"),
            *[
                raw[k].astext.label("raw_" + k)
                for k in ("item_code", "available_quantity", "lead_time_days")
            ],
            raw["_pricing"]["purchase_price_field"].astext.label("purchase_price_field"),
            # Переиздание книги без смены цены остаётся наблюдением той же версии.
            case(
                (raw["source_terms"]["adl"].astext == "true", raw["source_terms"]),
                (raw["source_terms"]["ridan"].astext == "true", raw["source_terms"]),
            ).label("adl_terms"),
            *(
                [
                    raw["_pricing"]["vat_by_field"].label("vat_by_field"),
                    raw["param"].label("catalog_parameters"),
                    raw["unit"].astext.label("source_unit"),
                ]
                if specification
                else []
            ),
        )
        .select_from(
            observations.join(price_lists, price_lists.c.id == observations.c.price_list_id)
        )
        .where(
            *conditions,
            observations.c.price_list_id.is_not(None),
            *([observations.c.source_id == owner.c.source_id] if at is None else []),
        )
        .order_by(
            *(
                [(observations.c.offer_version_id == versions.c.id).desc()]
                if at is not None
                else []
            ),
            observations.c.id.desc(),
        )
        .limit(1)
        .correlate_except(observations, price_lists)
        .lateral()
    )
    api = (
        select(
            observations.c.observed_at.label("quote_seen"),
            raw["quote_region_id"].astext.label("quote_region"),
            raw["products"]["deliveryDates"].label("delivery_dates"),
            raw["products"]["productCode"].astext.label("quote_article"),
            *(
                [
                    raw["products"]["unit"].astext.label("quote_unit"),
                    raw["products"]["technicalSpecifications"].label("quote_parameters"),
                ]
                if current_version
                else []
            ),
            raw["products"]["prices"]["price"].astext.label("observed_wholesale"),
            *(
                [
                    raw["products"]["sku"].astext.label("quote_sku"),
                    raw["products"]["prices"]["basePrice"].astext.label("observed_retail"),
                ]
                if specification
                else []
            ),
        )
        .where(*conditions, raw.has_key("products"))
        .order_by(observations.c.observed_at.desc(), observations.c.id.desc())
        .limit(1)
        .correlate_except(observations)
        .lateral()
    )
    return listed, api


def currency_columns():
    return (
        suppliers.c.inn.label("supplier_inn"),
        sources.c.code.label("series"),
        sources.c.config["parser"].astext.label("parser_profile"),
    )


class CurrentPrices:
    """Единственный снимок курса на выдачу, включая открытую карточку и партии подбора."""

    def __init__(
        self, conn: AsyncConnection, snapshot: dict | None = None, target: str = "RUB"
    ) -> None:
        self.conn = conn
        self.day = date.fromisoformat(snapshot["day"]) if snapshot else currencies.today()
        self.target = target
        self.rate = snapshot
        self.loaded = snapshot is not None

    async def current(
        self, row: dict, prefix: str = "", *, quantity: Decimal | None = Decimal(1)
    ) -> dict:
        terms = row.pop("adl_terms", None) or row.get(prefix + "source_terms")
        details = row.get("source_details") or {}
        if (terms or {}).get("metallservis"):
            # Новая раскладка ячеек обновляется независимо от коммерческой версии.
            terms = details.get("metallservis") or terms
        if details.get("profile") == _NEWINEX_PROFILE and details.get("newinex"):
            # Статус, координаты и дата файла могут обновиться при прежнем тарифе.
            # История читает собственные условия версии, не проходя через current().
            terms = row[prefix + "source_terms"] = details["newinex"]
        if (terms or {}).get("ridan") or (terms or {}).get("metallservis"):
            # Единая поставка содержит прайсы с разными датами и без даты.
            stamp = (terms.get("book_time") or "")[:10] or terms.get("price_date")
            row[prefix + "source_terms"] = terms
            row["price_date"] = date.fromisoformat(stamp) if stamp else None
            if "published_on" in row:
                row["published_on"] = stamp
            if "undated_price" in row:
                row["undated_price"] = not stamp
        if details.get("profile") == "valtec_public":
            row[prefix + "source_terms"] = dict(
                terms or {}, price_date=details.get("edition"), public_note=valtec.LIMITATION
            )
            if "published_on" in row:
                row["published_on"] = details.get("edition")
            terms = row[prefix + "source_terms"]
        rule = fx_rates.rule(row, prefix)
        if not rule or (rule != "adl" and self.target != "RUB"):
            return row
        if rule == "unspecified":
            return fx_rates.evaluate(row, self.day, None, prefix)
        if not self.loaded:
            self.rate = await currencies.rate_for(self.conn, self.day)
            self.loaded = True
        if rule != "adl":
            return fx_rates.evaluate(row, self.day, self.rate, prefix)
        terms, amount, status = evaluated(terms, self.rate, self.day, quantity)
        row[prefix + "source_terms"] = terms
        row[prefix + "price_status"] = status
        row[prefix + "retail_price"] = row[prefix + "price_without_vat"] = amount
        stamp = terms.get("price_date")
        row["price_date"] = date.fromisoformat(stamp) if stamp else None
        if "published_on" in row:
            row["published_on"] = stamp
        return row


# Совместимость с проверками прежних изданий АДЛ.
AdlPrices = CurrentPrices


_METAL_UNIT = r"(?:т|теор\.т|кг|тыс\.шт|шт|м|м2|км|уп)"


def metallservis_products(q: str):
    """Поиск размера без включения служебного ключа или варианта в название."""
    if not re.search(rf"\d|(?:^|\s){_METAL_UNIT}$", q, re.I):
        return None
    # Ограничиваем поиск индексом активных предложений (source_id, product_id).
    metal = (
        select(sources.c.id)
        .join_from(sources, suppliers, suppliers.c.id == sources.c.supplier_id)
        .where(sources.c.adapter == "metallservis", suppliers.c.archived_at.is_(None))
    )
    details = offers.c.source_details
    name = offers.c.original_name
    label = details["label"].astext
    unit = details["unit"].astext
    condition = func.concat_ws(" ", name, label, unit).ilike(like(q))
    # «Ст3 н/обр 2 мм» и «Ст3 н/обр Толщина 2 мм» должны находить один
    # вариант. Проверяем число целиком, не принимаем 12 или 0,2 за 2.
    size = re.fullmatch(rf"(?:(.+?)\s+)?(\d+(?:[.,]\d+)?)\s*мм(?:\s+({_METAL_UNIT}))?", q, re.I)
    if size:
        value = size[2].replace(",", ".") + " мм"
        dimension = func.replace(label, ",", ".")
        exact = or_(dimension.ilike(value), dimension.ilike("% " + value))
        if size[3]:
            exact = and_(exact, unit.ilike(size[3]))
        if size[1]:
            exact = and_(exact, or_(name.ilike(like(size[1])), condition))
        condition = exact
    return select(offers.c.product_id).where(
        offers.c.source_id.in_(metal),
        offers.c.is_available_in_source.is_(True),
        offers.c.current_version_id.is_not(None),
        condition,
    )


def newinex_products(q: str):
    """Поиск по одному проверенному параметру предложения, включая общие карточки."""
    query = " ".join(q.casefold().split()).removeprefix("newinex ")
    if " " not in query:
        return None
    # Десятичная запятая при вводе числа, но без подмены символов в артикуле.
    query = re.sub(r"(?<!\S)(\d+),(?=\d)", r"\1.", query)
    # Раскрываем только параметры действующих строк профиля. Исходные спорные
    # значения, комментарии и цены в поисковый текст не попадают.
    series = (
        select(sources.c.id)
        .join_from(sources, suppliers, suppliers.c.id == sources.c.supplier_id)
        .where(
            sources.c.config["parser"].astext == _NEWINEX_PROFILE,
            suppliers.c.archived_at.is_(None),
            current_source(),
        )
    )
    current = (
        select(offers.c.product_id, offers.c.source_details["params"].label("params"))
        .where(
            offers.c.source_id.in_(series),
            offers.c.is_available_in_source.is_(True),
            offers.c.current_version_id.is_not(None),
        )
        .cte("newinex_current")
        .prefix_with("MATERIALIZED")
    )
    params = current.c.params
    array = case((func.jsonb_typeof(params) == "array", params))
    facts = func.jsonb_array_elements(array).table_valued(column("value", JSONB))
    name, value, unit = (facts.c.value[key].astext for key in ("name", "value", "unit"))
    match = (
        select(1)
        .select_from(facts)
        .where(
            or_(
                func.lower(func.concat_ws(" ", name, value, unit)) == query,
                func.lower(func.concat_ws(" ", name, value)) == query,
                func.lower(func.concat_ws(" ", value, unit)) == query,
            )
        )
    )
    return select(current.c.product_id).where(match.exists())


def valve_products(q):
    """Ищет характеристики только внутри источников регулирующей арматуры."""
    family = FAMILY.search(q)
    fields = valve_filters(q)
    # Свободная фраза о другом изделии не должна превращаться в выборку
    # всей арматуры только из-за упоминания стали или диаметра.
    if not fields or (
        not family
        and not re.fullmatch(
            r"(?:серия\s*\d+|(?:DN|Ду|PN|Ру)\s*\d+|[\d.,]+\s*(?:МПа|°[CС]|[ВV])?|(?:класс(?: герметичности)?\s*)?(?:IV|[АA]/VI)|"
            r"СЧ|СТ|НЖ|ВЧ|1F|(?:REGADA\s*)?ST\s*(?:mini|0(?:\.1)?|[12])|REGADA|DAV(?:-\d+)?|TW-\d+|Катрабел|HW|ПЭК|МИМ\s*\d+|"
            r"(?:тр[её]хпозиционное|аналоговое)(?: управление)?|под привод)",
            q,
            re.I,
        )
        and q.casefold() not in {v.casefold() for v in MATERIAL.values()}
    ):
        return None
    attrs = products.c.attributes["characteristics"]
    stmt = (
        select(offers.c.product_id)
        .select_from(offer_tables())
        .where(sources.c.config["parser"].astext == KPSR_PROFILE, active_offer())
    )
    if family:
        stmt = stmt.where(offers.c.original_name.ilike(like(family[1])))
    complete = requested_mark(q)
    if not complete and family and re.search(r"\d-\w", q):
        return stmt.where(attrs.cast(Text).ilike(like(q.strip())))
    for name, value in fields:
        if complete and name == KV:
            stmt = stmt.where(
                or_(attrs.contains([characteristic(name, value)]), ~attrs.contains([{"name": KV}]))
            )
            continue
        if complete and name == "Климатическое исполнение" and value.startswith("У"):
            stmt = stmt.where(
                or_(
                    attrs.contains([characteristic(name, value)]),
                    attrs.contains([characteristic(name, "У")]),
                )
            )
            continue
        if name == "Тип управления":
            stmt = stmt.where(
                or_(
                    attrs.contains([characteristic(name, value)]),
                    attrs.contains([characteristic(name, "Трёхпозиционное / Аналоговое")]),
                )
            )
        else:
            stmt = stmt.where(attrs.contains([characteristic(name, value)]))
    return stmt


def price_options(row, prefix="") -> list[dict]:
    """Готовит цены с датой и единицей соответствующего наблюдения."""

    def value(key):
        return row.get(prefix + key)

    vi = row.get("source_kind") == "openapi"
    source_terms = value("source_terms") or {}
    is_ridan = source_terms.get("ridan")
    document_date = source_terms.get("price_date")
    listed_date = (
        (row.get("catalog_seen") if prefix == "terms_" else None)
        or row.get("price_date")
        or row.get("catalog_seen")
        or value("created_at")
    )
    api_date = row.get("quote_seen") if vi else listed_date
    choices = []

    def add(key, label, when, *, unit=True, tax=True, amount=None):
        if amount is None:
            amount = value(key)
        if amount is None:
            return
        if not isinstance(amount, Decimal):
            amount = number(amount)
        if amount is None or not amount.is_finite() or amount <= 0:
            return
        if document_date:
            when = date.fromisoformat(document_date)
        elif is_ridan or source_terms.get("newinex"):
            when = None
        elif source_terms.get("metallservis"):
            when = row.get("price_date")
        elif prefix == "terms_" and "confirmed_" + key in row:
            when = row["confirmed_" + key]
        currency = (source_terms.get("currency_by_field") or {}).get(key, value("currency"))
        if is_ridan and not currency and source_terms.get("original_currency") == "у.е.":
            # Только подпись исходной суммы. Валюта для расчёта остаётся неопределённой.
            currency = "у.е."
        fx = fx_rates.selected(source_terms, key)
        if (
            vi
            and key in {"wholesale_price", "retail_price"}
            and (row.get("quote_region") != MOSCOW or currency != "RUB")
        ):
            currency = None
        mode = (source_terms.get("vat_by_field") or {}).get(
            key, value("vat_mode") if tax else "unknown"
        )
        note = []
        if is_ridan and source_terms.get("warning"):
            note.append(source_terms["warning"])
        label = (source_terms.get("price_labels") or {}).get(key, label)
        if fx:
            if fx.get("rule") in {"kipa", "madas"}:
                label = (
                    "Оценка по курсу ЦБ · с НДС"
                    if currency == "RUB"
                    else "Цена в прайсе с НДС · нет курса ЦБ"
                )
            else:
                label += " · " + ("оценка по ЦБ" if currency == "RUB" else "нет курса ЦБ")
            note.append(fx.get("assessment") or source_terms.get("assessment") or "")
            mode = fx.get("vat_mode", mode)
        if assumption := source_terms.get("currency_assumption"):
            note.append(assumption)
        if source_terms.get("source_currency") and not currency:
            note.append("Не подтверждён курс условной единицы")
        if not currency:
            note.append("Валюта не указана")
        if isinstance(mode, dict):
            mode = mode.get("vat_mode")
        if mode in (None, "unknown") and key not in {"price_with_vat", "price_without_vat"}:
            if value("vat_rate") is not None:
                note.append("Включение НДС не указано")
            else:
                if not currency and note == ["Валюта не указана"]:
                    note = ["Валюта и НДС не указаны"]
                elif not fx:
                    note.append("НДС не указан")
        elif key not in {"price_with_vat", "price_without_vat"} and mode in (
            "included",
            "excluded",
            "no_vat",
        ):
            note.append("С НДС" if mode == "included" else "Без НДС")
        if source_terms.get("public_note"):
            label = "Публичная цена VALTEC"
            note = [source_terms["public_note"], *note] if fx else [source_terms["public_note"]]
        unconfirmed = (source_terms.get("cnp") or is_ridan) and source_terms.get(
            "unconfirmed_price_unit"
        )
        if unconfirmed:
            unit = False
        choices.append(
            {
                "field": key,
                "label": label,
                **({"unconfirmed_price_unit": True} if unconfirmed else {}),
                **({"valuation": fx} if fx else {}),
                "amount": amount,
                "date": when,
                "currency": currency,
                "note": " · ".join(note),
                "secondary": None,
                "unit": value("price_unit") if unit else None,
                "quantity": value("price_quantity") if unit else None,
            }
        )

    if source_terms.get("metallservis"):
        # Набор опубликованных сумм тот же, что и при ручном выборе в спецификации.
        offer = {"source_terms": source_terms, "offer_id": row.get("offer_id") or row.get("id")}
        for rate in metallservis_pricing.options(offer):
            add("price_with_vat", "Цена с НДС", listed_date, amount=rate["amount"])
            choices[-1].update(tariff_id=rate["id"], basis=rate["basis"])
        return choices

    if source_terms.get("ldrf"):
        confirmed = not source_terms.get("unconfirmed_price_unit")
        for key, amount in ldrf_pricing.tariffs(source_terms).items():
            add(key, ldrf_pricing.LABELS[key], row.get("price_date"), amount=amount, unit=confirmed)
            choices[-1]["unconfirmed_price_unit"] = not confirmed
        return choices

    if source_terms.get("newinex"):
        # У РРЦ есть технический дубль в listed_price. OEM остаётся справочной
        # суммой в условиях предложения, в том числе при пустой основной цене.
        if source_terms.get("retail_only"):
            add("retail_price", "РРЦ", listed_date)
        else:
            add("listed_price", "Прайс", listed_date)
        return choices

    region_ok = not vi or bool(api_date and row.get("quote_region") == row.get("region_id"))
    if region_ok:
        add(
            "wholesale_price",
            "Оптовая цена",
            api_date,
            tax=not vi and row.get("purchase_price_field") == "wholesale_price",
        )
    add("price_with_vat", "Цена с НДС", listed_date)
    add("price_without_vat", "Цена без НДС", listed_date)
    if choices and choices[0]["field"] == "price_with_vat" and not source_terms.get("valuations"):
        choices[0]["secondary"] = value("price_without_vat")

    def same_source(left: str, right: str) -> bool:
        if value(left) is None or value(left) != value(right):
            return False
        by_field = source_terms.get("currency_by_field") or {}
        if is_ridan and by_field.get(left, value("currency")) != by_field.get(
            right, value("currency")
        ):
            return False
        rates = source_terms.get("valuations") or {}
        if left not in rates and right not in rates:
            return True
        return all(
            rates.get(left, {}).get(k) == rates.get(right, {}).get(k)
            for k in ("original", "currency")
        )

    listed_alias = (
        (
            is_ridan
            or document_date
            or source_terms.get("single_gross_price")
            or source_terms.get("valuation")
        )
        and value("vat_mode") == "included"
        and same_source("listed_price", "price_with_vat")
    ) or (
        (is_ridan or source_terms.get("valuations"))
        and value("vat_mode") == "excluded"
        and same_source("listed_price", "price_without_vat")
    )
    if not listed_alias:
        add("listed_price", "Цена каталога" if vi else "Цена по прайсу", listed_date, unit=not vi)
    if region_ok and not (
        source_terms.get("retail_only")
        and choices
        and same_source(choices[0]["field"], "retail_price")
    ):
        add(
            "retail_price",
            "Розничная цена",
            api_date,
            tax=not vi
            and (bool(source_terms) or row.get("purchase_price_field") == "retail_price"),
        )
    for label, raw in (source_terms.get("additional_prices") or {}).items():
        if amount := number(raw):
            add(label, label, listed_date, amount=amount)
    if source_terms.get("valuations"):
        choices.sort(key=lambda q: q["currency"] != "RUB")
    return choices


def quote(row, prefix: str = "", *, choices: list[dict] | None = None) -> dict:
    if choices is None:
        choices = price_options(row, prefix)
    terms = row.get(prefix + "source_terms") or {}
    if terms.get("metallservis"):
        # Порядок обхода ячеек не задаёт приоритет тарифа.
        note = metallservis_pricing.caption(terms)
        if terms.get("check_size"):
            note += " · проверьте размер"
        if len(choices) == 1:
            return {**choices[0], "note": note}
        return {
            "label": "Выберите цену в спецификации" if choices else "Цена требует уточнения",
            "amount": None,
            "secondary": None,
            "currency": row.get(prefix + "currency"),
            "unit": row.get(prefix + "price_unit"),
            "quantity": row.get(prefix + "price_quantity"),
            "note": note,
        }
    if choices:
        return choices[0]
    return {
        "label": terms.get("price_status_label")
        or (
            "По запросу" if row.get(prefix + "price_status") == "on_request" else "Цена не указана"
        ),
        "amount": None,
        "secondary": None,
        "unit": None,
        "quantity": None,
        "currency": None,
        "note": (terms.get("warning") or "") if terms.get("ridan") else "",
    }


class Catalog:
    def __init__(
        self, engine: AsyncEngine, stats_interval: int, choices_ttl: int, timezone: str
    ) -> None:
        self.timezone = timezone
        self.engine = engine
        self.reader = engine.execution_options(isolation_level="REPEATABLE READ")
        self.cache = CatalogCache(engine)
        self.stats_interval, self.choices_ttl = stats_interval, choices_ttl
        self.pages = CatalogPages()

    async def supplier_choices(self):
        return (await self.directory())[0]

    async def personal_buyers(self) -> list[dict]:
        """Показываем операторам только настроенные идентификаторы покупателей."""
        guid = sources.c.config["recipient_organization_guid"].astext
        return await self.rows(
            select(guid.label("guid"))
            .join_from(sources, suppliers, sources.c.supplier_id == suppliers.c.id)
            .where(
                suppliers.c.archived_at.is_(None),
                sources.c.config["parser"].astext == "lotar_xlsx",
                guid.is_not(None),
            )
            .distinct()
            .order_by(guid)
        )

    async def source_choices(self):
        return (await self.directory())[1]

    async def makers(self) -> list[dict]:
        return (await self.directory())[2]

    async def directory(self):
        async def load():
            statements = (
                select(suppliers.c.id, suppliers.c.name)
                .where(suppliers.c.archived_at.is_(None))
                .order_by(suppliers.c.name)
                .limit(200),
                select(
                    sources.c.id,
                    sources.c.name,
                    sources.c.kind,
                    sources.c.config["parser"].astext.label("parser"),
                    sources.c.supplier_id,
                    (sources.c.url.is_not(None) & sources.c.enabled).label("online"),
                )
                .order_by(sources.c.name)
                .limit(300),
                select(manufacturers.c.id, manufacturers.c.name)
                .order_by(manufacturers.c.name)
                .limit(300),
            )
            async with self.reader.connect() as conn:
                return [
                    [dict(row) for row in (await conn.execute(query)).mappings()]
                    for query in statements
                ]

        return await self.cache.get("directory", self.choices_ttl, load)

    async def header(self) -> dict:
        async with self.engine.connect() as conn:
            return await stats.snapshot(conn, self.stats_interval)

    async def offer_counts(self):
        async with self.engine.connect() as conn:
            return stats.sellers(await stats.exact(conn))

    async def supplier_list(self, query: str = "") -> list[dict]:
        async with self.engine.connect() as conn:
            snapshot = await stats.snapshot(conn, self.stats_interval, include_sellers=True)
            counts = (
                stats.sellers(snapshot)
                if snapshot["per_supplier"] is not None
                else await stats.live_sellers(conn)
            )
        terms = (
            select(func.count())
            .where(
                agreements.c.supplier_id == suppliers.c.id,
            )
            .correlate(suppliers)
            .scalar_subquery()
        )
        enabled = (
            select(sources.c.id)
            .where(
                sources.c.supplier_id == suppliers.c.id,
                sources.c.enabled.is_(True),
                sources.c.url.is_not(None),
                sources.c.connection_ok.is_(True),
            )
            .correlate(suppliers)
            .exists()
        )
        async with self.engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(
                            suppliers,
                            terms.label("agreement_count"),
                            enabled.label("online"),
                        )
                        .where(
                            suppliers.c.archived_at.is_(None),
                            or_(
                                suppliers.c.name.ilike(like(query)),
                                suppliers.c.inn.ilike(like(query)),
                            ),
                        )
                        .order_by(suppliers.c.name)
                        .limit(200)
                    )
                )
                .mappings()
                .all()
            )
            same_file = func.row_number().over(
                partition_by=(price_lists.c.source_id, price_lists.c.path),
                order_by=(price_lists.c.accepted_at.desc(), price_lists.c.id),
            )
            newinex = sources.c.config["parser"].astext == _NEWINEX_PROFILE
            files = (
                select(
                    price_lists.c.id,
                    price_lists.c.filename,
                    price_lists.c.price_date,
                    case((newinex, price_lists.c.summary["newinex_file_date"].astext)).label(
                        "newinex_file_date"
                    ),
                    case(
                        (
                            newinex,
                            func.coalesce(
                                price_lists.c.summary["newinex_file_year"].astext,
                                price_lists.c.summary["year_in_filename"].astext,
                            ),
                        )
                    ).label("newinex_file_year"),
                    price_lists.c.source_id,
                    sources.c.supplier_id,
                    price_lists.c.accepted_at,
                    same_file.label("file_rank"),
                )
                .join(sources, sources.c.id == price_lists.c.source_id)
                .where(
                    price_lists.c.path.is_not(None),
                    sources.c.supplier_id.in_([r["id"] for r in rows]),
                )
                .subquery()
            )
            rank = func.row_number().over(
                partition_by=files.c.source_id,
                order_by=(files.c.accepted_at.desc(), files.c.id),
            )
            distinct_files = (
                select(files, rank.label("rank")).where(files.c.file_rank == 1).subquery()
            )
            snapshots = (
                (
                    await conn.execute(
                        select(distinct_files)
                        .where(distinct_files.c.rank <= 2)
                        .order_by(distinct_files.c.accepted_at.desc(), distinct_files.c.id)
                    )
                )
                .mappings()
                .all()
            )
            by_supplier = {}
            for row in snapshots:
                by_supplier.setdefault(row["supplier_id"], []).append(dict(row))
            # Общий ADL.json описывает публикацию. У каждой серии свой принятый оригинал.
            originals = await conn.execute(
                select(
                    adl_files.c.id,
                    adl_files.c.item["filename"].astext.label("filename"),
                    adl_files.c.item["stamp"].astext.label("stamp"),
                    adl_files.c.source_id,
                    sources.c.supplier_id,
                    adl_files.c.accepted_at,
                )
                .join(sources, sources.c.id == adl_files.c.source_id)
                .where(
                    sources.c.supplier_id.in_([r["id"] for r in rows]),
                    adl_files.c.is_current,
                    adl_files.c.accepted_at.is_not(None),
                    adl_files.c.path.is_not(None),
                )
                .order_by(adl_files.c.series)
            )
            for original in originals.mappings():
                file = dict(original)
                file["price_date"] = date.fromisoformat(file.pop("stamp")[:10])
                by_supplier.setdefault(file["supplier_id"], []).append(file)
            return [
                {**r, "offer_count": counts.get(r["id"], 0), "files": by_supplier.get(r["id"], [])}
                for r in rows
            ]

    async def change_supplier(
        self,
        values: dict,
        actor: str,
        ident: UUID | None = None,
        *,
        primary: SourceChange | None = None,
    ) -> dict:
        if ident is None:
            ident_new = uuid4()
            slug = values.get("slug") or f"supplier-{ident_new.hex}"
            statement = insert(suppliers).values(**{**values, "id": ident_new, "slug": slug})
        else:
            statement = (
                update(suppliers)
                .where(suppliers.c.id == ident)
                .values(
                    **values,
                    updated_at=func.now(),
                )
            )
        async with self.engine.begin() as conn:
            row = (await conn.execute(statement.returning(suppliers))).mappings().one_or_none()
            if row is None:
                raise NotFound("Поставщик не найден")
            if (
                ident is not None
                and "inn" in values
                and row["inn"] != ADL_INN
                and await conn.scalar(
                    select(sources.c.id).where(
                        sources.c.supplier_id == ident, sources.c.adapter == "adl"
                    )
                )
            ):
                raise Conflict("У поставщика с подключёнными прайсами АДЛ нельзя изменить ИНН")
            if (
                ident is not None
                and {"inn", "kpp"} & values.keys()
                and (row["inn"], row["kpp"]) != (ldrf_registration.INN, ldrf_registration.KPP)
                and await conn.scalar(
                    select(sources.c.id).where(
                        sources.c.supplier_id == ident, sources.c.adapter == "ldrf"
                    )
                )
            ):
                raise Conflict(
                    "У поставщика с подключённым прайсом ТД ЛД нельзя изменить ИНН и КПП"
                )
            if (
                ident is not None
                and {"inn", "kpp"} & values.keys()
                and (row["inn"], row["kpp"]) != (cnp.INN, cnp.KPP)
                and await conn.scalar(
                    select(sources.c.id)
                    .where(sources.c.supplier_id == ident, sources.c.adapter == "cnp")
                    .limit(1)
                )
            ):
                raise Conflict(
                    "У поставщика с подключёнными прайсами CNP нельзя изменить ИНН и КПП"
                )
            if (
                ident is not None
                and {"inn", "kpp"} & values.keys()
                and (row["inn"], row["kpp"]) != (ridan.INN, ridan.KPP)
                and await conn.scalar(
                    select(sources.c.id).where(
                        sources.c.supplier_id == ident, sources.c.adapter == "ridan"
                    )
                )
            ):
                raise Conflict("У поставщика с прайсами Ридан нельзя изменить ИНН и КПП")
            if (
                ident is not None
                and {"inn", "kpp"} & values.keys()
                and (row["inn"], row["kpp"]) != (metallservis.INN, metallservis.KPP)
                and await conn.scalar(
                    select(sources.c.id).where(
                        sources.c.supplier_id == ident, sources.c.adapter == "metallservis"
                    )
                )
            ):
                raise Conflict("У поставщика с прайсами МЕТАЛЛСЕРВИС нельзя изменить ИНН и КПП")
            if primary:
                active = await self.main_source(conn, row["id"])
                if active is not None and active["id"] != primary.source_id:
                    raise Conflict("Основной прайс уже настроен. Откройте карточку заново")
                await self.write_source(conn, row["id"], "main", primary, actor)
            await log(conn, "supplier_update", actor, "succeeded", supplier_id=row["id"])
        return dict(row)

    async def source_list(
        self, supplier_id: UUID | None = None, *, supplier_ids: list[UUID] | None = None
    ) -> list[dict]:
        stmt = select(
            *(column for column in sources.c if column.name != "auth_credentials_encrypted"),
            sources.c.auth_credentials_encrypted.is_not(None).label("password_saved"),
            select(func.max(price_lists.c.accepted_at))
            .where(price_lists.c.source_id == sources.c.id, price_lists.c.is_current)
            .correlate(sources)
            .scalar_subquery()
            .label("accepted_at"),
            select(price_lists.c.summary["kipa"])
            .where(price_lists.c.source_id == sources.c.id, price_lists.c.is_current)
            .correlate(sources)
            .scalar_subquery()
            .label("kipa"),
        ).order_by(sources.c.name)
        if supplier_id is not None:
            stmt = stmt.where(sources.c.supplier_id == supplier_id)
        if supplier_ids is not None:
            return await self.rows(stmt.where(sources.c.supplier_id.in_(supplier_ids)))
        return await self.rows(stmt.limit(300))

    async def latest_source_jobs(self, source_ids) -> list[dict]:
        return await self.rows(
            select(
                jobs.c.id,
                jobs.c.source_id,
                jobs.c.status,
                jobs.c.progress,
                jobs.c.error,
                jobs.c.created_at,
            )
            .where(jobs.c.source_id.in_(source_ids))
            .distinct(jobs.c.source_id)
            .order_by(jobs.c.source_id, jobs.c.created_at.desc())
        )

    async def online_source_ids(self) -> list[UUID]:
        """Перечисляет адресные источники действующих поставщиков для настройки профилей."""
        rows = await self.rows(
            select(sources.c.id)
            .join(suppliers, suppliers.c.id == sources.c.supplier_id)
            .where(sources.c.url.is_not(None), suppliers.c.archived_at.is_(None))
        )
        return [r["id"] for r in rows]

    async def get_source(self, ident: UUID) -> dict:
        rows = await self.rows(select(sources).where(sources.c.id == ident))
        if not rows:
            raise NotFound("Источник не найден")
        return rows[0]

    @staticmethod
    async def main_source(conn, supplier_id: UUID) -> dict | None:
        row = (
            (
                await conn.execute(
                    select(sources).where(
                        sources.c.supplier_id == supplier_id,
                        sources.c.code == "main",
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(row) if row else None

    async def primary_source(self, supplier_id: UUID) -> dict | None:
        async with self.engine.connect() as conn:
            return await self.main_source(conn, supplier_id)

    async def record_connection(self, source: dict, result: SourceConnectionResult) -> bool:
        async with self.engine.begin() as conn:
            ident = await conn.scalar(
                update(sources)
                .where(
                    sources.c.id == source["id"],
                    sources.c.revision == source["revision"],
                    or_(
                        sources.c.connection_checked_at.is_(None),
                        sources.c.connection_checked_at <= result.checked_at,
                    ),
                )
                .values(**connection_columns(result))
                .returning(sources.c.id)
            )
            return ident is not None

    async def change_source(
        self,
        change: SourceChange,
        actor: str,
        *,
        supplier_id: UUID,
        code: str | None = None,
    ) -> dict:
        async with self.engine.begin() as conn:
            if change.source_id is None:
                locked = await conn.scalar(
                    select(suppliers.c.id).where(suppliers.c.id == supplier_id).with_for_update()
                )
                if not locked:
                    raise NotFound("Поставщик не найден")
                if (code or "main") == "main":
                    main = await self.main_source(conn, supplier_id)
                    if main is None:
                        code = "main"
                    elif code == "main" and self.is_placeholder(main):
                        change = SourceChange(change.values, main["id"], main["revision"])
            return await self.write_source(conn, supplier_id, code, change, actor)

    @staticmethod
    def is_placeholder(row: dict) -> bool:
        return (
            row["revision"] == 1
            and row["name"] == PRIMARY_SOURCE_NAME
            and row["adapter"] == "generic"
            and row["kind"] == "xlsx"
            and not row["url"]
            and not row["enabled"]
            and not row["config"]
            and not row["full_catalog"]
            and not row["auth_required"]
        )

    async def write_source(self, conn, supplier_id, code, change: SourceChange, actor: str) -> dict:
        values = dict(change.values)
        if values.get("kind") == "openapi":
            await self.check_vi_supplier(conn, supplier_id)
        previous_policy = robots_policy({})
        if change.source_id is None:
            managed = await conn.scalar(
                select(sources.c.adapter)
                .where(
                    sources.c.supplier_id == supplier_id,
                    sources.c.adapter.in_(
                        ("fiztech", "adl", "ldrf", "cnp", "ridan", "metallservis")
                    ),
                )
                .limit(1)
            )
            if managed == "adl":
                raise Conflict("Все прайсы АДЛ обновляются через один существующий источник")
            if managed == "fiztech":
                raise Conflict("У ФИЗТЕХ выберите одну из четырёх существующих серий")
            if managed == "ldrf" or code == ldrf_registration.CODE:
                raise Conflict("У ТД ЛД один управляемый источник прайса и остатков")
            if managed == "cnp" or code in cnp.TITLES:
                raise Conflict("Оборудование и ЗИП CNP обновляются через общий источник")
            if managed == "ridan" or code == "ridan" or values.get("adapter") == "ridan":
                raise Conflict("Все прайсы Ридан обновляются через один существующий источник")
            if "metallservis" in (managed, code, values.get("adapter")):
                raise Conflict("У МЕТАЛЛСЕРВИС один источник для всего московского архива")
            ident = uuid4()
            if values.get("refresh_interval_hours"):
                values["next_refresh_at"] = next_check(values, datetime.now(UTC), self.timezone)
            statement = insert(sources).values(
                id=ident,
                supplier_id=supplier_id,
                code=code or f"price-{ident.hex}",
                **values,
            )
        else:
            row = (
                (
                    await conn.execute(
                        select(sources)
                        .where(
                            sources.c.id == change.source_id,
                            sources.c.supplier_id == supplier_id,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise NotFound("Источник не найден")
            if row["revision"] != change.revision:
                raise Conflict("Настройки источника изменились. Откройте карточку заново")
            previous_policy = robots_policy(row["config"])
            values = {key: value for key, value in values.items() if row[key] != value}
            if row["adapter"] == "cnp" and row["code"] != cnp.RETAIL:
                raise Conflict("Расписание ЗИП задаётся в общем источнике CNP")
            if row["adapter"] in {"ldrf", "cnp", "ridan", "metallservis"} and values:
                name = {
                    "cnp": "CNP",
                    "ldrf": "ТД ЛД",
                    "ridan": "Ридан",
                    "metallservis": "МЕТАЛЛСЕРВИС",
                }[row["adapter"]]
                if values.keys() - {"refresh_interval_hours", "refresh_time", "refresh_weekday"}:
                    raise Conflict(f"Для {name} можно изменить только расписание")
                if await conn.scalar(
                    select(jobs.c.id).where(
                        jobs.c.source_id == row["id"], jobs.c.status.in_(("queued", "running"))
                    )
                ):
                    raise Conflict(
                        f"Дождитесь завершения обновления {name} перед сменой расписания"
                    )
            schedule = {**row, **values}
            hours = schedule["refresh_interval_hours"]
            if (
                "refresh_interval_hours" in values
                or hours in (24, 168)
                and "refresh_time" in values
                or hours == 168
                and "refresh_weekday" in values
            ):
                values["next_refresh_at"] = next_check(schedule, datetime.now(UTC), self.timezone)
            if not values:
                return self.public_source(row)
            if any(not key.startswith("connection_") for key in values):
                values.update(revision=sources.c.revision + 1, updated_at=func.now())
            statement = update(sources).where(sources.c.id == change.source_id).values(**values)
        row = (await conn.execute(statement.returning(sources))).mappings().one()
        policy = robots_policy(row["config"])
        if policy != previous_policy:
            await log(
                conn,
                "source_robots_policy",
                actor,
                "succeeded",
                source_id=row["id"],
                supplier_id=supplier_id,
                details={
                    "respect_robots_txt": policy[0],
                    "robots_exempt_hosts": list(policy[1]),
                    "previous_exempt_hosts": list(previous_policy[1]),
                },
            )
        await log(
            conn, "source_update", actor, "succeeded", source_id=row["id"], supplier_id=supplier_id
        )
        return self.public_source(row)

    @staticmethod
    def public_source(row) -> dict:
        result = dict(row)
        result["password_saved"] = bool(result.pop("auth_credentials_encrypted", None))
        return result

    async def connect_vi(self, source_id: UUID, quote_skus: list[str]) -> UUID:
        """Переносит расписание в серию иного ассортимента у того же юрлица."""
        async with self.engine.begin() as conn:
            supplier = await conn.scalar(
                select(sources.c.supplier_id).where(sources.c.id == source_id)
            )
            if supplier is None:
                raise NotFound("Исходная серия поставщика не найдена")
            await self.check_vi_supplier(conn, supplier)
            old = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == source_id).with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if old is None:
                raise NotFound("Исходная серия поставщика не найдена")
            primary = await self.main_source(conn, supplier)
            if old["code"] == "vi-xlsx" and primary and primary["adapter"] == ADAPTER:
                return primary["id"]
            if old["code"] != "main" or not vi_cabinet(old["url"]):
                raise Conflict("Ожидается действующая серия XLSX кабинета ВсеИнструменты.ру")
            if await conn.scalar(
                select(jobs.c.id).where(
                    jobs.c.source_id == source_id, jobs.c.status.in_(("queued", "running"))
                )
            ):
                raise Conflict("Дождитесь завершения импорта XLSX")
            await conn.execute(
                update(sources)
                .where(sources.c.id == source_id)
                .values(
                    code="vi-xlsx",
                    name="Прежний прайс XLSX",
                    enabled=False,
                    refresh_interval_hours=0,
                    next_refresh_at=None,
                    revision=sources.c.revision + 1,
                    updated_at=func.now(),
                )
            )
            ident = uuid4()
            await conn.execute(
                insert(sources).values(
                    id=ident,
                    supplier_id=supplier,
                    code="main",
                    name="Каталог OpenAPI",
                    kind="openapi",
                    adapter=ADAPTER,
                    url=BASE,
                    enabled=True,
                    auth_required=False,
                    full_catalog=False,
                    config={"region_id": MOSCOW, "quote_skus": quote_skus},
                    refresh_interval_hours=old["refresh_interval_hours"],
                    next_refresh_at=old["next_refresh_at"],
                    refresh_time=old["refresh_time"],
                    refresh_weekday=old["refresh_weekday"],
                )
            )
            await log(
                conn,
                "source_update",
                "cli",
                "succeeded",
                source_id=ident,
                supplier_id=supplier,
                details={"previous_xlsx_source": str(source_id)},
            )
            return ident

    @staticmethod
    async def check_vi_supplier(conn, supplier_id: UUID) -> None:
        valid = await conn.scalar(
            select(suppliers.c.id)
            .where(
                suppliers.c.id == supplier_id,
                suppliers.c.inn == INN,
                suppliers.c.kpp == KPP,
                suppliers.c.archived_at.is_(None),
            )
            .with_for_update()
        )
        if not valid:
            raise Conflict("OpenAPI настроен для существующего юрлица ООО «ВсеИнструменты.ру»")

    async def bootstrap(self, url: str) -> UUID:
        async with self.engine.begin() as conn:
            await conn.execute(
                upsert(suppliers)
                .values(
                    id=uuid4(),
                    slug="santech",
                    name="Сантехкомплект",
                    website_url="https://www.santech.ru/",
                )
                .on_conflict_do_nothing(index_elements=[suppliers.c.slug])
            )
            supplier = await conn.scalar(
                select(suppliers.c.id).where(suppliers.c.slug == "santech")
            )
            await conn.execute(
                upsert(sources)
                .values(
                    id=uuid4(),
                    supplier_id=supplier,
                    code="main",
                    name="Основной прайс",
                    adapter="santech",
                    kind="xlsx",
                    url=url,
                    enabled=True,
                    full_catalog=True,
                    config={
                        "allowed_hosts": ["www.santech.ru", "santech.ru"],
                        "min_catalog_ratio": "0.75",
                    },
                )
                .on_conflict_do_nothing(index_elements=[sources.c.supplier_id, sources.c.code])
            )
            return await conn.scalar(
                select(sources.c.id).where(
                    sources.c.supplier_id == supplier,
                    sources.c.code == "main",
                )
            )

    async def rows(self, statement) -> list[dict]:
        async with self.engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(statement)).mappings()]

    async def totals(self) -> dict:
        async with self.engine.connect() as conn:
            row = await stats.exact(conn)
            return {k: row[k] for k in ("products", "offers", "suppliers")}

    @staticmethod
    def text_matches(q):
        """Кандидаты для пересечения с действующими карточками в CatalogPages."""
        term = like(q)
        # Архив самой карточки уже исключён в catalog_live. Применяем ограничения
        # конкретного продавца по малому набору серий, без повторного чтения
        # products для каждого совпадения. Пару серии и продавца гарантирует FK.
        excluded = (
            select(sources.c.id)
            .join_from(sources, suppliers, suppliers.c.id == sources.c.supplier_id)
            .where(~and_(suppliers.c.archived_at.is_(None), current_source()))
        )
        cols = [
            offers.c[k]
            for k in (
                "source_item_key",
                "supplier_article",
                "mpn_raw",
                "original_name",
                "original_brand",
                "ens_number",
                "jde_number",
                "sku",
            )
        ]
        branches = [
            select(products.c.id).where(
                products.c.archived_at.is_(None), products.c.name.ilike(term)
            ),
            select(products.c.id).where(
                products.c.archived_at.is_(None),
                products.c.mpn.is_not(None),
                products.c.mpn.ilike(term),
            ),
            select(offers.c.product_id).where(
                offers.c.is_available_in_source.is_(True),
                offers.c.current_version_id.is_not(None),
                offers.c.source_id.not_in(excluded),
                func.catalog_offer_text(*cols).ilike(term),
                # Технический отпечаток позиции КПСР может содержать, например,
                # последовательность 1F. Это не код запорности и не артикул.
                or_(
                    and_(
                        ~cols[0].like("kpsr-%"),
                        ~cols[0].like("fiztech-%"),
                        ~cols[0].like("metallservis:%"),
                        cols[0].ilike(term),
                    ),
                    *(col.ilike(term) for col in cols[1:]),
                ),
            ),
        ]
        metal = metallservis_products(q)
        if metal is not None:
            branches.append(metal)
        newinex = newinex_products(q)
        if newinex is not None:
            branches.append(newinex)
        # Модель комплекта АДЛ может включать два обозначения из разных
        # ячеек. Получаем только карточки действующих предложений АДЛ.
        if len(q) >= 3:
            branches.append(
                select(offers.c.product_id)
                .select_from(offer_tables())
                .where(
                    sources.c.adapter == "adl",
                    active_offer(),
                    products.c.attributes["model"].astext.ilike(term),
                )
            )
        if query := thermometer_request(q):
            branches.append(thermometer_products(query))
        elif (named := named_products(q)) is not None:
            branches.append(named)
        extra = valve_products(q)
        if extra is not None:
            branches.append(extra)
        if key := ld_source_key(q):
            branches.append(ld_fitting_products([key]).with_only_columns(offers.c.product_id))
        try:
            onec_guid = UUID(q)
        except ValueError:
            pass
        else:
            branches.append(
                select(mappings.c.product_id).where(
                    mappings.c.onec_guid == onec_guid, mappings.c.revoked_at.is_(None)
                )
            )
        return union_all(*branches)

    async def search(
        self,
        q: str,
        supplier: UUID | None,
        maker: UUID | None,
        source: UUID | None,
        page: int,
        size: int,
        *,
        multi_supplier: bool = False,
        selected_product: UUID | None = None,
        clamp: bool = False,
    ) -> dict:
        async with self.reader.connect() as conn:
            ids, total, page = await self.pages.select_ids(
                conn,
                self.text_matches(q) if q else None,
                supplier,
                maker,
                source,
                multi_supplier,
                page,
                size,
                clamp,
            )
            rows = (
                (
                    await conn.execute(
                        select(
                            products.c.id,
                            products.c.name,
                            products.c.mpn,
                            products.c.attributes["brand"].astext.label("brand"),
                            products.c.unit,
                            manufacturers.c.name.label("manufacturer"),
                        )
                        .select_from(
                            products.outerjoin(
                                manufacturers, products.c.manufacturer_id == manufacturers.c.id
                            )
                        )
                        .where(products.c.id.in_(ids))
                        .order_by(products.c.name, products.c.id)
                    )
                )
                .mappings()
                .all()
            )
            current_offers = [
                offers.c.product_id.in_([r["id"] for r in rows]),
                active_offer(),
            ]
            grouped = {}
            listed, api = price_observations(offers)
            matches = (
                await conn.execute(
                    select(
                        offers.c.product_id,
                        offers.c.id.label("offer_id"),
                        offers.c.supplier_id,
                        offers.c.supplier_article,
                        suppliers.c.name.label("supplier_name"),
                        sources.c.kind.label("source_kind"),
                        sources.c.config["region_id"].astext.label("region_id"),
                        listed.c.price_date,
                        listed.c.catalog_seen,
                        listed.c.price_region,
                        listed.c.purchase_price_field,
                        listed.c.adl_terms,
                        *currency_columns(),
                        offers.c.source_details,
                        api.c.quote_seen,
                        api.c.quote_region,
                        *(versions.c[field] for field in _QUOTE_COLUMNS),
                    )
                    .select_from(offer_tables())
                    .join(versions, offers.c.current_version_id == versions.c.id)
                    .outerjoin(listed, true())
                    .outerjoin(api, true())
                    .where(*current_offers)
                    .order_by(suppliers.c.name, offers.c.id)
                )
            ).mappings()
            prices = CurrentPrices(conn)
            for result in matches:
                grouped.setdefault(result["product_id"], []).append(
                    await prices.current(dict(result))
                )
            result = {
                "items": [
                    self.display_price(dict(row), grouped.get(row["id"], [])) for row in rows
                ],
                "total": total,
                "page": page,
                "size": size,
            }
            if selected_product is not None:
                result["selection"] = await self._selection(
                    conn, selected_product, multi_supplier, prices
                )
            return result

    @staticmethod
    def display_price(product: dict, current: list) -> dict:
        """Сравнивает цены только на единой известной коммерческой базе."""
        quotes = []
        for row in current:
            terms = row.get("source_terms") or {}
            if terms.get("metallservis"):
                prices = price_options(row)
                item = quote(row, choices=prices)
                item["metallservis"] = {
                    key: terms.get(key)
                    for key in (
                        "label",
                        "variant",
                        "unit",
                        "threshold_t",
                        "defective",
                        "check_size",
                        "filename",
                        "book_time",
                        "url",
                    )
                }
                item["metallservis"]["name"] = (row.get("source_details") or {}).get("name")
                item["prices"] = prices
            else:
                item = quote(row)
                if terms.get("newinex"):
                    item["newinex_name"] = (row.get("source_details") or {}).get("name")
                if (row.get("source_details") or {}).get("profile") == "kipa_xlsx":
                    item["kipa_name"] = row["source_details"].get("name")
            quotes.append({**item, "supplier_name": row["supplier_name"]})
        common = {
            (
                r["currency"],
                normalized(normalize_unit(r["price_unit"])) if r["price_unit"] else None,
                r["price_quantity"],
            )
            for r in current
        }
        minimum = currency = basis = None
        conditions = {
            tuple(
                r.get(k)
                for k in (
                    "price_region",
                    "region_id",
                    "purchase_price_field",
                    "pack_quantity",
                    "minimum_order_quantity",
                    "order_increment",
                    "payment_terms",
                    "delivery_terms",
                    "lead_time_days",
                    "discount_included",
                    "organization_guid",
                    "project_code",
                    "contract_guid",
                    "valid_from",
                    "valid_until",
                )
            )
            for r in current
        }
        tariffs = {q.get("field") for q in quotes} & {"wholesale_price", "retail_price"}
        if current and len(conditions) == 1 and len(common) == 1 and all(next(iter(common))):
            comparables = [
                ("price_with_vat", "С НДС"),
                ("price_without_vat", "Без НДС"),
                ("listed_price", "Без НДС"),
            ]
            if tariffs:
                # Налоговый режим относится к тарифу только при явном выборе этого поля профилем.
                comparables = []
                field = quotes[0].get("field")
                mode = current[0].get("vat_mode")
                if (
                    field in tariffs
                    and mode in {"included", "excluded", "no_vat"}
                    and all(
                        q.get("field") == field
                        and r.get("purchase_price_field") == field
                        and r.get("vat_mode") == mode
                        for q, r in zip(quotes, current, strict=True)
                    )
                ):
                    comparables = [
                        (
                            field,
                            quotes[0]["label"]
                            + (" · С НДС" if mode == "included" else " · Без НДС"),
                        )
                    ]
            for key, label in comparables:
                if len({r.get("vat_mode") == "no_vat" for r in current}) != 1:
                    continue
                if key == "listed_price" and not all(
                    r.get("vat_mode") == "no_vat" for r in current
                ):
                    continue
                if any(
                    (r.get("source_terms") or {}).get("unconfirmed_client_prices")
                    or (r.get("source_terms") or {}).get("ldrf")
                    or (r.get("source_terms") or {}).get("cnp")
                    or (r.get("source_terms") or {}).get("ridan")
                    or (r.get("source_terms") or {}).get("metallservis")
                    for r in current
                ):
                    continue
                if all(
                    r[key] is not None
                    and ((r.get("source_terms") or {}).get("currency_by_field") or {}).get(
                        key, r["currency"]
                    )
                    == "RUB"
                    for r in current
                ):
                    minimum = min(r[key] for r in current)
                    currency = current[0]["currency"]
                    basis = (
                        "Оценка по курсу ЦБ · " + label
                        if any(
                            fx_rates.selected(r.get("source_terms") or {}, key)
                            and r[key] == minimum
                            for r in current
                        )
                        else label
                    )
                    break
        articles = list(
            dict.fromkeys(r["supplier_article"] for r in current if r["supplier_article"])
        )
        return {
            **product,
            "article": articles[0] if articles else None,
            "articles": articles,
            "supplier_count": len({r["supplier_id"] for r in current}),
            "price_from": minimum,
            "currency": currency,
            "comparison_basis": basis,
            "quote_unit": current[0]["price_unit"] if minimum is not None else None,
            "quote_quantity": current[0]["price_quantity"] if minimum is not None else None,
            "display_prices": quotes,
            "on_request": any(r["price_status"] == "on_request" for r in current),
        }

    async def product(self, ident: UUID) -> dict:
        """Разрешает исторический UUID и читает действующую общую карточку."""
        async with self.reader.connect() as conn:
            canonical = await canonical_id(conn, ident)
            row = await self._product(conn, canonical)
            ids = await conn.scalars(
                select(offers.c.id)
                .select_from(offer_tables())
                .where(active_offer(), offers.c.product_id == canonical)
            )
            return self._visible(row, {str(oid) for oid in ids})

    @staticmethod
    def _visible(row: dict, ids: set[str]) -> dict:
        if not ids:
            raise NotFound("Нет действующих предложений товара")
        row["attributes"] = visible_attributes(row["attributes"], ids)
        return row

    async def product_offers(self, product_id: UUID) -> list[dict]:
        """Читает предложения действующей карточки в одном снимке с разрешением UUID."""
        async with self.reader.connect() as conn:
            return await self._offers(conn, await canonical_id(conn, product_id))

    async def product_detail(self, ident: UUID, *, multi_supplier: bool = False) -> dict:
        """Возвращает карточку и её предложения в одном снимке PostgreSQL."""
        async with self.reader.connect() as conn:
            return await self._selection(conn, ident, multi_supplier)

    async def _selection(
        self,
        conn: AsyncConnection,
        ident: UUID,
        multi_supplier: bool = False,
        prices: CurrentPrices | None = None,
    ) -> dict:
        canonical = await canonical_id(conn, ident)
        detail = await self._product(conn, canonical)
        selected = await self._offers(conn, canonical, prices)
        self._visible(detail, {str(offer["id"]) for offer in selected})
        current = [
            {**offer, **{key: offer["terms_" + key] for key in _QUOTE_COLUMNS}}
            for offer in selected
        ]
        summary = self.display_price(
            {**detail, "brand": detail["attributes"].get("brand")}, current
        )
        return {"detail": detail, "selected": selected, "summary": summary}

    @staticmethod
    async def _product(conn: AsyncConnection, ident: UUID) -> dict:
        return dict(
            (
                await conn.execute(
                    select(products, manufacturers.c.name.label("manufacturer"))
                    .outerjoin(manufacturers)
                    .where(products.c.id == ident)
                )
            )
            .mappings()
            .one()
        )

    @staticmethod
    async def _offers(
        conn: AsyncConnection, ident: UUID, prices: CurrentPrices | None = None
    ) -> list[dict]:
        prices = prices or CurrentPrices(conn)
        terms = versions.alias("terms")
        last_list, api = price_observations(offers)
        past = versions.alias("observed_terms")
        raw = observations.c.original_payload
        file_price = observations.c.price_list_id.is_not(None)
        # Старые XML-наблюдения с восстановленной ценой относятся к прежней коммерческой версии.
        xml_value = func.btrim(raw["price"].astext)
        xml_number = case(
            (
                and_(
                    func.length(xml_value) <= 80,
                    xml_value.op("~")(
                        r"^[+]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,2})?$"
                    ),
                ),
                xml_value.cast(Numeric),
            )
        )
        currency = func.upper(func.btrim(raw["currencyId"].astext))
        observed_currency = case((currency == "RUR", "RUB"), else_=currency)
        xml_catalog = and_(sources.c.kind == "openapi", observed_currency == terms.c.currency)
        listed_amount = case(
            (xml_catalog, xml_number),
            (sources.c.kind != "openapi", past.c.listed_price),
        )
        price_sources = {
            "listed_price": file_price,
            "price_with_vat": file_price,
            "price_without_vat": file_price,
            **{
                key: or_(
                    and_(sources.c.kind != "openapi", file_price),
                    and_(
                        sources.c.kind == "openapi",
                        raw["quote_region_id"].astext == sources.c.config["region_id"].astext,
                        raw["products"]["prices"][field].astext.is_not(None),
                    ),
                )
                for key, field in (("wholesale_price", "price"), ("retail_price", "basePrice"))
            },
        }
        confirmed = (
            select(
                *[
                    func.max(observations.c.observed_at)
                    .filter(
                        condition,
                        (listed_amount if key == "listed_price" else past.c[key]) == terms.c[key],
                    )
                    .label("confirmed_" + key)
                    for key, condition in price_sources.items()
                ]
            )
            .select_from(observations.join(past, past.c.id == observations.c.offer_version_id))
            .where(
                observations.c.offer_id == offers.c.id,
                observations.c.is_primary,
                observations.c.id >= offers.c.identity_from_item,
            )
            .correlate(offers, sources, terms)
            .lateral()
        )
        rows = (
            await conn.execute(
                select(
                    *(
                        column
                        for column in offers.c
                        if column.name not in {"characteristic_extraction", "identity_from_item"}
                    ),
                    suppliers.c.name.label("supplier_name"),
                    suppliers.c.website_url.label("supplier_website"),
                    sources.c.name.label("source_name"),
                    sources.c.kind.label("source_kind"),
                    sources.c.enabled.label("source_enabled"),
                    sources.c.config["region_id"].astext.label("region_id"),
                    last_list.c.catalog_seen,
                    last_list.c.catalog_received_at,
                    last_list.c.purchase_price_field,
                    last_list.c.adl_terms,
                    *currency_columns(),
                    api.c.quote_region,
                    api.c.quote_seen,
                    api.c.delivery_dates,
                    api.c.quote_article,
                    *confirmed.c,
                    func.greatest(
                        sources.c.last_checked_at,
                        case((sources.c.connection_ok.is_(True), sources.c.connection_checked_at)),
                    ).label("last_checked_at"),
                    last_list.c.price_date,
                    undated_price(last_list),
                    last_list.c.published_on,
                    last_list.c.document_edition,
                    last_list.c.pdf_pages,
                    last_list.c.price_region,
                    last_list.c.raw_item_code,
                    last_list.c.raw_available_quantity,
                    last_list.c.raw_lead_time_days,
                    *[c.label(f"terms_{c.name}") for c in terms.c],
                )
                .select_from(offer_tables())
                .join(terms, offers.c.current_version_id == terms.c.id)
                .outerjoin(last_list, true())
                .outerjoin(api, true())
                .outerjoin(confirmed, true())
                .where(offers.c.product_id == ident, active_offer())
                .order_by(
                    suppliers.c.name,
                    sources.c.name,
                    offers.c.id,
                )
            )
        ).mappings()
        result = []
        for record in rows:
            row = await prices.current(dict(record), "terms_")
            website = row.pop("supplier_website", None)
            if (row.get("terms_source_terms") or {}).get("ldrf"):
                row["supplier_website"] = (
                    product_url(website) or ldrf_registration.DETAILS["website_url"]
                )
            options = price_options(row, "terms_")
            row.update(
                product_url=product_url(row["product_url"]),
                supplier_article=row["supplier_article"] or row["quote_article"],
                prices=options,
                quote=quote(row, "terms_", choices=options),
            )
            result.append(row)
        if not result:
            raise NotFound("Нет действующих предложений товара")
        return result

    async def history(self, offer_id: UUID) -> list[dict]:
        """Читает зарегистрированные версии и их фактическую налоговую базу."""
        listed, api = price_observations(offers, versions.c.created_at)
        filed_by = sources.alias("filed_by")
        rows = await self.rows(
            select(
                versions,
                func.coalesce(filed_by.c.name, sources.c.name).label("source_name"),
                sources.c.kind.label("source_kind"),
                sources.c.config["region_id"].astext.label("region_id"),
                listed.c.price_date,
                listed.c.catalog_seen,
                listed.c.purchase_price_field,
                api.c.quote_region,
                api.c.quote_seen,
                api.c.observed_wholesale,
            )
            .join(offers, offers.c.id == versions.c.offer_id)
            .join(sources, sources.c.id == offers.c.source_id)
            .outerjoin(listed, true())
            .outerjoin(filed_by, filed_by.c.id == listed.c.observed_source)
            .outerjoin(api, true())
            .where(versions.c.offer_id == offer_id)
            .order_by(versions.c.created_at.desc(), versions.c.id)
            .limit(100)
        )
        result = []
        for row in rows:
            terms = row.get("source_terms") or {}
            if terms.get("adl") and terms.get("price_date"):
                row["price_date"] = date.fromisoformat(terms["price_date"])
            if terms.get("ridan") or terms.get("metallservis"):
                stamp = (terms.get("book_time") or "")[:10] or terms.get("price_date")
                row["price_date"] = date.fromisoformat(stamp) if stamp else None
            display = row
            if (
                row["source_kind"] == "openapi"
                and row["wholesale_price"] is None
                and row["listed_price"] is not None
                and str(row["observed_wholesale"] or "")
                and row["listed_price"] == Decimal(row["observed_wholesale"])
            ):
                display = {**row, "listed_price": None, "wholesale_price": row["listed_price"]}
            options = price_options(display)
            result.append({**row, "quote": quote(display, choices=options), "prices": options})
        return result

    async def snapshots(self, source_id: UUID | None) -> list[dict]:
        stmt = select(
            price_lists.c.id,
            price_lists.c.source_id,
            price_lists.c.filename,
            price_lists.c.price_date,
            price_lists.c.sha256,
            price_lists.c.created_at,
            price_lists.c.received_at,
            price_lists.c.accepted_at,
            price_lists.c.origin,
            price_lists.c.is_current,
            price_lists.c.source_url,
            price_lists.c.summary,
            price_lists.c.removed_at,
            price_lists.c.path.is_not(None).label("retained"),
        )
        if source_id:
            stmt = stmt.where(price_lists.c.source_id == source_id)
        return await self.rows(stmt.order_by(price_lists.c.accepted_at.desc()).limit(100))

    async def audit(self) -> dict:
        async with self.engine.connect() as conn:
            statuses = (
                (
                    await conn.execute(
                        select(
                            select(func.count())
                            .select_from(offers)
                            .scalar_subquery()
                            .label("offer_records"),
                            select(func.count())
                            .select_from(versions)
                            .scalar_subquery()
                            .label("offer_versions"),
                            select(func.count())
                            .select_from(observations)
                            .scalar_subquery()
                            .label("observations"),
                            select(func.count())
                            .select_from(price_lists)
                            .scalar_subquery()
                            .label("price_lists"),
                            select(func.count(func.distinct(price_lists.c.path)))
                            .select_from(price_lists)
                            .where(price_lists.c.path.is_not(None))
                            .scalar_subquery()
                            .label("retained_files"),
                        )
                    )
                )
                .mappings()
                .one()
            )
            duplicate_offers = (
                select(offers.c.source_id, offers.c.source_item_key)
                .group_by(
                    offers.c.source_id,
                    offers.c.source_item_key,
                )
                .having(func.count() > 1)
                .subquery()
            )
            duplicate_products = (
                select(products.c.identity_key)
                .group_by(products.c.identity_key)
                .having(func.count() > 1)
                .subquery()
            )
            duplicates = (
                (
                    await conn.execute(
                        select(
                            select(func.count())
                            .select_from(duplicate_offers)
                            .scalar_subquery()
                            .label("offers"),
                            select(func.count())
                            .select_from(duplicate_products)
                            .scalar_subquery()
                            .label("products"),
                        )
                    )
                )
                .mappings()
                .one()
            )
        return {"history": dict(statuses), "duplicate_keys": dict(duplicates)}

    async def filespec(self, ident: UUID) -> dict:
        rows = await self.rows(
            union_all(
                select(price_lists.c.path, price_lists.c.filename).where(
                    price_lists.c.id == ident,
                    price_lists.c.path.is_not(None),
                ),
                select(adl_files.c.path, adl_files.c.item["filename"].astext).where(
                    adl_files.c.id == ident,
                    adl_files.c.accepted_at.is_not(None),
                    adl_files.c.path.is_not(None),
                ),
            )
        )
        if not rows:
            raise NotFound("Файл прайса не хранится")
        return rows[0]

    async def job_list(self, limit: int = 25, *, source_id: UUID | None = None) -> list[dict]:
        return await self.rows(
            select(
                jobs.c.id,
                jobs.c.source_id,
                jobs.c.status,
                jobs.c.filename,
                jobs.c.error,
                jobs.c.progress,
                jobs.c.created_at,
                jobs.c.actor,
                jobs.c.kind,
                jobs.c.retry_at,
                sources.c.last_checked_at,
                sources.c.next_refresh_at,
                select(price_lists.c.price_date)
                .where(price_lists.c.source_id == jobs.c.source_id, price_lists.c.is_current)
                .scalar_subquery()
                .label("current_date"),
                select(requests.c.result_id)
                .where(
                    requests.c.result_id == jobs.c.id,
                    requests.c.key.like("spec-%"),
                    requests.c.created_at == jobs.c.created_at,
                )
                .exists()
                .label("from_calculation"),
                select(func.count())
                .select_from(source_conflicts)
                .join(price_lists, price_lists.c.id == source_conflicts.c.price_list_id)
                .where(price_lists.c.job_id == jobs.c.id, source_conflicts.c.decision.is_(None))
                .scalar_subquery()
                .label("pending"),
                sources.c.name.label("source_name"),
                suppliers.c.name.label("supplier_name"),
            )
            .join(sources, jobs.c.source_id == sources.c.id)
            .join(suppliers, suppliers.c.id == sources.c.supplier_id)
            # Отказ до первой страницы прежней версии остаётся в журнале операций.
            .where(
                jobs.c.source_id == source_id if source_id is not None else True,
                ~and_(
                    sources.c.adapter == PETROVICH,
                    jobs.c.status == "failed",
                    func.coalesce(jobs.c.progress["pages"].astext, "0") == "0",
                    jobs.c.parameters["parser_version"].astext.is_distinct_from(
                        sources.c.config["parser_version"].astext
                    ),
                ),
            )
            .order_by(
                func.coalesce(
                    jobs.c.progress["vi"]["work_status"].astext.in_(("running", "queued")), False
                ).desc(),
                jobs.c.created_at.desc(),
            )
            .limit(limit)
        )

    async def journal(self) -> list[dict]:
        """Закрепляет текущий обход над последними событиями без журнала на каждую страницу."""
        listing = jobs.c.parameters["listing"].as_boolean()
        operation = (
            select(operations.c.id)
            .where(
                operations.c.job_id == jobs.c.id,
                operations.c.action.in_(("price_import", "listing_resume")),
            )
            .order_by(operations.c.id.desc())
            .limit(1)
            .correlate(jobs)
            .scalar_subquery()
        )
        active = (
            select(operation.label("id"), jobs.c.status, jobs.c.progress, jobs.c.retry_at)
            .where(jobs.c.status.in_(("running", "queued")), listing)
            .cte()
        )
        products_log = (
            select(operations.c.id)
            .where(operations.c.action == "vi_products")
            .order_by(operations.c.id.desc())
            .limit(1)
        )
        recent = select(operations.c.id).order_by(operations.c.id.desc()).limit(200)
        rows = await self.rows(
            select(
                operations,
                sources.c.name.label("source_name"),
                sources.c.next_refresh_at,
                suppliers.c.name.label("supplier_name"),
                jobs.c.started_at,
                jobs.c.finished_at,
                jobs.c.updated_at,
                listing.label("listing"),
                active.c.status.label("active_status"),
                active.c.progress,
                active.c.retry_at,
            )
            .select_from(operations)
            .outerjoin(sources, sources.c.id == operations.c.source_id)
            .outerjoin(
                suppliers,
                suppliers.c.id == func.coalesce(operations.c.supplier_id, sources.c.supplier_id),
            )
            .outerjoin(jobs, jobs.c.id == operations.c.job_id)
            .outerjoin(active, active.c.id == operations.c.id)
            .where(operations.c.id.in_(union_all(recent, select(active.c.id), products_log)))
            .order_by(
                active.c.id.is_not(None).desc(),
                operations.c.id.in_(products_log).desc(),
                operations.c.id.desc(),
            )
            .limit(200)
        )
        for row in rows:
            progress = row.pop("progress")
            retry_at = row.pop("retry_at")
            if not row["listing"]:
                for key in ("listing", "next_refresh_at", "active_status", "updated_at"):
                    row.pop(key)
                continue
            if row["active_status"]:
                due = row["next_refresh_at"]
                row["details"] = {
                    **row["details"],
                    **progress,
                    "job_status": row["active_status"],
                    "next_refresh_at": due.isoformat() if due else None,
                }
                if retry_at:
                    row["details"]["retry_at"] = retry_at.isoformat()
        return rows
