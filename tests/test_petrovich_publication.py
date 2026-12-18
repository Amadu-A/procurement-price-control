# tests/test_petrovich_publication.py
"""Защита от неполных разделов и история тарифов на изолированной PostgreSQL."""

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.infrastructure.database.schema import (
    index_changes,
    observations,
    offers,
    products,
    versions,
)
from app.infrastructure.sources import petrovich as p
from tests.test_petrovich import CAT, parsed
from tests.test_postgres import consume, flow  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def test_partial_category_and_tariff_history(flow, monkeypatch):  # noqa: F811
    _, c = flow
    other = p.Category("2", "Подборка", p.SITE + "catalog/2/", ("Подборка",))
    meta = dict(sha256="unit", categories=2, complete=False)
    monkeypatch.setattr(p, "registry", lambda: (meta, [CAT, other]))
    # Не разделяем состояние расписания и аренды с проверкой основного источника.
    key = "test" + uuid4().hex[:10]
    profile = dict(p.profile(meta), adapter=key, code=key)
    profile["config"]["gold_organization_guid"] = str(uuid4())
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
        if category == CAT:
            if number == 2:
                raise p.SourceFormatError("Не получено продолжение раздела")
            valve = dict(
                pipe, code="001", name="Клапан " + key, url=p.SITE + "product/001/", param=[]
            )
            if cycle == 2:
                # Ни новая цена, ни новый код с первой страницы не должны попасть в публикацию.
                valve["retail"] = "799.00"
                new = dict(valve, code="002", url=p.SITE + "product/002/")
                return "products", CAT.url + "?p=1", [valve, new]
            return "products", None, [pipe, valve] if cycle == 1 else [valve]
        if cycle >= 2:
            pipe["gold"] = "499.00"
        if cycle >= 3:
            pipe["param"].append(dict(name="Покрытие", value="Без покрытия"))
        if cycle == 4:
            pipe["param"].append(dict(name="Контрольный параметр трубы " + key, value="Изменён"))
        return "products", None, [pipe]

    monkeypatch.setattr(p, "tabs", tabs)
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
    assert original.mpn_raw is None and original.retail_price == 517
    assert original.changed_at is not None

    cycle = 2
    partial, after = await run()
    assert partial["incomplete"] and partial["failed_categories"] == 1
    assert partial["completed"] == partial["unique_codes"] == 1
    assert partial["changed_items"] == partial["price_changes"] == partial["new_versions"] == 1
    assert partial["new_offers"] == 0 and set(after) == set(initial)
    assert after["001"] == initial["001"]
    current = after["603758"]
    assert current.id == original.id and current.product_id == original.product_id
    assert current.current_version_id != original.current_version_id
    assert current.retail_price == 517 and current.changed_at == original.changed_at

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

    cycle = 4
    _, latest = await run()
    # Неизвестный параметр участвует в текстовом поиске и меняет запись очереди индекса.
    assert key in latest["603758"].attributes["characteristic_text"]
    assert latest["603758"].changed_at > coated.changed_at
    assert latest["603758"].current_version_id == current.current_version_id
    accepted = await c.import_store.previous(sid)
    cycle = 5
    _, empty = await run()
    assert empty == latest and (await c.import_store.previous(sid))["id"] == accepted["id"]
    async with c.engine.connect() as conn:
        history = (
            await conn.execute(
                select(observations.c.original_payload, versions.c.id, versions.c.source_terms)
                .join(versions, versions.c.id == observations.c.offer_version_id)
                .where(observations.c.offer_id == original.id)
                .order_by(observations.c.id)
            )
        ).all()
    assert [r.id for r in history] == [
        original.current_version_id,
        current.current_version_id,
        current.current_version_id,
        current.current_version_id,
    ]
    assert [r.source_terms["additional_prices"][p.GOLD] for r in history] == [
        "502.00",
        "499.00",
        "499.00",
        "499.00",
    ]
    assert all(
        r.source_terms["conditional_tariff"]["organization_guid"]
        == profile["config"]["gold_organization_guid"]
        for r in history
    )
    assert set(history[0].original_payload["categories"]) == {CAT.external_id, other.external_id}
    assert len(history[0].original_payload["locations"]) == 2
    assert history[2].original_payload["param"][-1]["value"] == "Без покрытия"
