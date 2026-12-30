# app/infrastructure/database/specification.py
"""Пакетные выборки товаров, коммерческих условий и состояния поискового индекса."""

import re
from collections import defaultdict
from contextlib import nullcontext
from datetime import date
from functools import wraps
from uuid import UUID

from sqlalchemy import case, func, literal, or_, select, true, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.application.specification_name_matching import SearchUnavailable
from app.application.supplier_enrichment import product_url
from app.application.vi_openapi import MOSCOW
from app.domain.catalog import fingerprint
from app.domain.catalog_characteristics import visible_attributes
from app.domain.cnp import RETAIL as CNP_RETAIL
from app.domain.ld_fittings import ld_source_key
from app.domain.specification_article_codes import DASHES, article, spellings, title_key
from app.domain.specification_candidates import index_spellings, token_pattern
from app.domain.xlsx_profile import ZENON_SKU
from app.infrastructure.database import currencies
from app.infrastructure.database.active_offers import active_offer, has_active_offer, offer_tables
from app.infrastructure.database.catalog import (
    CurrentPrices,
    currency_columns,
    ld_fitting_products,
    like,
    price_observations,
    undated_price,
)
from app.infrastructure.database.fiztech import thermometer_products
from app.infrastructure.database.index_delivery import IndexDelivery
from app.infrastructure.database.schema import (
    index_changes,
    manufacturers,
    observations,
    offers,
    products,
    sources,
    suppliers,
    versions,
)

BATCH_QUERIES = 12


def _search_operation(fn):
    """Таймаут независимого чтения не должен отменять уже полученную выдачу."""

    @wraps(fn)
    async def lookup(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except PoolTimeout as error:
            raise SearchUnavailable("Пул подключений каталога занят") from error
        except DBAPIError as error:
            if not error.connection_invalidated and getattr(error.orig, "sqlstate", "") != "57014":
                raise
            raise SearchUnavailable("Запрос поиска прерван") from error

    return lookup


def candidate_query(plan, slot: int = 0):
    seeds = {s for word in plan["anchors"] for s in index_spellings(word)}
    indexed = or_(*(products.c.name.ilike(like(s), escape="\\") for s in sorted(seeds)))
    # Сначала GIN ограничивает набор карточек, затем проверяем границы и читаем их JSONB.
    candidates = (
        select(products.c.id, products.c.name, products.c.attributes)
        .where(products.c.archived_at.is_(None), indexed, has_active_offer(products.c.id))
        .cte(f"candidate_{slot}")
        .prefix_with("MATERIALIZED")
    )
    name = candidates.c.name

    def matches(words):
        return name.op("~*")("|".join(token_pattern(w) for w in words))

    named = [case((matches([hint]), 1), else_=0) for hint in plan["hints"]]
    structured = [
        case((candidates.c.attributes["characteristics"].contains([f]), 2), else_=0)
        for f in plan["facts"]
    ]
    rank = sum([*named, *structured], 0)
    stmt = select(candidates.c.id).where(matches(plan["anchors"]))
    if identifiers := plan.get("identifiers"):
        stmt = stmt.order_by(case((matches(identifiers), 1), else_=0).desc())
    if named or structured:
        stmt = stmt.order_by(rank.desc())
    return stmt.order_by(candidates.c.id).limit(24)


def strategy_query(plan: dict, slot: int = 0):
    """Один индексный отбор на семейство и раздельный верх выдачи каждой комбинации."""
    terms = sorted({s for a in plan["anchors"] for s in index_spellings(a) if len(s) >= 3})
    if not terms:
        raise ValueError("Нет индексируемой основы запроса")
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
    indexed = func.catalog_offer_text(*cols)

    def contains_term(column):
        return or_(*(column.ilike(like(t), escape="\\") for t in terms))

    # Включаем имена действующих предложений, даже если заголовок карточки сокращён.
    suppliers_found = (
        select(
            offers.c.product_id.label("id"),
            offers.c.original_name.label("name"),
            products.c.attributes,
        )
        .select_from(offer_tables())
        .where(active_offer(), contains_term(indexed))
    )
    seeds = (
        union_all(
            select(products.c.id, products.c.name, products.c.attributes).where(
                products.c.archived_at.is_(None),
                contains_term(products.c.name),
                has_active_offer(products.c.id),
            ),
            suppliers_found,
        )
        .cte(f"seed_{slot}")
        .prefix_with("MATERIALIZED")
    )
    features = []
    for role, signal in plan["signals"].items():
        hit = or_(
            seeds.c.name.op("~*")(signal["pattern"]),
            *(
                seeds.c.attributes["characteristics"].contains([attr])
                for attr in signal["properties"]
            ),
        )
        features.append(func.bool_or(hit).label(role))
    scores = (
        select(seeds.c.id, *features)
        .group_by(seeds.c.id)
        .cte(f"score_{slot}")
        .prefix_with("MATERIALIZED")
    )
    rank = sum(case((scores.c[k], v["weight"]), else_=0) for k, v in plan["signals"].items())
    # Не более шести срезов по восемь позиций, без перебора комбинаций.
    return union_all(
        *(
            select(scores.c.id)
            .where(*(scores.c[role] for role in group))
            .order_by(rank.desc(), scores.c.id)
            .limit(8)
            for group in plan["groups"]
        )
    )


def profile_query(plan, slot: int = 0):
    """Два индексных прохода. Совпадения в полях предложения не зависят от названия карточки."""
    idx = func.catalog_offer_text(
        *[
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
    )

    def branch(terms, limit, field):
        found = (
            select(offers.c.product_id.label("pid"), offers.c.original_name.label("title"))
            .select_from(offer_tables())
            .where(
                active_offer(),
                or_(*(idx.ilike(like(seed), escape="\\") for seed in terms)),
            )
            .cte(f"profile_{slot}_{field}")
            .prefix_with("MATERIALIZED")
        )

        def signal(k):
            escaped = re.escape(k).replace(r"\.", "[.,]")
            escaped = re.sub(r"(?<=\d)[хx](?=\d)", "[xх×*]", escaped)
            if k[0].isdigit():
                escaped = "(^|[^0-9])" + escaped
            if k[-1].isdigit():
                escaped += "([^0-9]|$)"
            return case((found.c.title.op("~*")(escaped), 1), else_=0)

        rank = sum((signal(h) for h in plan["hints"] if 0 < len(h) <= 80), literal(0))
        return (
            select(found.c.pid.label("id"))
            .group_by(found.c.pid)
            .order_by(func.max(rank).desc(), found.c.pid)
            .limit(limit)
        )

    by_name = branch(plan["anchors"], 144 if plan.get("extended") else 48, "name")
    if 3 <= len(plan["code"]) <= 100:
        return union_all(branch([plan["code"]], 32, "code"), by_name)
    return by_name


def _adl_item_name():
    """В подбор передаём техническую строку АДЛ, в полнотекстовый и векторный индекс — заголовок."""
    technical = (
        select(observations.c.original_payload["name"].astext)
        .where(
            observations.c.offer_id == offers.c.id,
            observations.c.source_id == offers.c.source_id,
            observations.c.is_primary,
            observations.c.price_list_id.is_not(None),
            observations.c.id >= offers.c.identity_from_item,
        )
        .order_by(observations.c.id.desc())
        .limit(1)
        .correlate(offers)
        .scalar_subquery()
    )
    return case((sources.c.adapter == "adl", technical))


class SpecificationCatalog(IndexDelivery):
    def __init__(self, engine, agreements):
        self.engine = engine
        self.agreements = agreements

    async def thermometers(self, queries: dict) -> dict:
        """Собираем все исполнения модели из действующей версии, без сортировки по цене."""
        # Один пакет на группу. У длинных штоков могут быть ограничения
        # и при этом ни одной применимой ценовой строки.
        fields = ("model", "ip", "diameter_mm", "axis", "stem", "orientation", "sleeve_material")
        groups = defaultdict(list)
        for key, query in queries.items():
            groups[tuple((k, query[k]) for k in fields if k in query)].append(key)
        statements = []
        for index, terms in enumerate(groups):
            matches = thermometer_products(dict(terms))
            statements.append(
                matches.with_only_columns(
                    literal(index).label("group_id"),
                    offers.c.product_id,
                    offers.c.id.label("offer_id"),
                    offers.c.original_name,
                    versions.c.source_terms["thermo"].label("thermo"),
                )
            )
        result = defaultdict(list)
        async with self.engine.connect() as conn:
            for start in range(0, len(statements), BATCH_QUERIES):
                stmt = union_all(*statements[start : start + BATCH_QUERIES])
                for row in (await conn.execute(stmt)).mappings():
                    if row["thermo"]:
                        result[row["group_id"]].append(dict(row))
        return {key: result[i] for i, ids in enumerate(groups.values()) for key in ids}

    @_search_operation
    async def articles(self, codes: set[str]) -> dict:
        found = await self._article_fields(codes)
        # Код заказа сравниваем целиком по индексу серии, вне индекса MPN.
        skus = sorted(k for k in codes if ZENON_SKU.fullmatch(k))
        if skus:
            async with self.engine.connect() as conn:
                for start in range(0, len(skus), 512):
                    query = (
                        select(offers.c.sku, offers.c.product_id)
                        .select_from(offer_tables())
                        .where(
                            sources.c.config["parser"].astext == "zenon_xlsx",
                            offers.c.source_item_key.in_(skus[start : start + 512]),
                            offers.c.source_item_key == offers.c.sku,
                            active_offer(),
                        )
                    )
                    for sku, pid in await conn.execute(query):
                        found[sku].add(str(pid))
        for key, ids in (await self.article_titles(codes)).items():
            found[key].update(ids)
        return found

    async def _article_fields(self, codes: set[str]) -> dict:
        found = defaultdict(set)
        async with self.engine.connect() as conn:
            queries = sorted({key for code in codes for key in spellings(code)})
            for i in range(0, len(queries), 512):
                keys = queries[i : i + 512]
                ld_codes = defaultdict(list)
                for code in keys:
                    if normalized := ld_source_key(code):
                        ld_codes[normalized].append(code)
                if ld_codes:
                    for key, ident in await conn.execute(ld_fitting_products(list(ld_codes))):
                        for spelling in ld_codes[key]:
                            found[article(spelling)].add(str(ident))
                for col in (products.c.mpn, offers.c.mpn_raw, offers.c.supplier_article):
                    code = func.spec_article(col)
                    stmt = select(code, products.c.id).where(col.is_not(None), code.in_(keys))
                    if col.table is offers:
                        stmt = stmt.select_from(offer_tables()).where(active_offer())
                        if col is offers.c.supplier_article:
                            stmt = stmt.where(
                                or_(
                                    offers.c.mpn_raw == col,
                                    col.is_distinct_from(offers.c.sku)
                                    & col.is_distinct_from(offers.c.ens_number)
                                    & col.is_distinct_from(offers.c.jde_number),
                                )
                            )
                    else:
                        stmt = stmt.where(
                            products.c.archived_at.is_(None), has_active_offer(products.c.id)
                        )
                    for key, ident in await conn.execute(stmt):
                        found[article(key)].add(str(ident))
        return found

    async def article_titles(self, codes: set[str]) -> dict:
        """Полные обозначения в старых прайсах без отдельной колонки MPN. Используем GIN имени."""
        queries = []
        for code in sorted(filter(title_key, codes)):
            pattern = re.escape(code).replace(r"\-", f"[{DASHES}]")
            edge = rf"[\w./+{DASHES[1:]}-]"
            queries.append(
                select(literal(code), products.c.id)
                .where(
                    products.c.archived_at.is_(None),
                    has_active_offer(products.c.id),
                    products.c.name.op("~*")(rf"(?<!{edge}){pattern}(?!{edge})"),
                )
                .limit(51)
            )
        found = defaultdict(set)
        async with self.engine.connect() as conn:
            for start in range(0, len(queries), BATCH_QUERIES):
                for code, pid in await conn.execute(
                    union_all(*queries[start : start + BATCH_QUERIES])
                ):
                    found[code].add(str(pid))
        # Усечённая выдача не может доказывать уникальность.
        return {key: ids for key, ids in found.items() if len(ids) <= 50}

    @_search_operation
    async def additional_candidates(self, plans):
        """Дополняет векторную выдачу адресными запросами к GIN имени и индексам артикулов."""
        exact = await self._article_fields(
            {article(code) for codes, _ in plans.values() for code in codes}
        )
        output = {}
        statements = []
        for row_id, (codes, plan) in plans.items():
            output[row_id] = {pid for code in codes for pid in exact.get(article(code), ())}
            if not isinstance(plan, dict):
                plan = dict(
                    anchors=[a for a, _ in plan],
                    hints=[h for _, group in plan for h in group],
                    facts=[],
                )
            if geometry := plan.get("metallservis_tube"):
                # Не вытесняем обычную текстовую выдачу. У этого источника полное
                # сечение хранится только в параметрах, в имени нет толщины стенки.
                statements.append(
                    select(literal(row_id), offers.c.product_id)
                    .join_from(offers, sources, sources.c.id == offers.c.source_id)
                    .where(
                        sources.c.adapter == "metallservis",
                        offers.c.is_available_in_source.is_(True),
                        offers.c.current_version_id.is_not(None),
                        offers.c.source_details["metallservis"]["series"].astext == "truby",
                        offers.c.source_details["params"].contains(geometry),
                    )
                )
            if plan["anchors"]:
                # Имена CTE уникальны в пределах UNION, независимо от адресов объектов SQLAlchemy.
                slot = len(statements) % BATCH_QUERIES
                query = (
                    profile_query(plan, slot)
                    if plan.get("profile")
                    else strategy_query(plan, slot)
                    if "groups" in plan
                    else candidate_query(plan, slot)
                )
                statements.append(select(literal(row_id), query.subquery().c.id))
        async with self.engine.connect() as conn:
            for start in range(0, len(statements), BATCH_QUERIES):
                for key, pid in await conn.execute(
                    union_all(*statements[start : start + BATCH_QUERIES])
                ):
                    output[key].add(str(pid))
        return {k: sorted(v) for k, v in output.items()}

    @_search_operation
    async def cards(self, ids, *, structured=False) -> dict:
        result = {}
        keys = [UUID(str(i)) for i in set(ids)]
        async with self.engine.connect() as conn:
            for offset in range(0, len(keys), 512):
                batch = keys[offset : offset + 512]
                for row in (
                    await conn.execute(
                        select(
                            products.c.id,
                            products.c.name,
                            products.c.mpn,
                            (
                                products.c.attributes
                                if structured
                                else products.c.attributes
                                - "characteristics"
                                - "characteristic_provenance"
                            ).label("attributes"),
                            manufacturers.c.name.label("manufacturer"),
                        )
                        .outerjoin(manufacturers)
                        .where(products.c.id.in_(batch), products.c.archived_at.is_(None))
                    )
                ).mappings():
                    attrs = row["attributes"]
                    key = str(row["id"])
                    result[key] = dict(
                        product_id=key,
                        name=row["name"],
                        mpn=row["mpn"],
                        manufacturer=row["manufacturer"],
                        **{
                            k: attrs.get(k)
                            for k in (
                                "brand",
                                "model",
                                "technical_characteristics",
                                "series",
                                "mark",
                                "size",
                                "variant",
                                "execution",
                                "configuration",
                                "kit",
                            )
                        },
                        articles=[],
                        names=[],
                    )
                    # Отсутствующее поле не меняет отпечаток прежнего поискового индекса.
                    if attrs.get("characteristic_text"):
                        result[key]["characteristic_text"] = attrs["characteristic_text"]
                    if attrs.get("configuration_key"):
                        result[key]["configuration_key"] = attrs["configuration_key"]
                    if structured:
                        result[key].update(
                            offer_facts=[],
                            attributes=attrs,
                        )
                for row in (
                    await conn.execute(
                        select(
                            offers.c.product_id,
                            offers.c.id,
                            offers.c.mpn_raw,
                            offers.c.supplier_article,
                            offers.c.original_name,
                            (_adl_item_name() if structured else literal(None)).label("adl_name"),
                            (offers.c.source_details if structured else literal(None)).label(
                                "sheet_detail"
                            ),
                            offers.c.sku,
                            offers.c.supplier_id,
                            offers.c.original_brand,
                            offers.c.original_manufacturer,
                            ((sources.c.adapter == "cnp") & (sources.c.code == CNP_RETAIL)).label(
                                "cnp_retail"
                            ),
                            case(
                                (
                                    sources.c.config["parser"].astext == "zenon_xlsx",
                                    suppliers.c.name,
                                )
                            ).label("sku_owner"),
                        )
                        .select_from(offer_tables())
                        .where(offers.c.product_id.in_(batch), active_offer())
                        .order_by(offers.c.id)
                    )
                ).mappings():
                    card = result.get(str(row["product_id"]))
                    if card:
                        if structured:
                            if row["adl_name"]:
                                if card["name"] == row["original_name"]:
                                    card["name"] = row["adl_name"]
                                row = dict(row, original_name=row["adl_name"])
                            card["offer_facts"].append(
                                {
                                    "id": str(row["id"]),
                                    "name": row["original_name"],
                                    **({"cnp_retail": True} if row["cnp_retail"] else {}),
                                    **(
                                        {"metallservis": row["sheet_detail"]}
                                        if (row.get("sheet_detail") or {}).get("metallservis")
                                        else {}
                                    ),
                                    **(
                                        {
                                            "sheet_profile": row["sheet_detail"]["profile"],
                                            "row_name": row["sheet_detail"]["name"],
                                        }
                                        if (row.get("sheet_detail") or {}).get("profile")
                                        and row["sheet_detail"].get("name")
                                        else {}
                                    ),
                                    "sku": row["sku"],
                                    "sku_owner": row["sku_owner"],
                                    "supplier_id": str(row["supplier_id"]),
                                    "mpn": row["mpn_raw"],
                                    "article": row["supplier_article"],
                                    "brand": row["original_brand"],
                                    "manufacturer": row["original_manufacturer"],
                                }
                            )
                        card["brand"] = card["brand"] or row["original_brand"]
                        card["manufacturer"] = card["manufacturer"] or row["original_manufacturer"]
                        for k, c in (("articles", "supplier_article"), ("names", "original_name")):
                            if row[c] and row[c] not in card[k]:
                                card[k].append(row[c])
        if structured:
            active = {key: card for key, card in result.items() if card["offer_facts"]}
            for card in active.values():
                attrs = visible_attributes(
                    card.pop("attributes"), {offer["id"] for offer in card["offer_facts"]}
                )
                card.update(
                    common=attrs.get("characteristics", []),
                    provenance=attrs.get("characteristic_provenance", {}),
                )
                if "characteristic_text" not in attrs:
                    card.pop("characteristic_text", None)
            return active
        # Индекс хранит UUID неархивных карточек даже при временной потере всех предложений.
        for card in result.values():
            card["fingerprint"] = fingerprint(card)
        return result

    async def supplier_rules(self, conn, suppliers: set[str]) -> dict:
        """Определяет зависимые группы до загрузки коммерческих данных большого документа."""
        return await self.agreements.effective_rules(conn, {UUID(s) for s in suppliers})

    async def currency_snapshot(self, day: date) -> dict:
        """Для старой даты регистрируем только пробел, без сетевого вызова на пути расчёта."""
        historical = day < currencies.today()
        async with self.engine.begin() if historical else self.engine.connect() as conn:
            snapshot = await currencies.rate_for(conn, day)
            if historical and currencies.missing(snapshot):
                await currencies.request_day(conn, day)
            return snapshot or dict(day=day.isoformat(), rates={})

    async def commercial(
        self, ids, *, connection=None, rules=None, snapshot=None, target="RUB"
    ) -> tuple[dict, dict]:
        """Возвращает тарифы и правила пакетом, в том числе внутри транзакции подтверждения."""
        grouped = defaultdict(list)
        supplier_ids = set()
        listed, api = price_observations(offers, specification=True)
        keys = [UUID(str(i)) for i in set(ids)]
        async with (
            nullcontext(connection) if connection is not None else self.engine.connect()
        ) as conn:
            prices = CurrentPrices(conn, snapshot, target)
            for offset in range(0, len(keys), 512):
                stmt = (
                    select(
                        offers.c.product_id,
                        offers.c.id.label("offer_id"),
                        offers.c.supplier_id,
                        offers.c.source_id,
                        offers.c.sku,
                        offers.c.vi_state["unconfirmed"].as_boolean().label("vi_unconfirmed"),
                        offers.c.original_name,
                        products.c.name.label("card_name"),
                        products.c.mpn.label("card_mpn"),
                        offers.c.product_url,
                        offers.c.supplier_article,
                        offers.c.mpn_raw,
                        products.c.attributes["model"].astext.label("card_model"),
                        offers.c.source_group_path,
                        products.c.manufacturer_id,
                        products.c.unit.label("product_unit"),
                        suppliers.c.name.label("supplier_name"),
                        versions.c.id.label("offer_version_id"),
                        *[c for c in versions.c if c.name not in {"id", "offer_id"}],
                        listed.c.catalog_seen,
                        listed.c.price_date,
                        undated_price(listed),
                        listed.c.purchase_price_field,
                        listed.c.adl_terms,
                        *currency_columns(),
                        offers.c.source_details,
                        listed.c.vat_by_field,
                        listed.c.catalog_parameters,
                        listed.c.source_unit,
                        api.c.observed_wholesale,
                        api.c.observed_retail,
                        api.c.quote_sku,
                        sources.c.adapter.label("source_adapter"),
                        api.c.quote_region,
                        api.c.quote_seen,
                        sources.c.kind.label("source_kind"),
                        sources.c.revision.label("source_revision"),
                        (
                            sources.c.enabled & sources.c.url.is_not(None) & (sources.c.url != "")
                        ).label("can_refresh"),
                        offers.c.source_item_key,
                        sources.c.last_checked_at.label("source_checked_at"),
                        sources.c.config["region_id"].astext.label("region_id"),
                    )
                    .select_from(
                        offer_tables().join(versions, offers.c.current_version_id == versions.c.id)
                    )
                    .outerjoin(listed, true())
                    .outerjoin(api, true())
                    .where(
                        offers.c.product_id.in_(keys[offset : offset + 512]),
                        active_offer(),
                    )
                )
                if connection is not None:
                    # При фиксации решения версия и доступность не меняются до конца транзакции.
                    stmt = stmt.with_for_update(of=offers, read=True)
                for mapping in (await conn.execute(stmt)).mappings():
                    row = await prices.current(dict(mapping))
                    if row.get("source_adapter") == "metallservis":
                        # Смена координат строки не создаёт ценовой версии.
                        current_terms = (row.get("source_details") or {}).get("metallservis")
                        if current_terms:
                            row["source_terms"] = current_terms
                    if (row.get("source_terms") or {}).get("adl"):
                        row["adl_day"] = prices.day
                    row["quote_currency_confirmed"] = (
                        row["quote_region"] == MOSCOW and row["currency"] == "RUB"
                    )
                    row["product_url"] = product_url(row["product_url"])
                    grouped[str(row["product_id"])].append(row)
                    supplier_ids.add(row["supplier_id"])
            if rules is None:
                rules = await self.agreements.effective_rules(conn, supplier_ids)
        return grouped, rules

    async def export_products(self, selections: set[tuple[str, str | None]]) -> dict:
        """Читает реквизиты выбранных пар карточка–предложение одним запросом по UUID."""
        product_ids = {UUID(pid) for pid, _ in selections}
        offer_ids = {UUID(oid) for _, oid in selections if oid}
        stmt = (
            select(
                products.c.id,
                products.c.name,
                products.c.mpn,
                offers.c.id.label("offer_id"),
                offers.c.original_name,
                offers.c.source_details["profile"].astext.label("profile"),
                offers.c.supplier_article,
                offers.c.mpn_raw,
            )
            .select_from(
                products.outerjoin(
                    offers, (offers.c.product_id == products.c.id) & offers.c.id.in_(offer_ids)
                )
            )
            .where(products.c.id.in_(product_ids))
        )
        result = {}
        async with self.engine.connect() as conn:
            for row in await conn.execute(stmt):
                pid = str(row.id)
                if (pid, None) in selections:
                    result[pid, None] = dict(
                        product_name=row.name, product_article=None, product_mpn=row.mpn
                    )
                if row.offer_id:
                    result[pid, str(row.offer_id)] = dict(
                        product_name=row.original_name
                        if row.profile in {"newinex_xlsx", "kipa_xlsx"}
                        else row.name,
                        product_article=row.supplier_article,
                        product_mpn=row.mpn_raw or row.mpn,
                    )
        return result

    async def page(self, after, limit):
        stmt = (
            select(products.c.id)
            .where(products.c.archived_at.is_(None))
            .order_by(products.c.id)
            .limit(limit)
        )
        if after:
            stmt = stmt.where(products.c.id > UUID(after))
        async with self.engine.connect() as conn:
            return [str(i) for i in await conn.scalars(stmt)]

    async def totals(self):
        async with self.engine.connect() as conn:
            return (
                await conn.scalar(
                    select(func.count())
                    .select_from(products)
                    .where(products.c.archived_at.is_(None))
                ),
                await conn.scalar(select(func.count()).select_from(index_changes)),
            )
