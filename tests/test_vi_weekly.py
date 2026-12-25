# tests/test_vi_weekly.py
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from test_postgres import consume, create_supplier, ok
from test_postgres import flow as flow
from test_vi_openapi import XML, archive, quoted
from test_vi_products import drain_test_index, postgres

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.vi_openapi import BASE, MOSCOW
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database.schema import offers, sources
from app.infrastructure.sources.vseinstrumenti.sections import leaves, section_rows


def test_empty_nodes_twins_and_loop():
    data = section_rows({"01": (None, "Родитель"), "02": ("01", "Моторы"), "03": (None, "Моторы")})
    assert data[1] == dict(node="02", parent="01", path=["Родитель", "Моторы"])
    assert data[2]["path"] == ["Моторы"]
    with pytest.raises(SourceFormatError):
        section_rows({"01": ("02", "А"), "02": ("01", "Б")})


def test_stale_offer_is_not_an_automatic_estimate():
    with pytest.raises(PriceUnavailable, match="Не подтверждено"):
        price_offer({}, {"vi_unconfirmed": True}, [], {})


async def prepare(client, c, xml=XML, *, etag=None):
    _, saved = await create_supplier(client, "ВИ " + uuid4().hex)
    sid = UUID(saved["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == sid)
            .values(
                kind="openapi",
                adapter="vi_openapi",
                url=BASE,
                enabled=True,
                config={"region_id": MOSCOW},
            )
        )
    c.vi.token = SecretStr(uuid4().hex)
    c.vi.window = None
    c.vi.throttle = lambda: None
    c.vi.transport = lambda: httpx.MockTransport(
        lambda r: httpx.Response(200, content=archive(xml), headers={"etag": etag} if etag else {})
    )
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert (await consume(c, reply["id"]))["status"] == "succeeded"
    return sid


async def run(c, sid, pipeline=False):
    for _ in range(60):
        await drain_test_index(c)
        await c.vi_sync.step(pipeline=pipeline)
        data = await c.vi_sync.command(sid, "status")
        if data["status"] in ("succeeded", "partial"):
            return data
        assert data["status"] != "failed", data.get("error")
    raise AssertionError(data)


@postgres
async def test_leaf_repeat_and_stale(flow, monkeypatch):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    sku = "000216003"
    row = quoted() | dict(
        sku=sku, productCode="ABC2626", brandName="Fixture", breadcrumbs=["Tools", "Parts"]
    )
    calls = []

    def search(s, term, limit, pos, sort):
        assert sort == "asc"
        calls.append((term, pos))
        return {"products": [row, quoted()] if term == "Parts" else []}

    monkeypatch.setattr(c.vi, "search", search)
    c.settings.vi_products_page_size = 2
    sync = c.vi_sync
    await sync.command(sid, "start")
    await sync.step()
    await sync.step()
    interim = await sync.command(sid, "status")
    assert interim["stats"]["planned"] == {"category": 1}
    assert interim["stats"].get("eta_hours") is None
    await sync.command(sid, "pause")
    assert not await sync.step()
    await sync.command(sid, "resume")
    report = await run(c, sid)
    assert calls == [("Parts", 0), ("Parts", 2)]
    assert report["status"] == "partial"
    assert report["stats"]["xml"] == report["stats"]["repeated"] == 1

    async def current():
        async with c.engine.connect() as conn:
            return (
                (
                    await conn.execute(
                        select(offers).where(offers.c.source_id == sid, offers.c.sku == sku)
                    )
                )
                .mappings()
                .one()
            )

    before = await current()
    calls.clear()
    monkeypatch.setattr(
        c.vi, "search", lambda s, t, n, p, sort: calls.append((t, p)) or {"products": []}
    )
    await sync.command(sid, "start")
    await run(c, sid)
    assert calls == [("Parts", 0)]
    stale = await current()
    assert (
        stale["vi_state"]["unconfirmed"]
        and stale["current_version_id"] == before["current_version_id"]
    )
    assert stale["is_available_in_source"]
    commercial = (await c.spec_catalog.commercial([before["product_id"]]))[0]
    assert next(o for o in commercial[str(before["product_id"])] if o["offer_id"] == before["id"])[
        "vi_unconfirmed"
    ]
    monkeypatch.setattr(c.vi, "search", search)
    await sync.command(sid, "start")
    again = await run(c, sid)
    assert again["stats"]["repeated"] == 1
    assert not (await current())["vi_state"].get("unconfirmed")
    assert (await current())["id"] == before["id"]


def test_all_depths_and_siblings():
    tree = {
        "r": (None, "Корень"),
        "01": ("r", "Моторы"),
        "02": ("r", "Насосы"),
        "03": ("01", "Насосы"),
        "04": ("01", "Моторы"),
        "05": ("r", "насосы"),
    }
    result = leaves(section_rows(tree), {"01": 4, "02": 2})
    assert [(n["term"], n["direct_skus"]) for n in result] == [
        ("Насосы", 2),
        ("Насосы", 0),
        ("Моторы", 0),
        ("насосы", 0),
    ]
    with pytest.raises(SourceFormatError):
        section_rows({"a": ("missing", "Узел")})
    deep = {str(i): (str(i - 1) if i else None, str(i)) for i in range(150)}
    assert len(leaves(section_rows(deep), {})[0]["path"]) == 150


@postgres
@pytest.mark.parametrize("size", [0, 39, 40, 41, 80, 636])
async def test_pages_by_raw_count(flow, monkeypatch, size):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    calls = []

    def search(s, term, limit, pos, sort):
        assert sort == "asc"
        calls.append((term, limit, pos))
        # Частичное пересечение, одинаковые цены и дубли внутри страницы.
        return {
            "products": [
                quoted(100, 0) | dict(sku=str((i // 2) + 10000), deliveryDates={})
                for i in range(pos, min(pos + limit, size))
            ]
        }

    monkeypatch.setattr(c.vi, "search", search)
    await c.vi_sync.command(sid, "start")
    report = await run(c, sid, pipeline=True)
    assert calls == [("Parts", 40, pos) for pos in range(0, size + 1, 40)]
    assert report["stats"]["rows"] == size
    assert report["status"] == "succeeded"
    if size == 636:
        assert report["stats"]["last"]["position"] == 600 and report["stats"]["last"]["count"] == 36


@postgres
async def test_bad_offset_keeps_pages_and_continues(flow, monkeypatch):  # noqa: F811
    client, c = flow
    xml = XML.replace(b"</categories>", b'<category id="3">zz</category></categories>')
    sid = await prepare(client, c, xml)
    sync = c.vi_sync
    await sync.command(sid, "start")
    calls = []

    def serve(request):
        q = request.url.params
        key = q["search"], int(q["offset"])
        assert q["sort"] == "asc" and q["orderBy"] == "price" and q["limit"] == "40"
        calls.append(key)
        if key == ("Parts", 600):
            return httpx.Response(400, json={"detail": "offset"})
        items = (
            [
                quoted(45, 0) | dict(sku=str(3000 + i), deliveryDates={})
                for i in range(key[1], key[1] + 40)
            ]
            if key[0] == "Parts"
            else []
        )
        return httpx.Response(200, json={"regionId": MOSCOW, "products": items})

    monkeypatch.setattr(c.vi, "transport", lambda: httpx.MockTransport(serve))
    result = await run(c, sid, pipeline=True)
    assert result["status"] == "partial"
    assert result["stats"]["rejected"] == 1
    assert result["stats"]["last_rejected"] == dict(
        term="Parts", position=600, http=400, direction="asc"
    )
    assert calls.count(("Parts", 600)) == 1 and ("zz", 0) in calls
    # Одинаковый HTTP при отказе в авторизации останавливает цикл.
    await sync.command(sid, "start")
    monkeypatch.setattr(
        c.vi,
        "transport",
        lambda: httpx.MockTransport(
            lambda req: httpx.Response(400, json={"detail": "authorization"})
        ),
    )
    await sync.step()
    await sync.step()
    stopped = await sync.command(sid, "status")
    assert stopped["status"] == "failed" and "авторизац" in stopped["error"]
    await sync.command(sid, "cancel")


@postgres
async def test_numeric_mpn_is_not_a_seller_sku(flow, monkeypatch):  # noqa: F811
    client, c = flow
    other = await prepare(client, c)
    sid = await prepare(client, c)
    code = "00000002404"
    async with c.engine.begin() as conn:
        await conn.execute(update(sources).where(sources.c.id == other).values(adapter="generic"))
        await conn.execute(
            update(offers)
            .where(offers.c.source_id == other, offers.c.sku == "0002")
            .values(
                original_brand="РОСМА",
                original_name="Термометр БТ",
                mpn_raw=code,
                supplier_article=code,
            )
        )
        await conn.execute(
            update(offers)
            .where(offers.c.source_id == other, offers.c.sku != "0002")
            .values(original_brand="РОСМА", supplier_article="2323232", ens_number="2323232")
        )
        # Разные изделия находятся на разных карточках.
        therm = await conn.scalar(
            select(offers.c.product_id).where(offers.c.source_id == other, offers.c.sku == "0002")
        )
        await conn.execute(
            update(offers)
            .where(offers.c.source_id == sid, offers.c.sku == "0002")
            .values(is_available_in_source=False)
        )
    calls = []

    def search(s, t, n, p, sort):
        assert sort == "asc"
        calls.append(t)
        if t == "Parts":
            return {
                "products": [
                    quoted()
                    | dict(
                        name="Подшипник DINROLL", sku=code, productCode="6011", brandName="DINROLL"
                    )
                ]
            }
        return {"products": []}

    monkeypatch.setattr(c.vi, "search", search)
    await c.vi_sync.command(sid, "start")
    report = await run(c, sid)
    assert calls == ["Parts"]
    assert report["stats"]["planned"] == {"category": 1}
    async with c.engine.connect() as conn:
        bearing = await conn.scalar(
            select(offers.c.product_id).where(offers.c.source_id == sid, offers.c.sku == code)
        )
        assert bearing and bearing != therm
    async with c.engine.begin() as conn:
        await conn.execute(
            update(offers).where(offers.c.source_id == other).values(is_available_in_source=False)
        )


@postgres
@pytest.mark.parametrize("restore", [True, False])
async def test_cutover_and_old_limit(flow, monkeypatch, restore):  # noqa: F811
    client, c = flow
    xml = XML.replace(
        b"</categories>",
        b'<category id="3">Parts</category><category id="4">Empty</category></categories>',
    )
    sid = await prepare(client, c, xml)
    sync = c.vi_sync
    cid = (await sync.command(sid, "start"))["cycle"]
    async with c.engine.begin() as conn:
        ctx = dict(cid=cid, sid=sid)
        await conn.execute(
            text("""UPDATE vi_cycles SET status='paused',
           stats=jsonb_build_object('weekly',true,'page_size',40,'pages',302) WHERE id=:cid"""),
            ctx,
        )
        await conn.execute(
            text("""INSERT INTO vi_queries(source_id,key,term,origin,priority,plan_id,cycle_id,requests,outcome,checked_at)
           VALUES (:sid,'section:tools','Tools','category',1,:cid,:cid,50,'checked',clock_timestamp()),
           (:sid,'section:parts','Parts','category',1,:cid,:cid,250,'truncated',clock_timestamp()),
           (:sid,'section:empty','Empty','category',1,:cid,:cid,1,'empty',clock_timestamp()),
           (:sid,'991','991','lost',2,:cid,NULL,0,NULL,NULL)"""),
            ctx,
        )
    for _ in range(2):
        await sync.command(sid, "replan", cycle_id=cid)
    report = await sync.command(sid, "status")
    assert report["stats"]["carried_pages"] == 251
    assert report["stats"]["leaves"] == 3 and report["stats"]["empty_leaves"] == 2
    if restore:
        await sync.command(sid, "restore-plan", cycle_id=cid)
        assert (await sync.command(sid, "status"))["stats"]["pages"] == 302
        await sync.command(sid, "cancel")
        return
    calls = []
    monkeypatch.setattr(
        c.vi, "search", lambda s, t, n, p, sort: calls.append((t, p)) or {"products": []}
    )
    await sync.command(sid, "resume")
    assert (await run(c, sid))["status"] == "succeeded"
    assert calls == [("Parts", 10000)]


@postgres
async def test_crash_before_commit_and_reparent(flow, monkeypatch):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    calls = []
    sync = c.vi_sync

    def search(s, t, n, p, sort):
        assert sort == "asc"
        calls.append((t, p))
        return {"products": [quoted()] * 40 if p == 0 else []}

    monkeypatch.setattr(c.vi, "search", search)
    await sync.command(sid, "start")
    await sync.step()

    async def crash(*args):
        raise RuntimeError("Обрыв до фиксации позиции")

    with monkeypatch.context() as m:
        m.setattr(sync, "finish_page", crash)
        with pytest.raises(RuntimeError):
            await sync.step()
    await sync.command(sid, "resume")
    result = await run(c, sid)
    assert result["stats"]["cached_pages"] == 1 and result["stats"]["xml"] == 1
    assert calls == [("Parts", 0), ("Parts", 40)]
    xml = XML.replace(
        b'<category id="1">Tools</category>', b'<category id="5">New</category>'
    ).replace(b'parentId="1">Parts', b'parentId="5">Equipment')
    c.vi.transport = lambda: httpx.MockTransport(
        lambda r: httpx.Response(200, content=archive(xml))
    )
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert (await consume(c, reply["id"]))["status"] == "succeeded"
    await sync.command(sid, "start")
    await run(c, sid)
    assert calls[2:] == [("Equipment", 0), ("Equipment", 40)]


@postgres
@pytest.mark.parametrize("fail_next", [False, True])
async def test_buffer_keeps_offset_on_failure(flow, monkeypatch, fail_next):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    calls = []
    sync = c.vi_sync
    c.settings.vi_products_page_size = 2

    def search(s, t, n, p, sort):
        assert sort == "asc"
        calls.append(p)
        if p == 2 and fail_next and len(calls) == 2:
            raise SourceAccessError("Отказ", 403)
        if p == 0:
            return {"products": [quoted(), quoted()]}
        return {"products": [quoted(33, 2) | dict(sku="211001")]}

    async def crash(*args):
        raise RuntimeError("Отказ публикации")

    monkeypatch.setattr(c.vi, "search", search)
    await sync.command(sid, "start")
    await sync.step()
    if fail_next:
        await sync.step(pipeline=True)
    else:
        with monkeypatch.context() as m:
            m.setattr(sync, "finish_page", crash)
            with pytest.raises(RuntimeError):
                await sync.step(pipeline=True)
    failed = await sync.command(sid, "status")
    assert failed["status"] == "failed" and calls == [0, 2]
    assert failed["stats"]["pages"] == int(fail_next)
    await sync.command(sid, "resume")
    result = await run(c, sid, pipeline=True)
    assert result["status"] == "succeeded" and result["stats"]["pages"] == 2
    assert calls == ([0, 2, 2] if fail_next else [0, 2])
    if not fail_next:
        assert result["stats"]["cached_pages"] == 2


@postgres
async def test_conflicting_prices_retain_first_and_require_review(flow, monkeypatch):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    sku = "9918800"
    c.settings.vi_products_page_size = 2

    def search(s, t, n, p, sort):
        assert sort == "asc"
        return {
            "products": [quoted(35) | dict(sku=sku)]
            if p
            else [quoted(), quoted(77) | dict(sku=sku)]
        }

    monkeypatch.setattr(c.vi, "search", search)
    await c.vi_sync.command(sid, "start")
    result = await run(c, sid, pipeline=True)
    assert result["stats"]["disputed"] == 1
    async with c.engine.connect() as conn:
        row = (
            await conn.execute(
                text("""SELECT v.wholesale_price,o.vi_state FROM supplier_offers o
               JOIN offer_versions v ON v.id=o.current_version_id WHERE o.source_id=:sid AND o.sku=:sku"""),
                dict(sid=sid, sku=sku),
            )
        ).one()
        assert row.wholesale_price == 77 and row.vi_state["unconfirmed"]
        assert (
            await conn.scalar(
                text("""SELECT count(*) FROM vi_pages WHERE cycle_id=:cid
               AND conflicts IS NOT NULL"""),
                dict(cid=result["id"]),
            )
            == 1
        )
