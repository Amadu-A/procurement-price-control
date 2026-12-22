# tests/test_petrovich_publication.py
"""Неполные разделы, единичная цена и время её проверки в изолированной PostgreSQL."""

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.domain.pricing import conditional_amount, estimate
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database.catalog import price_options
from app.infrastructure.database.imports import commercial_hash, listing_time, price_record
from app.infrastructure.database.schema import (
    index_changes,
    listing_pages,
    observations,
    offers,
    products,
    versions,
)
from app.infrastructure.sources import petrovich as p
from scripts import petrovich_archive
from tests.test_petrovich import CARD, CAT, parsed
from tests.test_petrovich_postgres import index, reconcile
from tests.test_postgres import consume, flow  # noqa: F401


def test_jsonl_sale_unit_and_historical_tariff(tmp_path):
    """Восстановление JSONL сохраняет розницу и единицу конкретного предложения."""
    observed = "2026-12-21T12:03:45+03:00"
    source = dict(price_region="Москва")
    rows = [
        dict(
            parsed(html),
            category_path=CAT.path,
            category=CAT.external_id,
            category_url=CAT.url,
            page=1,
            observed_at=observed,
            code=code,
            url=p.MOSCOW + f"product/{code}/",
        )
        for code, html in [
            ("0001", CARD),
            ("0002", CARD.replace("штуку", "футосажень")),
        ]
    ]
    path = tmp_path / "snapshot.jsonl"
    with path.open("w", encoding="utf-8") as stream:
        for entry in [{"region": "Москва", "version": p.VERSION}, *rows]:
            print(json.dumps(entry, ensure_ascii=False), file=stream)
    snapshot = p.Rows(path, source)
    first, second = snapshot
    assert list(snapshot) == [first, second]
    assert first["source_key"] == "0001" and second["source_key"] == "0002"
    assert listing_time(first) == datetime.fromisoformat(observed)

    def offer(row):
        return dict(
            price_record(row["values"], "price_list"),
            source_terms=row["raw"]["source_terms"],
            source_kind="web",
            created_at=listing_time(row),
            supplier_name="Петрович",
            supplier_id=uuid4(),
            offer_id=uuid4(),
            offer_version_id=uuid4(),
            product_unit="шт.",
            original_name=row["values"]["name"],
        )

    current = offer(first)
    buyer = uuid4()
    context = dict(
        date=listing_time(first).date(),
        organization_guid=buyer,
        comparison_currency="RUB",
        tax_comparison_mode="estimate",
    )
    need = dict(quantity=2, unit="шт.")
    price = price_offer(need, current, [], context)
    assert price["price_type"] == "retail" and price["contract_price"] is None
    assert price["purchase_price"] == price["retail_price"] == "502.00"
    assert price["total"] == "1004.00" and "retail_only" in price["estimation_reasons"]
    assert estimate(Decimal(2), "шт.", current, context, [])["goods_total"] == Decimal(1004)
    assert current["price_quantity"] == 1  # Длина трубы 3 м не задаёт размер партии.
    assert [value["amount"] for value in price_options(current)] == [Decimal(502)]
    unknown = offer(second)
    assert unknown["retail_price"] == 502 and unknown["source_terms"]["unconfirmed_price_unit"]
    assert unknown["price_unit"] is unknown["price_quantity"] is None
    with pytest.raises(PriceUnavailable, match="единица цены"):
        price_offer(need, unknown, [], context)
    assert estimate(Decimal(2), "шт.", unknown, context, [])["goods_total"] is None

    # В истории читается прежний условный тариф. У текущей версии он отсутствует
    # даже при совпадении организации, которая была указана в архиве.
    archive = dict(
        current,
        source_terms={
            **current["source_terms"],
            "additional_prices": {"Gold": "481.00"},
            "conditional_tariff": {"label": "Gold", "organization_guid": str(buyer)},
        },
    )
    assert conditional_amount(archive, context) == Decimal(481)
    assert [value["amount"] for value in price_options(archive)] == [Decimal(502), Decimal(481)]
    assert commercial_hash(archive) != commercial_hash(current)
    assert conditional_amount(current, context) is None


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL")
async def test_partial_category_and_single_price_history(flow, monkeypatch):  # noqa: F811
    _, c = flow
    other = p.Category("2", "Подборка", p.MOSCOW + "catalog/2/", ("Подборка",))
    meta = dict(sha256="unit", categories=2, complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, [CAT, other]))
    # Не разделяем состояние расписания и аренды с проверкой основного источника.
    key = "test" + uuid4().hex[:10]
    profile = dict(p.profile(meta), adapter=key, code=key)
    monkeypatch.setitem(c.import_price.listings, key, c.import_price.listings[p.KEY])
    sid = await c.listings.register(key, "Снимки " + key, f"https://{key}.example/", profile)
    c.import_store.publisher.batch_size = 1

    @asynccontextmanager
    async def tabs(*args, **kwargs):
        yield [SimpleNamespace(url=CAT.url)]

    async def open_page(self, page, category, number, target, previous):
        page.url = target
        if cycle == 5:
            return "empty", None, []
        pipe = parsed()
        if category.external_id == CAT.external_id:
            if number == 2:
                raise p.SourceFormatError("Не получено продолжение раздела")
            valve = dict(
                pipe, code="001", name="Клапан " + key, url=p.MOSCOW + "product/001/", param=[]
            )
            if cycle == 2:
                # Ни новая цена, ни новый код с первой страницы не должны попасть в публикацию.
                valve["retail"] = "799.00"
                new = dict(valve, code="002", url=p.MOSCOW + "product/002/")
                return "products", CAT.url + "?p=1", [valve, new]
            return "products", None, [pipe, valve] if cycle == 1 else [valve]
        if cycle >= 3:
            pipe["param"].append(dict(name="Покрытие", value="Без покрытия"))
        if cycle == 4:
            pipe["param"].append(dict(name="Контрольный параметр трубы " + key, value="Изменён"))
        return "products", None, [pipe]

    monkeypatch.setattr(p, "tabs", tabs)
    monkeypatch.setattr(p, "Crawl", petrovich_archive.Crawl)
    monkeypatch.setattr(p.Crawl, "open", open_page)

    async def run():
        result = await consume(c, str(await c.jobs.enqueue(sid, "operator")))
        assert result["status"] == ("failed" if cycle == 5 else "succeeded"), result
        async with c.engine.connect() as conn:
            rows = await conn.execute(
                select(
                    offers,
                    versions.c.retail_price,
                    index_changes.c.changed_at,
                    products.c.attributes,
                )
                .join(versions, versions.c.id == offers.c.current_version_id)
                .join(products, products.c.id == offers.c.product_id)
                .outerjoin(index_changes, index_changes.c.product_id == offers.c.product_id)
                .where(offers.c.source_id == sid)
            )
            return result["progress"], {row.source_item_key: row for row in rows}

    cycle = 1
    first, initial = await run()
    assert first["duplicates"] == 1 and first["new_offers"] == 2
    assert set(initial) == {"603758", "001"}
    original = initial["603758"]
    assert original.mpn_raw is None and original.retail_price == 502
    assert original.changed_at is not None
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        target = await index(c, [str(original.product_id), str(initial["001"].product_id)])

    cycle = 2
    partial, after = await run()
    assert partial["incomplete"] and partial["failed_categories"] == 1
    assert partial["completed"] == partial["unique_codes"] == 1
    assert partial["changed_items"] == partial["price_changes"] == partial["new_versions"] == 0
    assert partial["new_offers"] == 0 and set(after) == set(initial)
    assert after["001"] == initial["001"]
    current = after["603758"]
    assert current.id == original.id and current.product_id == original.product_id
    assert current.current_version_id == original.current_version_id
    assert current.retail_price == 502 and current.changed_at == original.changed_at
    partial_job = await c.listings.latest(sid)
    async with c.engine.connect() as conn:
        assert await conn.scalar(
            select(listing_pages.c.job_id).where(listing_pages.c.job_id == partial_job["id"])
        )

    cycle = 3
    changed, latest = await run()
    assert (
        changed["changed_items"] == 1 and changed["price_changes"] == changed["new_versions"] == 0
    )
    # Миграция 0010 отделяет структурированные факты от индексируемого текста.
    coated = latest["603758"]
    coating = dict(name="Покрытие", value="Без покрытия", unit=None)
    assert coating not in current.attributes["characteristics"]
    assert coating in coated.attributes["characteristics"]
    assert coated.current_version_id == current.current_version_id
    assert coated.changed_at == current.changed_at
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        await reconcile(c, target, latest, 0)

    cycle = 4
    _, latest = await run()
    # Неизвестный параметр участвует в текстовом поиске и меняет запись очереди индекса.
    assert key in latest["603758"].attributes["characteristic_text"]
    assert latest["603758"].changed_at > coated.changed_at
    assert latest["603758"].current_version_id == current.current_version_id
    if os.getenv("PPC_TEST_QDRANT_PORT"):
        await reconcile(c, target, latest, 1)
    accepted = await c.import_store.previous(sid)
    cycle = 5
    _, empty = await run()
    assert empty == latest and (await c.import_store.previous(sid))["id"] == accepted["id"]
    async with c.engine.connect() as conn:
        history = (
            await conn.execute(
                select(
                    observations.c.original_payload,
                    observations.c.observed_at,
                    versions.c.id,
                    versions.c.source_terms,
                    versions.c.listed_price,
                    versions.c.retail_price,
                    versions.c.wholesale_price,
                )
                .join(versions, versions.c.id == observations.c.offer_version_id)
                .where(observations.c.offer_id == original.id)
                .order_by(observations.c.id)
            )
        ).all()
    assert [r.id for r in history] == [original.current_version_id] * 4
    assert all(
        r.source_terms["retail_only"]
        and not {"conditional_tariff", "additional_prices"} & r.source_terms.keys()
        and r.listed_price == r.retail_price == 502
        and r.wholesale_price is None
        and r.observed_at == datetime.fromisoformat(r.original_payload["observed_at"])
        for r in history
    )
    assert latest["603758"].last_seen_at == history[-1].observed_at
    assert set(history[0].original_payload["categories"]) == {CAT.external_id, other.external_id}
    assert len(history[0].original_payload["locations"]) == 2
    assert history[2].original_payload["param"][-1]["value"] == "Без покрытия"
