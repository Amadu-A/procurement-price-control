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
from app.infrastructure.database.vi_plan import GROUP_EQUIVALENT, covered
from app.infrastructure.sources.vseinstrumenti.sections import section_rows


def test_empty_nodes_twins_and_loop():
    data = section_rows({"01": (None, "Родитель"), "02": ("01", "Моторы"), "03": (None, "Моторы")})
    assert data[1] == dict(node="02", parent="01", path=["Родитель", "Моторы"])
    assert data[2]["path"] == ["Моторы"]
    with pytest.raises(SourceFormatError):
        section_rows({"01": ("02", "А"), "02": ("01", "Б")})


def test_stale_offer_is_not_an_automatic_estimate():
    with pytest.raises(PriceUnavailable, match="Не подтверждено"):
        price_offer({}, {"vi_unconfirmed": True}, [], {})


async def prepare(client, c):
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
        lambda r: httpx.Response(200, content=archive(XML))
    )
    reply = ok(await client.post(f"/api/v1/sources/{sid}/refresh"), 202)
    assert (await consume(c, reply["id"]))["status"] == "succeeded"
    return sid


async def run(c, sid):
    for _ in range(60):
        await drain_test_index(c)
        await c.vi_sync.step()
        data = await c.vi_sync.command(sid, "status")
        if data["status"] in ("succeeded", "partial"):
            return data
        assert data["status"] != "failed", data.get("error")
    raise AssertionError(data)


@postgres
async def test_categories_before_codes_repeat_and_stale(flow, monkeypatch):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    sku = "000216003"
    row = quoted() | dict(
        sku=sku, productCode="ABC2626", brandName="Fixture", breadcrumbs=["Tools", "Parts"]
    )
    calls = []

    def search(s, term, limit, pos):
        calls.append((term, pos))
        return {"products": [row, quoted()] if term == "Parts" else []}

    monkeypatch.setattr(c.vi, "search", search)
    c.settings.vi_products_page_size = 2
    sync = c.vi_sync
    await sync.command(sid, "start", skus=[sku])
    await sync.step()
    await sync.step()
    interim = await sync.command(sid, "status")
    assert interim["stats"]["done"]["control"] == 1
    assert interim["stats"]["saved_requests"] == 1
    sections = next(g for g in interim["groups"] if g["origin"] == "category")
    assert sections["estimate_range_hours"][0] <= sections["estimate_range_hours"][1]
    await sync.command(sid, "pause")
    assert not await sync.step()
    await sync.command(sid, "resume")
    report = await run(c, sid)
    async with c.engine.begin() as conn:
        # Проверяем доступность адресного плана при пустой статистике plan_id.
        await conn.execute(text("SET LOCAL enable_seqscan=off"))
        explain = await conn.scalars(
            text("EXPLAIN " + GROUP_EQUIVALENT), dict(sid=sid, cid=report["id"])
        )
        plan = list(explain)
        assert any(
            "Index Cond" in line and "source_id" in line and "key =" in line for line in plan
        ), plan
    assert calls[:2] == [("Parts", 0), ("Parts", 2)]
    assert not any(t == sku for t, _ in calls)
    assert report["status"] == "partial"
    assert (
        report["stats"]["xml"]
        == report["stats"]["repeated"]
        == report["stats"]["saved_requests"]
        == 1
    )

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
    monkeypatch.setattr(c.vi, "search", lambda s, t, n, p: calls.append((t, p)) or {"products": []})
    await sync.command(sid, "start")
    await run(c, sid)
    assert calls.count((sku, 0)) == 1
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
    monkeypatch.setattr("app.infrastructure.database.vi_sync.MAX_OFFSET", 2)
    await sync.command(sid, "start")
    again = await run(c, sid)
    assert again["stats"]["truncated"] == 1
    assert not (await current())["vi_state"].get("unconfirmed")
    assert (await current())["id"] == before["id"]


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

    def search(s, t, n, p):
        calls.append(t)
        if t == code:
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
    assert code in calls and "2323232" not in calls
    assert report["stats"]["numeric_done"] >= 1
    async with c.engine.connect() as conn:
        bearing = await conn.scalar(
            select(offers.c.product_id).where(offers.c.source_id == sid, offers.c.sku == code)
        )
        assert bearing and bearing != therm
        task = dict(origin="article", targets=[bearing, therm], position=0, term=code)
        assert not await covered(conn, report, task)
        assert await covered(conn, report, dict(task, targets=[bearing]))
    async with c.engine.begin() as conn:
        await conn.execute(
            update(offers).where(offers.c.source_id == other).values(is_available_in_source=False)
        )


@postgres
@pytest.mark.parametrize("legacy", [False, True])
async def test_bad_offset_keeps_pages_and_continues(flow, monkeypatch, legacy):  # noqa: F811
    client, c = flow
    sid = await prepare(client, c)
    sync = c.vi_sync
    c.settings.vi_products_page_size = 1
    await sync.command(sid, "start", searches=["zz"])
    calls = []

    def serve(request):
        q = request.url.params
        key = q["search"], int(q["offset"])
        calls.append(key)
        if key == ("Parts", 1):
            if legacy:
                raise SourceAccessError("OpenAPI /v1/products вернул HTTP 400", 400)
            return httpx.Response(400, json={"detail": "offset"})
        return httpx.Response(
            200, json={"regionId": MOSCOW, "products": [quoted()] if key == ("Parts", 0) else []}
        )

    monkeypatch.setattr(c.vi, "transport", lambda: httpx.MockTransport(serve))
    await sync.step()
    await sync.step()
    await sync.step()
    if legacy:
        assert (await sync.command(sid, "status"))["status"] == "failed"
        await sync.command(sid, "resume")
    result = await run(c, sid)
    assert result["status"] == "partial"
    assert result["stats"]["xml"] == result["stats"]["rejected"] == 1
    assert result["stats"]["last_rejected"] == dict(term="Parts", position=1, http=400)
    assert calls.count(("Parts", 1)) == 1 and ("zz", 0) in calls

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
