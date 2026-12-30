# app/infrastructure/database/product_identity.py
"""Планирование и атомарное применение идентичности товаров в существующем каталоге."""

import asyncio
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ARRAY, Uuid, any_, bindparam, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.application.timing import timed
from app.application.vi_openapi import ADAPTER, INN, KPP
from app.domain import cnp_identity, ridan_identity
from app.domain.catalog import normalized
from app.domain.cnp import SPARES
from app.domain.dreno import inlet
from app.domain.ld_fittings import ld_marking, ld_source_key
from app.domain.product_identity import (
    FIELDS,
    CodeIndex,
    Evidence,
    differences,
    group_products,
    known,
)
from app.domain.source_conflicts import replacement
from app.domain.xlsx_profile import (
    EFI_PROFILES,
    EKOMERA_PROFILE,
    EQUIPMENT_PROFILES,
    GAZOVIK_PROFILE,
    GRANDFAR_PROFILE,
    IMP_PUMPS_PROFILE,
    IMPULS_PROFILE,
    KATVUL_PROFILE,
    KFLEX_PROFILE,
    KPSR_PROFILE,
    LD_PRIDE_PROFILE,
    PUMP_PROFILES,
    RASHWORK_PROFILES,
    VECTOR_PROFILE,
    VZLET_ARMATURA_PROFILE,
    VZLET_TER_PROFILE,
)
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.jobs import Conflict, NotFound, log
from app.infrastructure.database.schema import (
    allocations,
    candidates,
    items,
    manufacturers,
    mappings,
    offers,
    products,
    sessions,
)

type Key = tuple[UUID, str]
_ZERO = UUID(int=0)
_ATTRS = tuple(k for k in FIELDS if k not in {"name", "article", "mpn", "manufacturer", "unit"})
_LOCK = 7142800650331


async def candidate_products(conn, source, incoming):
    """Читает целиком карточки кандидатов по кодам и упоминаниям для локальной поставки."""
    codes = sorted(
        {normalized(v.get(k)) for _, v, _ in incoming for k in ("article", "mpn")} - {""}
    )
    brands = {normalized(v["brand"]) for _, v, _ in incoming if v.get("brand")}
    profile = source["config"].get("parser")
    if profile == "ridan":
        # Все прежние привязки и только кандидаты по явным кодам или бренду.
        # Вхождения в списках совместимости и аналогов не являются кодами заказа.
        return list(
            await conn.scalars(
                text("""
                SELECT id FROM products WHERE archived_at IS NULL
                    AND normalized_mpn=ANY(CAST(:codes AS text[]))
                UNION SELECT product_id FROM supplier_offers
                WHERE supplier_id=:supplier OR lower(original_brand) IN ('ридан', 'ridan')
                    OR lower(mpn_raw)=ANY(CAST(:codes AS text[]))
                    OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
            """),
                dict(supplier=source["supplier_id"], codes=codes),
            )
        )
    if profile == "cnp":
        if source["code"] == SPARES:
            # В книге ЗИП нет артикулов производителя. Модели насосов относятся
            # только к применимости, а не к самой детали.
            return list(
                await conn.scalars(
                    select(offers.c.product_id).where(offers.c.source_id == source["id"]).distinct()
                )
            )
        return list(
            await conn.scalars(
                text("""
                SELECT id FROM products WHERE archived_at IS NULL
                    AND normalized_mpn=ANY(CAST(:codes AS text[]))
                UNION SELECT product_id FROM supplier_offers
                WHERE source_id=:source OR lower(original_brand)=ANY(CAST(:brands AS text[]))
                    OR lower(original_manufacturer)=ANY(CAST(:brands AS text[]))
                    OR lower(mpn_raw)=ANY(CAST(:codes AS text[]))
                    OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
                    OR (original_brand IS NULL AND original_name ~* :pattern)
            """),
                dict(
                    source=source["id"],
                    codes=codes,
                    brands=sorted(brands),
                    pattern="|".join(re.escape(b) for b in sorted(brands)) or "(?!)",
                ),
            )
        )
    if source["config"].get("listing"):
        # Ограничиваем чтение самим пакетом. Отбор лишь даёт кандидатов общему group_products.
        names = {normalized(v["name"]) for _, v, _ in incoming}
        mentions = {
            part
            for name in names
            for part in re.findall(r"[\w./-]+", name)
            if len(part) >= 4 and any(c.isdigit() for c in part)
        }
        return list(
            await conn.scalars(
                text("""
            SELECT product_id FROM supplier_offers WHERE
                (source_id=:source AND source_item_key=ANY(CAST(:keys AS text[])))
                OR lower(mpn_raw)=ANY(CAST(:codes AS text[]))
                OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
                OR lower(original_name)=ANY(CAST(:names AS text[]))
            UNION SELECT id FROM products WHERE archived_at IS NULL
                AND normalized_mpn=ANY(CAST(:tokens AS text[]))
        """),
                dict(
                    source=source["id"],
                    keys=[k[1] for k, _, _ in incoming],
                    codes=codes,
                    names=list(names),
                    tokens=list(mentions.union(codes)),
                ),
            )
        )
    if profile == "adl" and all(v.get("configuration_key") for _, v, _ in incoming):
        # У АДЛ артикул бывает общим для нескольких исполнений. Правило Evidence
        # исключает слияние по упоминанию такого артикула. Для сохранения UUID
        # нужны прежние карточки тех же исполнений, включая снятые предложения.
        return list(
            await conn.scalars(
                select(offers.c.product_id)
                .where(
                    offers.c.source_id == source["id"],
                    offers.c.source_item_key.in_([key[1] for key, _, _ in incoming]),
                )
                .distinct()
            )
        )
    if profile == KPSR_PROFILE:
        # Шаблон без Kv не является артикулом. Подбираем все публикации семейств,
        # включая прежние редакции этого источника без артикулов.
        return list(
            await conn.scalars(
                text("""
            SELECT DISTINCT product_id FROM supplier_offers
            WHERE supplier_id=:supplier OR original_brand ILIKE 'КПСР'
                OR original_name ILIKE '%КПСР%' OR original_name ILIKE '%КССР%'
        """),
                dict(supplier=source["supplier_id"]),
            )
        )
    if profile == VZLET_TER_PROFILE:
        # Один код номенклатуры относится к сотням исполнений. Включаем и другие
        # публикации серии, даже если у них другая система кодов.
        return list(
            await conn.scalars(
                text("""
            SELECT DISTINCT product_id FROM supplier_offers
            WHERE supplier_id=:supplier OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
               OR (original_name ILIKE '%ТЭР%' AND
                   (original_brand ~* 'взл[её]т' OR original_name ~* 'взл[её]т'))
        """),
                {"supplier": source["supplier_id"], "codes": codes},
            )
        )
    if profile in (LD_PRIDE_PROFILE, VZLET_ARMATURA_PROFILE):
        condition = (
            "original_name ~* 'LD[.][0-9]+[.]' OR mpn_raw ~* '^LD[.][0-9]+[.]' OR supplier_article ~* '^LD[.][0-9]+[.]'"
            if profile == LD_PRIDE_PROFILE
            else "original_name ILIKE '%арматур%' AND (original_name ILIKE '%ТЭР%' OR original_name ILIKE '%ЭР%ЭМ%' OR original_name ILIKE '%взл%т%')"
        )
        return list(
            await conn.scalars(
                text(
                    "SELECT DISTINCT product_id FROM supplier_offers WHERE supplier_id=:supplier OR ("
                    + condition
                    + ")"
                ),
                {"supplier": source["supplier_id"]},
            )
        )
    if profile == VECTOR_PROFILE:
        return list(
            await conn.scalars(
                text("""
            SELECT DISTINCT product_id FROM supplier_offers WHERE supplier_id=:supplier
              OR lower(original_manufacturer) LIKE '%вектор%'
              OR (original_name ILIKE '%кот%л%' AND original_name ILIKE '%вектор%')
        """),
                {"supplier": source["supplier_id"]},
            )
        )
    if profile == KATVUL_PROFILE:
        return list(
            await conn.scalars(
                text("""
            SELECT DISTINCT product_id FROM supplier_offers WHERE supplier_id=:supplier
              OR lower(original_brand)='cutwool' OR original_name ILIKE '%CUTWOOL%'
              OR mpn_raw ILIKE '%CUTWOOL%'
        """),
                {"supplier": source["supplier_id"]},
            )
        )
    if profile in RASHWORK_PROFILES:
        brands.update(("рашворк", "rushwork", "плеск", "plesk", "valtec"))
    if profile == "ldrf":
        brands.update(("лд", "ld", "лд прайд", "ld pride"))
        # Код фитинга может отличаться разделителями. Длинные коды кранов остаются целиком.
        dotted = [code for code in codes if ld_source_key(code)]
        codes = sorted(
            set(codes).union(
                re.sub(r"(?<=\d)[xх×](?=\d)", separator, code)
                for code in dotted
                for separator in ("x", "х", "×")
            )
        )
    if profile in {
        *RASHWORK_PROFILES,
        "ldrf",
        KFLEX_PROFILE,
        EKOMERA_PROFILE,
        GRANDFAR_PROFILE,
        IMP_PUMPS_PROFILE,
        *EQUIPMENT_PROFILES,
        *PUMP_PROFILES,
    }:
        found = set(
            await conn.scalars(
                text("""
            SELECT id FROM products WHERE archived_at IS NULL AND normalized_mpn=ANY(CAST(:codes AS text[]))
            UNION SELECT product_id FROM supplier_offers WHERE supplier_id=:supplier
                OR lower(mpn_raw)=ANY(CAST(:codes AS text[])) OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
        """),
                {"codes": codes, "supplier": source["supplier_id"]},
            )
        )
        # Один проход по названиям допустимых кандидатов независимо от количества артикулов.
        index = CodeIndex(set(codes))
        stream = await conn.stream(
            text("""
            SELECT product_id,original_name FROM supplier_offers WHERE original_brand IS NULL
              OR lower(original_brand)=ANY(CAST(:brands AS text[])) OR original_name ~* :brand_pattern
        """),
            {
                "brands": sorted(brands),
                "brand_pattern": "|".join(re.escape(b) for b in sorted(brands)) or "(?!)",
            },
        )
        async for part in stream.partitions(2048):
            found.update(pid for pid, name in part if index.mentions(normalized(name)))
        return list(found)
    # Встречное направление. Поставщик указал артикул партнёра только в названии.
    mentioned = set(_mentioned_codes(incoming)) - set(codes)
    extra = set()
    if mentioned:
        extra.update(
            await conn.scalars(
                text("""
            WITH tokens AS MATERIALIZED (SELECT DISTINCT spec_article(v) AS code
                FROM unnest(CAST(:tokens AS text[])) v WHERE spec_article(v)<>'')
            SELECT product_id FROM supplier_offers WHERE supplier_article IS NOT NULL
              AND spec_article(supplier_article)=ANY(ARRAY(SELECT code FROM tokens))
            UNION SELECT product_id FROM supplier_offers WHERE mpn_raw IS NOT NULL
              AND spec_article(mpn_raw)=ANY(ARRAY(SELECT code FROM tokens))
        """),
                dict(tokens=sorted(mentioned)),
            )
        )
    # При исчезновении артикула всё равно нужен прежний UUID по ключу этой серии.
    if not codes:
        extra.update(
            await conn.scalars(
                select(offers.c.product_id).where(offers.c.source_id == source["id"]).distinct()
            )
        )
        return list(extra)
    found = extra
    # Крупные регулярные выражения ограничиваем пакетами. Литеральные знаки артикула сохраняются.
    for start in range(0, len(codes), 128):
        batch = codes[start : start + 128]
        pattern = (
            r"(?:^|[^[:alnum:]_])(?:"
            + "|".join(re.escape(c) for c in batch)
            + r")(?:$|[^[:alnum:]_])"
        )
        rows = await conn.scalars(
            text("""
            SELECT id FROM products WHERE archived_at IS NULL AND normalized_mpn=ANY(CAST(:codes AS text[]))
            UNION SELECT product_id FROM supplier_offers
                WHERE supplier_id=:supplier OR lower(mpn_raw)=ANY(CAST(:codes AS text[]))
                  OR lower(supplier_article)=ANY(CAST(:codes AS text[]))
                  OR (original_name ~* :pattern AND
                      (original_brand IS NULL OR lower(original_brand)=ANY(CAST(:brands AS text[]))
                       OR original_name ~* :brand_pattern))
        """),
            {
                "codes": batch,
                "pattern": pattern,
                "supplier": source["supplier_id"],
                "brands": sorted(brands),
                "brand_pattern": "|".join(re.escape(b) for b in sorted(brands)) or "(?!)",
            },
        )
        found.update(rows)
    return list(found)


def _mentioned_codes(incoming):
    """Добавляет целые обозначения к индексному отбору, не меняя доказательства совпадения."""
    for _, values, _ in incoming:
        for token in re.findall(r"(?<!\w)[\w./-]{4,64}(?!\w)", values.get("name") or ""):
            token = normalized(token.strip(".-/"))
            if not any(c.isdigit() for c in token) or not any(c.isalpha() for c in token):
                continue
            if re.fullmatch(
                r"(?:ip|ral|dn|pn|ду|ру|дн|гост|din|iso)\d+|\d+(?:[хx./-]\d+)*(?:мм|см|м|в|вт|квт|гц|мпа)?",
                token,
            ):
                continue
            if len(token) >= 4:
                yield token


async def recovery_candidates(conn, source, incoming):
    """При восстановлении включаем полные карточки прежних ключей и кандидатов по индексам кодов."""
    values = {v[k] for _, v, _ in incoming for k in ("article", "mpn", "model") if v.get(k)}
    values.update(_mentioned_codes(incoming))
    return list(
        await conn.scalars(
            text("""
        WITH codes AS MATERIALIZED (SELECT DISTINCT spec_article(code) AS norm
              FROM unnest(CAST(:codes AS text[])) code WHERE spec_article(code)<>'')
        SELECT product_id FROM supplier_offers
          WHERE source_id=:source AND source_item_key=ANY(CAST(:keys AS text[]))
        UNION SELECT product_id FROM supplier_offers WHERE mpn_raw IS NOT NULL
          AND spec_article(mpn_raw)=ANY(ARRAY(SELECT norm FROM codes))
        UNION SELECT product_id FROM supplier_offers WHERE supplier_article IS NOT NULL
          AND spec_article(supplier_article)=ANY(ARRAY(SELECT norm FROM codes))
        UNION SELECT id FROM products WHERE archived_at IS NULL AND normalized_mpn=ANY(CAST(:terms AS text[]))
    """),
            {
                "source": source["id"],
                "keys": [key[1] for key, _, _ in incoming],
                "codes": list(values),
                "terms": [normalized(v) for v in values],
            },
        )
    )


def elapsed(start: float) -> float:
    """Измеряет длительность законченного этапа в секундах."""
    return round(perf_counter() - start, 3)


async def catalog_lock(conn: AsyncConnection, *, shared: bool = False) -> None:
    """Сериализует публикации и разрешает обычным закупочным операциям работать совместно."""
    lock = func.pg_advisory_xact_lock_shared if shared else func.pg_advisory_xact_lock
    await conn.execute(select(lock(_LOCK)))


async def canonical_id(conn: AsyncConnection, ident: UUID) -> UUID:
    """Находит действующую карточку по историческому UUID, обнаруживая испорченную ссылку."""
    seen = set()
    while ident not in seen:
        seen.add(ident)
        row = (
            await conn.execute(
                select(products.c.archived_at, products.c.attributes).where(products.c.id == ident)
            )
        ).first()
        if row is None:
            raise NotFound("Товар не найден")
        if row.archived_at is None:
            return ident
        target = row.attributes.get("merged_into")
        if not target:
            raise NotFound("Товар архивирован")
        ident = UUID(target)
    raise Conflict("Обнаружен цикл ссылок архивированных карточек")


@dataclass(slots=True)
class Item:
    product: UUID | None
    offer: UUID | None
    supplier: UUID | None
    values: dict


@dataclass(slots=True)
class Plan:
    targets: dict[Key, UUID] = field(default_factory=dict)
    cards: dict[UUID, dict] = field(default_factory=dict)
    redirects: dict[UUID, UUID] = field(default_factory=dict)
    moves: dict[UUID, UUID] = field(default_factory=dict)
    reasons: Counter = field(default_factory=Counter)
    examples: list = field(default_factory=list)
    comparisons: int = 0
    changed: dict[Key, UUID] = field(default_factory=dict)
    replaced: set[UUID] = field(default_factory=set)
    previous: dict[UUID, UUID] = field(default_factory=dict)
    affected: set[UUID] = field(default_factory=set)


_LOAD_SQL = """
SELECT o.id, o.product_id, o.supplier_id, o.source_id, o.source_item_key,
       o.original_name, o.supplier_article, o.mpn_raw, o.original_brand, o.original_manufacturer,
       i.facts, coalesce(i.adl_name, o.source_details->>'name') AS adl_name
FROM supplier_offers o
LEFT JOIN LATERAL (
    SELECT CASE WHEN original_payload->>'adl'='true' THEN original_payload->>'name' END AS adl_name,
           jsonb_strip_nulls(jsonb_build_object('unit',original_payload->'unit',
              'model',original_payload->'model','series',original_payload->'series',
              'param',CASE WHEN :ldrf OR o.original_name ILIKE '%ТЭР%' THEN original_payload->'param'
                  WHEN jsonb_typeof(original_payload->'param')='array'
                  THEN jsonb_path_query_array(original_payload->'param',
                    '$[*] ? (@.name like_regex "^(Номинальный диаметр|Номинальное давление|Условный проход|Мощность|Ширина|Глубина|Длина)( |$)" flag "i")')
              END,
              'mark',original_payload->'mark','technical_characteristics',original_payload->'technical_characteristics',
              'category_path',CASE WHEN o.original_brand IS NULL THEN original_payload->'_groups' END))
              || coalesce(original_payload->'_identity','{}'::jsonb) AS facts
    FROM price_list_items WHERE offer_id=o.id AND source_id=o.source_id AND is_primary AND price_list_id IS NOT NULL
      AND id>=o.identity_from_item
    ORDER BY id DESC LIMIT 1
) i ON true
"""
_LOAD = _LOAD_SQL.replace(":ldrf", "false")


def vi_order_pairs(
    raw: list, incoming: list, series: tuple[UUID, UUID] | None
) -> list[tuple[Key, Key]]:
    """Сверяет код заказа, исходное название и бренд только у серий одного перехода ВИ."""
    if not series:
        return []
    old, api = series

    def descriptions(source_id: UUID):
        for r in raw:
            if r["source_id"] == source_id:
                yield r["source_item_key"], (r["original_name"], r["original_brand"])
        for (sid, sku), values, context in incoming:
            if sid == source_id:
                brand = None if context.get("missing_order_brand") else values.get("brand")
                yield sku, (values.get("name"), brand)

    legacy = dict(descriptions(old))
    matched = set()
    for sku, label in descriptions(api):
        if sku not in legacy:
            continue
        if (
            label == legacy[sku]
            and sku.isascii()
            and sku.isdecimal()
            and len(known({"name": label[0], "brand": label[1]})) == 2
        ):
            matched.add(sku)
        else:
            matched.discard(sku)
    return [((old, sku), (api, sku)) for sku in sorted(matched)]


def _preserve_cnp(catalog: dict, entries: dict, incoming: list, source: dict, frozen: set) -> Plan:
    """Вариант preserve_existing без построения рёбер между прежними предложениями."""
    plan = Plan()
    existing = defaultdict(list)
    occupied = set()
    for entry in entries.values():
        existing[entry.product].append(entry.values)
        if entry.supplier == source["supplier_id"]:
            occupied.add(entry.product)
    records = {pid: rows for pid, rows in existing.items() if pid not in occupied}
    codes = Counter(cnp_identity.designation(values) for _, values, _ in incoming)
    matches = cnp_identity.peers(set(codes) - {""}, records) if records else {}
    pending = defaultdict(list)
    for key, values, row in incoming:
        facts = row["_identity"] = known(values)
        if previous := entries.get(key):
            pid = plan.targets[key] = previous.product
            old = previous.values
            if old.get("article") != facts.get("article") or old.get("brand") != facts.get("brand"):
                raise Conflict("У прежнего ключа CNP изменился артикул или бренд")
            if reason := old.get("_cnp_reason"):
                facts["_cnp_reason"] = reason
            if known(old) != known(facts):
                plan.changed[key] = pid
                plan.affected.add(pid)
                # Собственное исправленное обозначение обновляем только в своей карточке.
                # Чужие предложения и ручные правки никогда не перепроецируем.
                if len(existing[pid]) == 1 and pid not in frozen:
                    prior = catalog[pid]
                    card = dict(prior, attributes=prior["attributes"].copy())
                    if prior["name"] == old["name"]:
                        card["name"] = facts["name"]
                    if card["attributes"].get("model") == old.get("model"):
                        if model := facts.get("model"):
                            card["attributes"]["model"] = model
                        else:
                            card["attributes"].pop("model", None)
                    if prior != card:
                        plan.cards[pid] = card
            continue
        entries[key] = Item(None, None, source["supplier_id"], facts)
        full = cnp_identity.designation(facts)
        candidates = matches.get(full, ())
        if candidates:
            own = dict(facts, param=row.get("param"))
            valid, reasons = [], set()
            for pid in candidates:
                if pid in frozen:
                    reasons.add("protected_existing")
                    continue
                for other in records[pid]:
                    plan.comparisons += 1
                    if reason := cnp_identity.incompatibility(own, other, full):
                        reasons.add(reason)
                        break
                else:
                    valid.append(pid)
            if len(valid) == 1 and codes[full] == 1:
                pending[valid[0]].append(key)
                continue
            facts["_cnp_reason"] = "ambiguous_existing" if valid else ", ".join(sorted(reasons))
        assign((key,), (), entries, catalog, plan)
    for pid, group in pending.items():
        if len(group) == 1:
            plan.targets[group[0]] = pid
        else:
            # Два разных артикула одного выпуска претендуют на одну карточку.
            for key in group:
                entries[key].values["_cnp_reason"] = "multiple_executions"
                assign((key,), (), entries, catalog, plan)
    return plan


def _ridan_comparison(own: dict, item: Item, blocked: str | None = None) -> dict:
    """Ссылки на чужие доказательства для отчёта, без переноса их в param."""
    return dict(
        product_id=str(item.product),
        offer_id=str(item.offer) if item.offer else None,
        supplier_id=str(item.supplier) if item.supplier else None,
        reason=blocked or ridan_identity.incompatibility(own, item.values) or "match",
    )


def _preserve_ridan(
    catalog: dict, entries: dict, incoming: list, source: dict, frozen: set
) -> Plan:
    """Сверяет уже сведённые позиции, не передвигая ни одного прежнего предложения."""
    plan = Plan()
    existing = defaultdict(list)
    occupied = set()
    by_code = defaultdict(set)
    for item in entries.values():
        existing[item.product].append(item)
        if item.supplier == source["supplier_id"]:
            occupied.add(item.product)
        else:
            for field in ("mpn", "article"):
                if code := ridan_identity.code(item.values.get(field)):
                    by_code[code].add(item.product)
    counts = Counter(ridan_identity.code(v.get("mpn")) for _, v, _ in incoming)
    for key, values, row in incoming:
        facts = row["_identity"] = known(values)
        own = dict(facts, param=row.get("param"))
        if old := entries.get(key):
            pid = plan.targets[key] = old.product
            if any(
                ridan_identity.code(old.values.get(k)) != ridan_identity.code(facts.get(k))
                for k in ("article", "mpn", "brand", "configuration_key")
            ):
                raise Conflict("У прежнего ключа Ридан изменился артикул, бренд или исполнение")
            for field in ("_ridan_reason", "_ridan_review"):
                if field in old.values:
                    facts[field] = old.values[field]
            if known(old.values) != known(facts) or old.values.get("param") != row.get("param"):
                plan.changed[key] = pid
                plan.affected.add(pid)
            # Новая редакция может опровергнуть прежнее совпадение. Фиксируем
            # расхождение, но не разрываем уже существующую связь автоматически.
            others = [
                _ridan_comparison(own, item)
                for item in existing[pid]
                if item.supplier != source["supplier_id"]
            ]
            if others:
                plan.comparisons += len(others)
                issues = {record["reason"] for record in others} - {"match"}
                facts["_ridan_review"] = others
                facts["_ridan_reason"] = (
                    "review_existing:" + ", ".join(sorted(issues))
                    if issues
                    else "exact_code_and_brand"
                )
            continue
        entries[key] = Item(None, None, source["supplier_id"], facts)
        full = ridan_identity.code(facts.get("mpn"))
        eligible, review, reasons = [], [], set()
        for pid in sorted(by_code.get(full, ())):
            blocked = None
            if pid in frozen:
                blocked = "protected_existing"
            elif pid in occupied or counts[full] > 1:
                blocked = "multiple_executions"
            compared = [_ridan_comparison(own, item, blocked) for item in existing[pid]]
            plan.comparisons += len(compared)
            review.extend(compared)
            issues = {record["reason"] for record in compared} - {"match"}
            if issues:
                reasons.update(issues)
            else:
                eligible.append(pid)
        if review:
            facts["_ridan_review"] = review
        if len(eligible) == 1:
            plan.targets[key] = eligible[0]
            facts["_ridan_reason"] = "exact_code_and_brand"
            occupied.add(eligible[0])
            continue
        if eligible:
            facts["_ridan_reason"] = "ambiguous_existing"
        elif reasons:
            facts["_ridan_reason"] = ", ".join(sorted(reasons))
        assign((key,), (), entries, catalog, plan)
    return plan


def make_plan(
    catalog: dict,
    entries: dict[Key, Item],
    incoming: list,
    source: dict,
    mapped: dict,
    scoped: dict,
    protected_candidates: set,
    manufacturer_scopes: set,
    order_pairs: list[tuple[Key, Key]],
    frozen: set[UUID] | None = None,
) -> Plan:
    """Распределяет исходные предложения до записи, сохраняя старейшие пригодные UUID."""
    frozen = set(frozen or ())
    # У CNP исполнение уже выделено профилем. Сравнение только с прежними
    # карточками до расчёта переносов гарантирует сохранность их привязок.
    if source.get("adapter") == "cnp":
        return _preserve_cnp(catalog, entries, incoming, source, frozen)
    if source.get("adapter") == "ridan":
        return _preserve_ridan(catalog, entries, incoming, source, frozen)
    changed = {}
    replacements = set()
    stable_profile = (source.get("config") or {}).get("parser")
    for key, values, row in incoming:
        previous = entries.get(key)
        facts = known(values)
        if stable_profile in {"newinex_xlsx", "kipa_xlsx"}:
            row["source_display"] = values["name"]
            if previous:
                # Новый заголовок и ячейки не меняют исполнение с прежним заказным кодом.
                # Не перестраиваем состав общей карточки и ручные решения из-за смены текста.
                if any(previous.values.get(k) != facts.get(k) for k in ("article", "mpn")):
                    raise Conflict(
                        f"{stable_profile} · изменилось написание артикула или модели, требуется сверка"
                    )
                previous.values = row["_identity"] = facts
                continue
        if previous:
            if previous.values.get("_ldrf_ambiguous_sku"):
                # Исчезновение второго id из выгрузки не доказывает уникальность артикула.
                facts["_ldrf_ambiguous_sku"] = "yes"
            if source.get("adapter") == "ldrf" and previous.values.get("article") != facts.get(
                "article"
            ):
                raise Conflict(
                    "ЛД изменил артикул существующего товара. Требуется сверка исполнения"
                )
            marker_only = (
                facts.get("_ldrf_ambiguous_sku")
                and dict(previous.values, _ldrf_ambiguous_sku="yes") == facts
            )
            if not marker_only and previous.values != facts:
                changed[key] = previous.product
                a, b = Evidence.from_values(previous.values), Evidence.from_values(facts)
                if replacement(a.values, b.values, differences(a, b)):
                    replacements.add(key)
            # Удалённое в новой версии поле не должно вернуться из прежней карточки.
            previous.values = facts
        else:
            entries[key] = Item(None, None, source["supplier_id"], facts)
        row["_identity"] = facts

    # Две схемы поставки одной комплектации используют существующую проверку пар.
    # Сравнение по одной цене, категории или названию здесь недопустимо.
    variants = defaultdict(list)
    for key, entry in entries.items():
        signature = entry.values.get("configuration_key")
        if (
            signature
            and signature.startswith("xotpipe:")
            and entry.values.get("brand") == "XOTPIPE"
        ):
            variants[key[0], signature].append(key)
    order_pairs = [*order_pairs, *((a[0], a[1]) for a in variants.values() if len(a) == 2)]
    del variants
    groups = group_products(
        {k: Evidence.from_values(v.values, k[0]) for k, v in entries.items()},
        order_pairs=order_pairs,
        established_order_pairs=tuple(
            (a, b)
            for a, b in order_pairs
            if entries[a].product is not None and entries[a].product == entries[b].product
        ),
    )
    plan = Plan(reasons=groups.reasons, comparisons=groups.comparisons, changed=changed)
    if changed:
        detach_replacements(plan, entries, groups.members, replacements)
    memberships = defaultdict(set)
    old_members = defaultdict(list)
    for n, group in enumerate(groups.members):
        for k in group:
            if pid := entries[k].product:
                memberships[pid].add(n)
                old_members[pid].append(k)

    rejected = set()
    keepers = {}
    for pid, numbers in memberships.items():
        if pid in frozen:
            rejected.update(numbers)
        if len(numbers) > 1 and (pid in mapped or pid in scoped or pid in protected_candidates):
            rejected.update(numbers)
            plan.reasons["linked_split"] += 1
        anchor = catalog[pid]["attributes"].get("identity_anchor")
        preferred = (UUID(anchor[0]), anchor[1]) if anchor else None
        key = preferred if preferred in old_members[pid] else min(old_members[pid])
        keepers[pid] = key

    for n, group in enumerate(groups.members):
        if len(group) < 2:
            continue
        ids = {entries[k].product for k in group} - {None}
        associations = {frozenset(mapped[p]) for p in ids if mapped.get(p)}
        if len(associations) > 1:
            rejected.add(n)
            plan.reasons["onec_conflict"] += 1
        makers = {normalized(entries[k].values.get("manufacturer")) for k in group} - {""}
        for k in group:
            entry = entries[k]
            if entry.product and any(
                (entry.supplier, maker) in manufacturer_scopes
                and normalized(catalog[entry.product]["manufacturer"]) != maker
                for maker in makers
            ):
                rejected.add(n)
                plan.reasons["manufacturer_scope"] += 1
                break
        # Применимость проверяется внутри поставщика, которому принадлежит правило.
        for pid in ids.intersection(scoped):
            if any(
                entries[k].supplier == scope[0]
                and scope not in scoped.get(entries[k].product, set())
                for scope in scoped[pid]
                for k in group
            ):
                rejected.add(n)
                plan.reasons["discount_scope"] += 1
                break

    # Конфликт при разделении старой карточки затрагивает все будущие группы её предложений.
    pending = list(rejected)
    while pending:
        n = pending.pop()
        for k in groups.members[n]:
            related = memberships.get(entries[k].product, set()) - rejected
            rejected.update(related)
            pending.extend(related)

    profile = (source.get("config") or {}).get("parser")
    if source.get("adapter") == "ldrf":
        profile = "ldrf"
    preserve_existing = source.get("recovery", False) or profile in {
        "metallservis",
        "ldrf",
        *RASHWORK_PROFILES,
        *EFI_PROFILES,
        LD_PRIDE_PROFILE,
        VZLET_ARMATURA_PROFILE,
        VZLET_TER_PROFILE,
        KPSR_PROFILE,
        VECTOR_PROFILE,
        EKOMERA_PROFILE,
        GRANDFAR_PROFILE,
        GAZOVIK_PROFILE,
        KFLEX_PROFILE,
        KATVUL_PROFILE,
        IMPULS_PROFILE,
        IMP_PUMPS_PROFILE,
        *EQUIPMENT_PROFILES,
        *PUMP_PROFILES,
    }
    incoming_keys = {key for key, _, _ in incoming} if preserve_existing else set()
    for n, group in enumerate(groups.members):
        if preserve_existing and incoming_keys.isdisjoint(group):
            continue
        ids = {entries[k].product for k in group} - {None}
        # Загрузка частичного персонального прайса может только дополнить однозначную
        # существующую карточку. Перенос старых предложений относится к консолидации каталога.
        changes_existing = preserve_existing and (
            len(ids) > 1 or any(len(memberships[pid]) > 1 for pid in ids)
        )
        # Подтверждённое пересечение двух серий РАШВОРК уже обработано в reconcile.
        # Совпадение артикула не должно отменять отказ сверки технических параметров.
        separate_series = profile in RASHWORK_PROFILES and any(
            k[0] != source["id"] and entries[k].supplier == source["supplier_id"] for k in group
        )
        if profile == "metallservis" and sum(k in incoming_keys for k in group) > 1:
            rejected.add(n)
        if separate_series:
            changes_existing = True
        if (
            n not in rejected
            and len(ids) > 1
            and preserve_existing
            and profile != "ldrf"
            and not separate_series
            and all(len(memberships[pid]) == 1 for pid in ids)
        ):
            # Несколько старых карточек с одним подтвержденным полным кодом.
            # Новое предложение дополняет старейшую, прежние связи и UUID сохраняются.
            facts = [Evidence.from_values(entries[k].values).values for k in group]
            marks = {ld_marking(v) for v in facts}
            verified = (
                all(v == facts[0] for v in facts)
                and (facts[0].get("mpn") or facts[0].get("article"))
                and (facts[0].get("brand") or facts[0].get("manufacturer"))
                and any(
                    facts[0].get(k)
                    for k in ("execution", "variant", "configuration", "configuration_key", "size")
                )
            )
            if verified or (profile == LD_PRIDE_PROFILE and len(marks) == 1 and None not in marks):
                target = min(ids, key=lambda pid: (catalog[pid]["created_at"], pid))
                attach = tuple(k for k in group if entries[k].product in (None, target))
                assign(attach, [target], entries, catalog, plan)
                for k in group:
                    if entries[k].product and entries[k].product != target:
                        plan.targets[k] = entries[k].product
                continue
        if n in rejected or changes_existing:
            for k in group:
                if entries[k].product:
                    plan.targets[k] = entries[k].product
                else:
                    if profile == "ldrf":
                        entries[k].values["_ldrf_reason"] = (
                            "ambiguous_existing" if changes_existing else "protected_existing"
                        )
                    assign((k,), (), entries, catalog, plan)
            continue
        incumbents = sorted(
            (p for p in ids if keepers[p] in group), key=lambda p: (catalog[p]["created_at"], p)
        )
        assign(
            group,
            incumbents,
            entries,
            catalog,
            plan,
            split=any(len(memberships[p]) > 1 for p in ids),
        )
    if changed:
        rebuild_changed(plan, entries, catalog, replacements)
    if profile == "ldrf":
        if plan.moves or plan.redirects or plan.replaced or plan.previous:
            raise Conflict("Загрузка ЛД требует проверки изменения прежних связей")
        for key, _, row in incoming:
            if row["_identity"].get("_ldrf_ambiguous_sku"):
                row["_identity"]["_ldrf_reason"] = "duplicate_product_sku"
            elif not entries[key].offer and plan.targets[key] not in catalog:
                reason = (
                    row["_identity"].get("_ldrf_conflict")
                    or row["_identity"].get("_ldrf_pending")
                    or "no_unique_match"
                )
                row["_identity"].setdefault("_ldrf_reason", reason)
    if profile == "rosma_xls":
        # Если первым был дистрибьютор, сохраняем его UUID, но показываем полное
        # название изготовителя. Существующие разногласия не исправляем вслепую.
        for key in incoming_keys:
            target = plan.targets[key]
            row = entries[key]
            if row.product is not None or target not in catalog:
                continue
            previous = catalog[target]
            if row.values["name"] != previous["name"]:
                card = plan.cards.setdefault(
                    target,
                    {k: previous[k] for k in ("name", "mpn", "unit", "manufacturer", "attributes")},
                )
                card["name"] = row.values["name"]
    return plan


def detach_replacements(
    plan: Plan, entries: dict[Key, Item], groups: list, replacements: set[Key]
) -> None:
    """Старый UUID остаётся у прежнего исполнения, даже если изменился его якорь."""
    affected = set(plan.changed.values())
    plan.affected.update(affected)
    keep = {}
    for key, item in entries.items():
        if item.product in affected:
            # При одновременной правке всех строк отдаём приоритет уточнению перед заменой.
            priority = (key in replacements, key in plan.changed, key)
            if item.product not in keep or priority < keep[item.product]:
                keep[item.product] = priority
    for group in groups:
        for key in group:
            if key not in plan.changed:
                continue
            item = entries[key]
            pid = item.product
            other = any(entries[k].product and entries[k].product != pid for k in group)
            if keep[pid][-1] not in group or (key in replacements and other):
                item.product = None


def rebuild_changed(
    plan: Plan, entries: dict[Key, Item], catalog: dict, replacements: set[Key]
) -> None:
    """Проецирует обе стороны переноса только из своих предложений."""
    for key, pid in plan.changed.items():
        target = plan.targets[key]
        item = entries[key]
        plan.affected.add(target)
        if pid != target:
            plan.previous[item.offer] = pid
    members = defaultdict(list)
    for k, item in entries.items():
        pid = plan.targets.get(k, item.product)
        if pid in plan.affected:
            members[pid].append(k)
    for pid, keys in members.items():
        if pid not in catalog or pid in plan.redirects:
            continue
        if all(k in replacements and plan.changed[k] == pid for k in keys):
            plan.replaced.add(pid)
        plan.cards.pop(pid, None)
        assign(tuple(keys), [pid], entries, catalog, plan, split=True)
    for key, pid in plan.changed.items():
        if plan.targets[key] == pid:
            plan.moves.pop(entries[key].offer, None)


def assign(
    group: tuple,
    incumbents: tuple | list,
    entries: dict,
    catalog: dict,
    plan: Plan,
    *,
    split: bool = False,
) -> None:
    """Выбирает основную карточку и готовит переносы без изменения исходных строк."""
    target = incumbents[0] if incumbents else uuid4()
    base = catalog.get(target, {})
    attrs = dict(base.get("attributes", {}))
    ordered = sorted(group, key=lambda k: (entries[k].product != target, k))
    values = {}
    for k in ordered:
        for name, value in entries[k].values.items():
            values.setdefault(name, value)
        plan.targets[k] = target
        item = entries[k]
        if item.offer and item.product != target:
            plan.moves[item.offer] = target
    card = {
        key: (None if split else base.get(key)) or values.get(key)
        for key in ("name", "mpn", "unit", "manufacturer")
    }
    if (split or not base) and (size := inlet(entries[ordered[0]].values)):
        if all(inlet(entries[k].values) == size for k in ordered):
            card["name"] = f"{card['name']} · вход {size}"
    for name in _ATTRS:
        if split:
            attrs.pop(name, None)
        if values.get(name) and not attrs.get(name):
            attrs[name] = values[name]
    if len(group) > 1 or "identity_anchor" in attrs:
        previous = attrs.get("identity_anchor")
        if not previous or (UUID(previous[0]), previous[1]) not in group:
            attrs["identity_anchor"] = [str(ordered[0][0]), ordered[0][1]]
    card["attributes"] = attrs
    if not base or any(base.get(k) != v for k, v in card.items()):
        plan.cards[target] = card
    for absorbed in incumbents[1:]:
        plan.redirects[absorbed] = target
        cross_supplier = len({entries[k].supplier for k in group}) > 1
        if sum(e["cross_supplier"] == cross_supplier for e in plan.examples) < 30:
            plan.examples.append(
                {
                    "cross_supplier": cross_supplier,
                    "from": str(absorbed),
                    "to": str(target),
                    "offers": [
                        {
                            "supplier": str(entries[k].supplier),
                            **{
                                f: entries[k].values.get(f)
                                for f in (
                                    "name",
                                    "article",
                                    "mpn",
                                    "brand",
                                    "technical_characteristics",
                                )
                            },
                        }
                        for k in ordered[:6]
                    ],
                }
            )


def _supplier_titles(plan, cards, raw, incoming):
    """Название после сопоставления. Чужие и исправленные вручную заголовки не меняем."""
    previous = {(r["source_id"], r["source_item_key"]): r for r in raw}
    counts = Counter(r["product_id"] for r in raw)
    for key, _, context in incoming:
        if not (title := context.get("source_display")):
            continue
        pid = plan.targets[key]
        owner = [str(key[0]), key[1]]
        old = previous.get(key)
        card = plan.cards.get(pid) or cards[pid]
        anchor = card["attributes"].get("identity_anchor")
        if anchor and anchor != owner:
            continue
        if pid in cards:
            if not old or old["product_id"] != pid or cards[pid]["name"] != old["original_name"]:
                continue
            if (not anchor and counts[pid] != 1) or cards[pid]["name"] == title:
                continue
        plan.cards.setdefault(pid, card.copy())["name"] = title


def _adl_titles(plan, cards, raw, incoming):
    """Показываем заголовок после сопоставления, только на собственной карточке АДЛ."""
    previous = {(r["source_id"], r["source_item_key"]): r for r in raw}
    counts = Counter(r["product_id"] for r in raw)
    for key, values, context in incoming:
        pid = plan.targets[key]
        title = context.get("adl_display", values["name"])
        owner = [str(key[0]), key[1]]
        old = previous.get(key)
        if pid in cards:
            card = cards[pid]
            if not old or old["product_id"] != pid or card["name"] != old["original_name"]:
                continue
            anchor = card["attributes"].get("identity_anchor")
            if (anchor and anchor != owner) or (not anchor and counts[pid] > 1):
                continue
            prior = (old.get("facts") or {}).get("model")
            current = card["attributes"].get("model")
            new = values.get("model")
            # При повторной поставке меняем лишь прежнее значение этого источника.
            # Заполненная модель другой карточки или чужого якоря неприкосновенна.
            if current == prior and current != new:
                dest = plan.cards.setdefault(pid, card.copy())
                attrs = dest["attributes"].copy()
                if attrs.get("identity_anchor", owner) == owner:
                    if new:
                        attrs["model"] = new
                    else:
                        attrs.pop("model", None)
                    dest["attributes"] = attrs
            if card["name"] == title and pid not in plan.cards:
                continue
            plan.cards.setdefault(pid, card.copy())
        target = plan.cards[pid]
        if target["attributes"].get("identity_anchor", owner) == owner:
            target["name"] = title


class ProductIdentityRepository:
    """Один планировщик для команды консолидации и транзакции импорта."""

    def __init__(self, engine: AsyncEngine, batch_size: int):
        self.engine = engine
        self.batch_size = batch_size

    @timed
    async def plan(
        self,
        conn: AsyncConnection,
        incoming: list | None = None,
        source: dict | None = None,
        *,
        product_ids: set[UUID] | None = None,
        preview_identity: dict[UUID, dict] | None = None,
    ) -> tuple[Plan, dict]:
        """Планирует импорт либо сверку карточек со всеми их исходными предложениями."""
        if product_ids is not None and (incoming is not None or source is not None):
            raise ValueError("Нельзя ограничить набор кандидатов во время импорта")
        if preview_identity is not None and product_ids is None:
            raise ValueError("Предварительный расчёт требует явного перечня карточек")
        scope = list(product_ids) if product_ids is not None else None
        if source and source.get("recovery"):
            scope = await recovery_candidates(conn, source, incoming)
        elif source and source.get("config", {}).get("parser") and incoming is not None:
            scope = await candidate_products(conn, source, incoming)
        cards = {
            r["id"]: dict(r)
            for r in (
                await conn.execute(
                    select(
                        *(c for c in products.c if c.name != "attributes"),
                        (
                            products.c.attributes - "characteristics" - "characteristic_provenance"
                        ).label("attributes"),
                        manufacturers.c.name.label("manufacturer"),
                    )
                    .outerjoin(manufacturers)
                    .where(
                        products.c.archived_at.is_(None),
                        *(
                            [products.c.id == any_(bindparam("scope", type_=ARRAY(Uuid)))]
                            if scope is not None
                            else []
                        ),
                    ),
                    {"scope": scope} if scope is not None else {},
                )
            ).mappings()
        }
        ldrf = bool(source and source.get("adapter") == "ldrf")
        cnp = bool(source and source.get("adapter") == "cnp")
        ridan = bool(source and source.get("adapter") == "ridan")
        query = _LOAD_SQL
        if scope is not None:
            query += " WHERE o.product_id=ANY(CAST(:scope AS uuid[]))"
        raw = (
            (await conn.execute(text(query), {"scope": scope, "ldrf": ldrf or cnp or ridan}))
            .mappings()
            .all()
        )
        mappings_by_product = defaultdict(set)
        for pid, guid, characteristic in await conn.execute(
            select(
                mappings.c.product_id, mappings.c.onec_guid, mappings.c.onec_characteristic_guid
            ).where(mappings.c.revoked_at.is_(None))
        ):
            mappings_by_product[pid].add((guid, characteristic))
        scopes_by_product = defaultdict(set)
        for pid, supplier, scope in await conn.execute(
            text("""
            SELECT s.product_id,a.supplier_id,(to_jsonb(s)-'id'-'product_id')::text
            FROM discount_rule_scopes s JOIN discount_rules r ON r.id=s.rule_id
            JOIN agreement_revisions v ON v.id=r.revision_id JOIN agreements a ON a.id=v.agreement_id
            WHERE s.product_id IS NOT NULL AND s.retired_at IS NULL""")
        ):
            scopes_by_product[pid].add((supplier, scope))
        manufacturer_scopes = set(
            (
                await conn.execute(
                    text("""
            SELECT DISTINCT a.supplier_id,m.normalized_name FROM discount_rule_scopes s
            JOIN manufacturers m ON m.id=s.manufacturer_id JOIN discount_rules r ON r.id=s.rule_id
            JOIN agreement_revisions v ON v.id=r.revision_id JOIN agreements a ON a.id=v.agreement_id
            """)
                )
            ).all()
        )
        referenced = set((await conn.execute(select(candidates.c.product_id).distinct())).scalars())
        series = (
            (
                await conn.execute(
                    text("""
                SELECT DISTINCT x.id, a.id FROM operation_log l
                JOIN supplier_sources a ON a.id=l.source_id AND a.supplier_id=l.supplier_id
                JOIN supplier_sources x ON x.supplier_id=a.supplier_id
                    AND x.id::text=l.details->>'previous_xlsx_source'
                JOIN suppliers s ON s.id=a.supplier_id
                WHERE l.action='source_update' AND l.result='succeeded'
                    AND a.kind='openapi' AND a.adapter=:adapter AND a.code='main'
                    AND x.kind='xlsx' AND x.code='vi-xlsx'
                    AND s.inn=:inn AND s.kpp=:kpp AND s.archived_at IS NULL
                """),
                    {"adapter": ADAPTER, "inn": INN, "kpp": KPP},
                )
            )
            .tuples()
            .one_or_none()
        )

        # Ни разделение, ни консолидация не должны перенести ручную привязку или историю спора.
        frozen = set(
            (
                await conn.execute(
                    text("""
            SELECT product_id FROM source_conflicts WHERE product_id IS NOT NULL AND
                decision IN ('different','same')
            UNION SELECT o.product_id FROM source_conflicts c JOIN supplier_offers o ON o.id=c.result_offer_id
            WHERE c.decision='different'
        """)
                )
            ).scalars()
        )

        # После перехода с прежней серии повторный импорт открытого каталога
        # не меняет UUID у уже зарегистрированных предложений отключённой серии.
        if source and series and any(r["source_id"] == series[1] for r in raw):
            frozen.update(r["product_id"] for r in raw if r["source_id"] == series[0])

        def compute() -> Plan:
            entries = {}
            populated = Counter(r["product_id"] for r in raw)
            for r in raw:
                pid = r["product_id"]
                if pid not in cards:
                    raise Conflict("Предложение ссылается на архивированный товар")
                card = cards[pid]
                base = {}
                if populated[pid] == 1 and "identity_anchor" not in card["attributes"]:
                    base = known({**card, **card["attributes"]})
                vals = {
                    **base,
                    **(r["facts"] or {}),
                    **known(
                        {
                            "name": r["adl_name"] or r["original_name"],
                            "article": r["supplier_article"],
                            "mpn": r["mpn_raw"],
                            "brand": r["original_brand"],
                            "manufacturer": r["original_manufacturer"],
                        }
                    ),
                }
                # Для адресной сверки проецируем свою исходную строку без сводных полей карточки.
                if preview_identity is not None and r["id"] in preview_identity:
                    vals = preview_identity[r["id"]]
                if ldrf:
                    vals["ldrf_peer"] = True
                facts = known(vals)
                if cnp or ridan:
                    facts["param"] = vals.get("param")
                    if reason := vals.get("_cnp_reason"):
                        facts["_cnp_reason"] = reason
                    if ridan:
                        for field in ("_ridan_reason", "_ridan_review"):
                            if field in vals:
                                facts[field] = vals[field]
                entries[(r["source_id"], r["source_item_key"])] = Item(
                    pid, r["id"], r["supplier_id"], facts
                )
            for pid in cards.keys() - populated.keys():
                entries[_ZERO, str(pid)] = Item(
                    pid, None, None, known({**cards[pid], **cards[pid]["attributes"]})
                )
            plan = make_plan(
                cards,
                entries,
                incoming or [],
                source or {},
                mappings_by_product,
                scopes_by_product,
                referenced,
                manufacturer_scopes,
                vi_order_pairs(raw, incoming or [], series),
                frozen,
            )
            if source and source.get("adapter") == "adl":
                _adl_titles(plan, cards, raw, incoming or [])
            if incoming and any("source_display" in c for _, _, c in incoming):
                _supplier_titles(plan, cards, raw, incoming)
            return plan

        return await asyncio.to_thread(compute), cards

    async def apply(self, conn: AsyncConnection, plan: Plan, old: dict, actor: str) -> None:
        """Переносит ссылки и архивирует карточки одной транзакцией, сохраняя версии и наблюдения."""
        maker_values = {
            normalized(c["manufacturer"]): c["manufacturer"]
            for c in plan.cards.values()
            if c["manufacturer"]
        }
        maker_ids = {}
        for batch in batches(list(maker_values), self.batch_size):
            await conn.execute(
                upsert(manufacturers)
                .values(
                    [{"id": uuid4(), "name": maker_values[k], "normalized_name": k} for k in batch]
                )
                .on_conflict_do_nothing(index_elements=[manufacturers.c.normalized_name])
            )
            maker_ids.update(
                (
                    await conn.execute(
                        select(manufacturers.c.normalized_name, manufacturers.c.id).where(
                            manufacturers.c.normalized_name.in_(batch)
                        )
                    )
                ).all()
            )
        new, changed = [], []
        for pid, card in plan.cards.items():
            values = {
                "name": card["name"],
                "mpn": card["mpn"],
                "unit": card["unit"],
                "attributes": card["attributes"],
                "manufacturer_id": maker_ids.get(normalized(card["manufacturer"])),
                "normalized_mpn": normalized(card["mpn"]) or None,
            }
            if pid in old:
                changed.append({"pid": pid, **values})
            else:
                new.append({"id": pid, "identity_key": "product:" + pid.hex, **values})
        for batch in batches(new, self.batch_size):
            await conn.execute(insert(products), batch)
        for batch in batches(changed, self.batch_size):
            stmt = (
                update(products)
                .where(products.c.id == bindparam("pid"))
                .values(
                    **{k: bindparam("v_" + k) for k in batch[0] if k not in {"pid", "attributes"}},
                    attributes=bindparam("v_attributes", type_=JSONB).op("||")(
                        text(
                            "coalesce((SELECT jsonb_object_agg(key,value) FROM jsonb_each(products.attributes) WHERE key IN ('characteristics','characteristic_provenance')), '{}'::jsonb)"
                        )
                    ),
                    updated_at=func.now(),
                )
            )
            await conn.execute(
                stmt,
                [{("v_" + k if k != "pid" else k): v for k, v in row.items()} for row in batch],
            )
        for batch in batches(list(plan.replaced), self.batch_size):
            await conn.execute(
                update(mappings)
                .where(mappings.c.product_id.in_(batch), mappings.c.revoked_at.is_(None))
                .values(revoked_at=func.now())
            )
            await conn.execute(
                text("""UPDATE discount_rule_scopes SET retired_at=now()
                WHERE product_id=ANY(CAST(:ids AS uuid[])) AND retired_at IS NULL"""),
                {"ids": list(batch)},
            )
            await log(
                conn,
                "source_replacement",
                actor,
                "succeeded",
                details={"products": [str(pid) for pid in batch]},
            )
        if plan.moves or plan.redirects or plan.replaced:
            await self.transfer(conn, plan, actor)

    async def transfer(self, conn: AsyncConnection, plan: Plan, actor: str) -> None:
        """Обновляет в том числе устаревшие ссылки и сбрасывает открытые расчёты."""
        affected = set(
            chain(
                plan.redirects,
                plan.redirects.values(),
                plan.moves.values(),
                plan.previous.values(),
                plan.replaced,
            )
        )
        preview_sessions = (
            select(items.c.session_id)
            .join(candidates, candidates.c.item_id == items.c.id)
            .where(
                candidates.c.product_id
                == any_(bindparam("affected_ids", list(affected), type_=ARRAY(Uuid)))
            )
        )
        draft_ids = list(
            (
                await conn.execute(
                    select(sessions.c.id).where(
                        sessions.c.id.in_(preview_sessions),
                        sessions.c.status.in_(("draft", "previewed")),
                    )
                )
            ).scalars()
        )
        if draft_ids:
            selected = any_(bindparam("draft_ids", draft_ids, type_=ARRAY(Uuid)))
            await conn.execute(
                update(sessions)
                .where(sessions.c.id == selected)
                .values(status="draft", preview=None, revision=sessions.c.revision + 1)
            )
            await conn.execute(
                update(allocations)
                .where(
                    allocations.c.item_id.in_(
                        select(items.c.id).where(items.c.session_id == selected)
                    )
                )
                .values(calculation_snapshot=None)
            )
        for batch in batches(list(plan.moves.items()), self.batch_size):
            affected.update(
                await conn.scalars(
                    select(offers.c.product_id).where(offers.c.id.in_([oid for oid, _ in batch]))
                )
            )
            params = {"old": [a for a, b in batch], "new": [b for a, b in batch]}
            await conn.execute(
                text("""UPDATE supplier_offers o SET product_id=x.target
                FROM unnest(CAST(:old AS uuid[]),CAST(:new AS uuid[])) x(id,target) WHERE o.id=x.id"""),
                params,
            )
            await conn.execute(
                text("""UPDATE procurement_candidates c SET product_id=x.target
                FROM offer_versions v JOIN unnest(CAST(:old AS uuid[]),CAST(:new AS uuid[])) x(id,target) ON x.id=v.offer_id
                WHERE c.offer_version_id=v.id"""),
                params,
            )
        # Дубликаты одной активной связи сохраняют UUID и свидетельства в отозванной записи.
        for batch in batches(list(plan.redirects.items()), self.batch_size):
            params = {"old": [a for a, b in batch], "new": [b for a, b in batch]}
            cte = "WITH moved AS (SELECT * FROM unnest(CAST(:old AS uuid[]), CAST(:new AS uuid[])) m(id,target)) "
            await conn.execute(
                text(
                    cte
                    + """ , ranked AS (
                SELECT p.id,row_number() OVER (PARTITION BY coalesce(m.target,p.product_id),p.onec_guid,p.onec_characteristic_guid
                    ORDER BY (m.id IS NOT NULL),p.confirmed_at,p.id) AS n
                FROM product_mappings p LEFT JOIN moved m ON p.product_id=m.id
                WHERE p.revoked_at IS NULL AND (m.id IS NOT NULL OR p.product_id IN(SELECT target FROM moved)))
                UPDATE product_mappings p SET revoked_at=now() FROM ranked r WHERE p.id=r.id AND r.n>1"""
                ),
                params,
            )
            for table in ("product_mappings", "discount_rule_scopes", "procurement_candidates"):
                await conn.execute(
                    text(
                        cte
                        + f"UPDATE {table} t SET product_id=m.target FROM moved m WHERE t.product_id=m.id"
                    ),
                    params,
                )
            await conn.execute(
                text(
                    cte
                    + """UPDATE products p SET attributes=p.attributes || jsonb_build_object('merged_into',m.target),
                 updated_at=now() FROM moved m WHERE p.archived_at IS NOT NULL AND p.attributes->>'merged_into'=m.id::text"""
                ),
                params,
            )
            await conn.execute(
                text(
                    cte
                    + """UPDATE products p SET archived_at=now(),updated_at=now(),
                attributes=p.attributes || jsonb_build_object('merged_into',m.target) FROM moved m WHERE p.id=m.id"""
                ),
                params,
            )
            await log(
                conn,
                "product_merge",
                actor,
                "succeeded",
                details={"redirects": {str(a): str(b) for a, b in batch}},
            )

        await refresh_products(conn, affected)

    @timed
    async def run(self, *, apply: bool) -> dict:
        """Проверяет план или применяет его и откатывает изменения при расхождении инвариантов."""
        start = perf_counter()
        async with self.engine.begin() as conn:
            await catalog_lock(conn)
            before = await integrity(conn)
            plan, old = await self.plan(conn)
            if apply:
                await self.apply(conn, plan, old, "cli")
            after = await integrity(conn)
            stable = before.keys() - {"active_products", "archived_products", "multiple_suppliers"}
            if any(before[k] != after[k] for k in stable):
                raise Conflict("Нарушен инвариант сохранности каталога")
            created = len(plan.cards.keys() - old.keys())
            if apply and (
                after["active_products"]
                != before["active_products"] + created - len(plan.redirects)
                or after["archived_products"] != before["archived_products"] + len(plan.redirects)
            ):
                raise Conflict("Число карточек расходится с результатом переноса")
            return {
                "mode": "apply" if apply else "diagnose",
                "before": before,
                "after": after,
                "merged": len(plan.redirects),
                "created": created,
                "enriched": len(plan.cards) - created,
                "comparisons": plan.comparisons,
                "refusals": dict(plan.reasons),
                "examples": plan.examples,
                "seconds": elapsed(start),
            }


def batches[T](values: list[T], size: int) -> Iterator[list[T]]:
    """Ограничивает размер запросов при пакетной записи и переносе ссылок."""
    for index in range(0, len(values), size):
        yield values[index : index + size]


async def integrity(conn: AsyncConnection) -> dict[str, Any]:
    """Проверяет ссылки, число записей и контрольную сумму текущих версий каждого предложения."""
    row = (
        (
            await conn.execute(
                text("""
      SELECT (SELECT count(*) FROM products WHERE archived_at IS NULL) AS active_products,
      (SELECT count(*) FROM products WHERE archived_at IS NOT NULL) AS archived_products,
      (SELECT count(*) FROM suppliers) AS suppliers, count(*) AS offers,
      count(*) FILTER(WHERE o.is_available_in_source) AS active_offers,
      (SELECT count(*) FROM offer_versions) AS versions,(SELECT count(*) FROM price_list_items) AS observations,
      (SELECT count(*) FROM price_lists) AS price_lists,(SELECT count(*) FROM product_mappings) AS mappings,
      (SELECT count(*) FROM discount_rule_scopes) AS scopes,(SELECT count(*) FROM procurement_candidates) AS candidates,
      (SELECT count(*) FROM order_plans) AS plans,
      (SELECT coalesce(sum(hashtextextended(ROW(id,snapshot)::text,0)),0)::text FROM order_plans) AS plan_checksum,
      (SELECT coalesce(sum(hashtextextended(ROW(id,snapshot)::text,0)),0)::text FROM order_plan_items) AS plan_items_checksum,
      (SELECT count(*) FROM procurement_candidates c JOIN offer_versions v ON v.id=c.offer_version_id
        JOIN supplier_offers o ON o.id=v.offer_id WHERE o.product_id<>c.product_id) AS invalid_candidates,
      coalesce(sum(hashtextextended(ROW(o.id,o.current_version_id,v.value_hash,v.price_with_vat,v.price_without_vat,v.listed_price)::text,0)),0)::text AS current_prices_checksum,
      count(*) FILTER(WHERE p.id IS NULL OR p.archived_at IS NOT NULL OR v.id IS NULL OR v.offer_id<>o.id) AS invalid_offers,
      (SELECT count(*) FROM (SELECT product_id FROM supplier_offers WHERE is_available_in_source GROUP BY product_id HAVING count(DISTINCT supplier_id)>1) m) AS multiple_suppliers,
      (SELECT count(*)-count(DISTINCT identity_key) FROM products) AS duplicate_product_keys,
      (SELECT count(*) FROM products a LEFT JOIN products b ON b.id::text=a.attributes->>'merged_into'
       WHERE a.attributes ? 'merged_into' AND (a.archived_at IS NULL OR b.id IS NULL OR b.archived_at IS NOT NULL)) AS invalid_aliases,
      (SELECT count(*) FROM (SELECT product_id FROM product_mappings UNION ALL SELECT product_id FROM discount_rule_scopes WHERE product_id IS NOT NULL
        UNION ALL SELECT product_id FROM procurement_candidates) r LEFT JOIN products t ON t.id=r.product_id WHERE t.id IS NULL OR t.archived_at IS NOT NULL) AS invalid_references
      FROM supplier_offers o LEFT JOIN products p ON p.id=o.product_id LEFT JOIN offer_versions v ON v.id=o.current_version_id
    """)
            )
        )
        .mappings()
        .one()
    )
    if any(
        row[k]
        for k in (
            "invalid_offers",
            "invalid_candidates",
            "duplicate_product_keys",
            "invalid_aliases",
            "invalid_references",
        )
    ):
        raise Conflict("Найдены повреждённые ссылки или идентификаторы каталога")
    return dict(row)
