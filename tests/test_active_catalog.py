# tests/test_active_catalog.py
"""Один действующий каталог в поиске, счётчиках и карточках на отдельной PostgreSQL."""

import os
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from lxml import html
from sqlalchemy import func, insert, select, update

from app.infrastructure.database import catalog_stats
from app.infrastructure.database.schema import (
    jobs,
    mappings,
    observations,
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)
from app.main import create_app
from tests.test_fiztech_postgres import db as db
from tests.test_postgres import consume, create_supplier, ok, upload
from tests.test_postgres import flow as flow

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def _add(conn, table, **values):
    ident = uuid4()
    await conn.execute(insert(table).values(id=ident, **values))
    return ident


async def _series(conn, seller, code="main"):
    """Опубликованный прайс с выключенным расписанием."""
    source = await _add(
        conn,
        sources,
        supplier_id=seller,
        name=code,
        code=code,
        adapter="generic",
        kind="xlsx",
        enabled=False,
        full_catalog=True,
    )
    job = await _add(conn, jobs, source_id=source, kind="upload", status="succeeded", actor="test")
    price_list = await _add(
        conn,
        price_lists,
        source_id=source,
        job_id=job,
        sha256="a" * 64,
        filename=code + ".xlsx",
        size=1,
        origin="manual",
        received_at=func.now(),
        is_current=True,
        parser_version="test",
        summary={},
    )
    return seller, source, price_list


async def _offer(conn, series, product, value, *, article=None, unit="шт", active=True):
    seller, source, price_list = series
    key = uuid4().hex
    oid = await _add(
        conn,
        offers,
        supplier_id=seller,
        source_id=source,
        product_id=product,
        source_item_key=key,
        supplier_article=article,
        original_name=key,
        is_available_in_source=active,
    )
    version = await _add(
        conn,
        versions,
        offer_id=oid,
        price_with_vat=value,
        currency="RUB",
        vat_mode="included",
        price_unit=unit,
        price_quantity=1,
        available_quantity=0,
        source_type="xlsx",
        price_status="on_request" if value is None else "numeric",
        value_hash=key * 2,
    )
    await conn.execute(update(offers).where(offers.c.id == oid).values(current_version_id=version))
    await conn.execute(
        insert(observations).values(
            source_id=source,
            price_list_id=price_list,
            offer_id=oid,
            offer_version_id=version,
            source_item_key=key,
            original_payload={},
            is_primary=True,
        )
    )
    return str(oid)


async def _hidden(client, product):
    for path in (f"/api/v1/products/{product}/offers", f"/catalog/products/{product}/drawer"):
        assert (await client.get(path)).status_code == 404


async def _cards(client, expected, **params):
    """Сверка первой, промежуточных и пустой страницы с тем же отбором."""
    found = {}
    for page in range(1, len(expected) + 2):
        result = ok(await client.get("/api/v1/products", params=dict(params, size=1, page=page)))
        assert result["total"] == len(expected)
        if page > len(expected):
            assert not result["items"]
            break
        [item] = result["items"]
        found[UUID(item["id"])] = item
    assert set(found) == set(expected)
    return found


async def _check_drawers(client, product, expected, link, params):
    api = ok(await client.get(f"/api/v1/products/{product}/offers"))
    assert {row["id"]: Decimal(row["terms_price_with_vat"]) for row in api} == expected
    visible = []
    direct = await client.get(f"/catalog/products/{product}/drawer", params=params)
    assert "Поставщиков 2" in direct.text
    for result in (direct, await client.get(link)):
        assert result.status_code == 200
        [drawer] = html.fromstring(result.text).xpath("//aside[@id='offers' and @data-product-id]")
        assert drawer.get("data-product-id") == str(product)
        amounts = {
            entry.get("data-offer-id"): entry.xpath(".//*[@class='catalog-amount']/text()")
            for entry in drawer.xpath(".//*[@data-offer-id]")
        }
        assert amounts == {oid: [f"{value},00 ₽"] for oid, value in expected.items()}
        assert set(drawer.xpath(".//@data-history-offer")) == set(expected)
        assert "ВсеИнструменты" not in drawer.text_content()
        assert "6426,00" not in "".join(drawer.text_content().split())
        visible.append(" ".join(drawer.text_content().split()))
    assert visible[0] == visible[1]
    return visible[0]


async def test_shared_filter_precedes_selects_with_two_sellers(db, settings):
    """Галочка слева, вне области открытой справа карточки на настольном экране."""
    _, conn = db
    tag = uuid4().hex
    pid = await _add(conn, products, name="Клей " + tag, identity_key=tag, attributes={})
    for price in (341, 367):
        seller = await _add(conn, suppliers, name=f"Поставщик {price}", slug=uuid4().hex)
        await _offer(conn, await _series(conn, seller), pid, price)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(settings)), base_url="http://testserver"
    ) as client:
        response = await client.get("/", params={"q": tag})
    assert response.status_code == 200
    doc = html.fromstring(response.text)
    [row] = doc.xpath("//tr[@data-product-id=$pid]", pid=str(pid))
    assert "Поставщиков 2" in row.text_content()
    [options] = doc.xpath("//div[@class='filter__options']")
    assert options[0].xpath("self::label/input[@name='multi_supplier' and not(@checked)]")
    assert options.xpath("select/@name") == ["supplier", "maker", "source"]


async def test_active_catalog_across_filters_and_drawers(db, settings):
    """Внешняя транзакция db откатывает в том числе тестовые ИНН/КПП ВИ."""
    _, conn = db
    app = create_app(settings)
    catalog = app.state.container.catalog
    before = await catalog.totals()
    tag = uuid4().hex[:12]

    async def seller(name, **extra):
        return await _add(conn, suppliers, name=name + " " + tag, slug=uuid4().hex, **extra)

    a = await seller("К-ФЛЕКС")
    b = await seller("Сантехкомплект", inn="7722753969", kpp="772301002")
    vi = await seller("ВсеИнструменты", inn="7722753969", kpp="772301001")
    archived = await seller("Архив", archived_at=func.now())
    empty = await seller("Без предложений")
    main = await _series(conn, a)
    extra = await _series(conn, a, "special")
    other = await _series(conn, b, "vi-xlsx")
    legacy = await _series(conn, vi, "vi-xlsx")
    retired = await _series(conn, archived)

    async def card(name, mpn=None):
        return await _add(
            conn, products, name=name + " " + tag, identity_key=uuid4().hex, mpn=mpn, attributes={}
        )

    glue = await card("Клей K-Flex", "850CL020045")
    pair = await card("Вторая общая")
    two = await card("Два тарифа")
    request = await card("Цена по запросу")
    gone = await card("А. Только история")
    unused = await card("Б. Без привязок")
    expected = {
        glue: {await _offer(conn, main, glue, 341): 341, await _offer(conn, other, glue, 367): 367},
        pair: {await _offer(conn, main, pair, 100): 100, await _offer(conn, other, pair, 120): 120},
    }
    one = await _offer(conn, main, two, 80)
    second = await _offer(conn, extra, two, 300, unit="упак")
    await _offer(conn, main, request, None)
    old_article = "ARCH-" + tag
    await _offer(conn, legacy, glue, 6426, article=old_article)
    await _offer(conn, legacy, two, 90)
    await _offer(conn, legacy, gone, 1)
    await _offer(conn, extra, glue, 1, active=False, article="OFF-" + tag)
    await _offer(conn, retired, request, 2, article="OLD-" + tag)
    guid = uuid4()
    await _add(
        conn,
        mappings,
        product_id=glue,
        onec_guid=guid,
        mapping_method="manual",
        confirmed_by="operator",
        evidence={},
    )
    totals = await catalog.totals()
    assert {k: totals[k] - before[k] for k in ("products", "offers", "suppliers")} == {
        "products": 4,
        "offers": 7,
        "suppliers": 2,
    }
    assert await catalog_stats.publish(catalog.engine, 0) == "published"
    counts = await catalog.offer_counts()
    assert (counts[a], counts[b]) == (5, 2)
    assert all(not counts.get(s) for s in (empty, archived, vi))
    assert empty in {row["id"] for row in await catalog.supplier_list(tag)}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://testserver"
    ) as client:
        all_ids = {glue, pair, two, request}
        plain = await _cards(client, all_ids, q=tag)
        assert all(plain[pid]["supplier_count"] == 2 for pid in expected)
        assert plain[request]["on_request"] and plain[request]["supplier_count"] == 1
        drawer = await client.get(f"/catalog/products/{request}/drawer")
        assert "По запросу" in drawer.text and "Архив" not in drawer.text
        assert plain[two]["price_from"] is None and plain[two]["supplier_count"] == 1
        assert len(plain[two]["display_prices"]) == 2
        prices = ok(await client.get(f"/api/v1/products/{two}/offers"))
        assert {v["id"]: Decimal(v["terms_price_with_vat"]) for v in prices} == {
            one: 80,
            second: 300,
        }
        await _hidden(client, gone)
        await _hidden(client, unused)
        await _cards(client, {glue}, q="850CL020045", supplier=a)
        await _cards(client, {glue}, q=str(guid))
        await _cards(client, {two}, source=extra[1])
        for article in (old_article, "OFF-" + tag, "OLD-" + tag):
            await _cards(client, set(), q=article)
        snapshots = {}
        for multi, ids in ((0, all_ids), (1, set(expected))):
            params = dict(q=tag, supplier=a, multi_supplier=multi)
            rows = await _cards(client, ids, **params)
            assert rows == {key: plain[key] for key in ids}
            await _cards(client, ids, source=main[1], multi_supplier=multi)
            await _cards(client, set(), supplier=vi, multi_supplier=multi)
            await _cards(client, set(), source=legacy[1], multi_supplier=multi)
            await _cards(client, set(), supplier=archived, multi_supplier=multi)
            await _cards(client, set(), supplier=b, source=main[1], multi_supplier=multi)
            response = await client.get("/", params=params)
            assert f"Найдено товаров · {len(ids)}<" in response.text
            doc = html.fromstring(response.text)
            assert [
                int("".join(n.split())) for n in doc.xpath("//dl[@class='stats']//dd/text()")
            ] == [totals[k] for k in ("products", "offers", "suppliers")]
            for product, amounts in expected.items():
                [link] = doc.xpath(
                    "//tr[@data-product-id=$pid]//a[@class='catalog-name']/@href", pid=str(product)
                )
                snapshot = await _check_drawers(client, product, amounts, link, params)
                assert snapshot == snapshots.setdefault(product, snapshot)
        await _cards(client, set(), source=extra[1], multi_supplier=True)


async def test_catalog_cache_and_published_revisions(flow, xlsx):
    """Отказ, неполное обновление, снятие последней позиции и возврат с теми же UUID."""
    client, c = flow
    tag = "REV-" + uuid4().hex[:10]
    _, source = await create_supplier(client, tag)
    sid = source["id"]
    before = await c.catalog.totals()

    async def publish(start, status="succeeded", base=100):
        rows = [["ЕНС", "Наименование", "Артикул", "Бренд", "Цена с НДС", "Ед. изм."]]
        for i in range(start, 11):
            rows.append(
                [f"00{i}", f"Изделие {tag} {i}", f"{tag}-{i}", tag, base + i + start, "шт."]
            )
        job = ok(await upload(client, sid, xlsx(rows)), 202)
        result = await consume(c, job["id"])
        assert result["status"] == status, result.get("error")

    async def check(n):
        totals = await c.catalog.totals()
        assert totals["offers"] == before["offers"] + n
        assert totals["products"] == before["products"] + n
        assert totals["suppliers"] == before["suppliers"] + 1
        assert ok(await client.get("/api/v1/products"))["total"] == totals["products"]
        assert ok(await client.get("/api/v1/products", params={"source": sid}))["total"] == n

    await publish(1)
    await check(10)
    async with c.engine.connect() as conn:
        oid, pid = (
            await conn.execute(
                select(offers.c.id, offers.c.product_id).where(
                    offers.c.source_id == UUID(sid), offers.c.source_item_key == "001"
                )
            )
        ).one()

    async def active(price):
        [offer] = ok(await client.get(f"/api/v1/products/{pid}/offers"))
        assert offer["id"] == str(oid) and Decimal(offer["terms_price_with_vat"]) == price
        assert str(oid) in (await client.get(f"/catalog/products/{pid}/drawer")).text

    await active(102)
    await publish(9, "failed")
    await check(10)
    await active(102)
    endpoint = "/api/v1/sources/" + sid
    ok(await client.patch(endpoint, json={"full_catalog": False}))
    await publish(2)
    await check(10)
    await active(102)
    ok(await client.patch(endpoint, json={"full_catalog": True}))
    await publish(3)
    await check(8)
    await _hidden(client, pid)
    await publish(1, base=200)
    await check(10)
    await active(202)
