# tests/test_lotar_zenon_postgres.py
"""Публикация двух независимых серий на отдельной тестовой PostgreSQL."""

import os
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.domain.catalog_enrichment import model_row
from app.domain.specification_inputs import prepare
from app.infrastructure.database.enrichment_inputs import inputs
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import offers, price_lists, versions
from app.infrastructure.database.zenon_repeat import apply
from app.infrastructure.database.zenon_repeat import prepare as prepare_plan
from app.infrastructure.sources import coded_xlsx
from tests.test_lotar_zenon import FIRST, PANEL, SECOND, book
from tests.test_postgres import consume, ok
from tests.test_postgres import flow as flow
from tests.test_specification_commercial import line, priced

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


@pytest.mark.asyncio
async def test_two_books_keep_identity_and_restrict_costs(flow, monkeypatch, tmp_path):
    client, c = flow
    buyer = uuid4()

    async def create(key):
        owner = ok(
            await client.post(
                "/api/v1/suppliers",
                json=dict(name=f"{key} {uuid4().hex[:6]}", create_default_source=False),
            ),
            201,
        )
        config = dict(parser=key + "_xlsx")
        if key == "lotar":
            config["recipient_organization_guid"] = str(buyer)
        return ok(
            await client.post(
                f"/api/v1/suppliers/{owner['id']}/sources",
                json=dict(name=key, code=key, kind="xlsx", full_catalog=True, config=config),
            ),
            201,
        )["id"]

    lotar, zenon = await create("lotar"), await create("zenon")

    async def send(sid, content, *, failure=False, name="другой_091226.xlsx"):
        response = ok(
            await client.post(
                "/api/v1/price-lists/upload",
                data=dict(source_id=sid),
                files=dict(file=(name, content)),
            ),
            202,
        )
        job = await consume(c, response["id"])
        assert job["status"] == ("failed" if failure else "succeeded"), job["error"]
        return job["progress"]

    async def state(sid):
        async with c.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.current_version_id,
                        offers.c.is_available_in_source,
                        versions.c.listed_price,
                        versions.c.retail_price,
                        versions.c.organization_guid,
                    )
                    .join_from(offers, versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    # Достаточно строк для штатной проверки полноты при пропадании одной цены.
    rest = [(f"TEST-{i:03d}/4", f"Деталь TEST-{i:03d}/4", 100) for i in range(10)]
    first = book(True, [FIRST, SECOND, *rest])
    assert (await send(lotar, first))["new_products"] == 12
    before = await state(lotar)
    target = before[FIRST[0]]
    assert target.organization_guid == buyer and target.listed_price == 230
    assert target.product_id != before[SECOND[0]].product_id
    assert (await send(lotar, first))["unchanged_file"]
    assert before == await state(lotar)
    await send(lotar, first, failure=True, name="без-даты.xlsx")

    fillers = [(f"00-{i:08d}", f"Лист ПВХ {i} мм", 10.05) for i in range(1, 11)]
    sheet = book(False, [PANEL, *fillers, PANEL])
    with monkeypatch.context() as legacy:
        legacy.setattr(coded_xlsx.ZenonParser, "version", "zenon-v1")
        legacy.setattr(coded_xlsx, "zenon_brand", lambda _: None)
        assert (await send(zenon, sheet))["new_products"] == 11
    current = await state(zenon)
    changed = await send(zenon, sheet)
    assert changed["new_products"] == changed["new_versions"] == changed["new_offers"] == 0
    assert current == await state(zenon)
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(offers.c.original_brand).where(offers.c.id == current[PANEL[0]].id)
            )
            == "GROSSBOND"
        )
    assert (await send(zenon, sheet))["unchanged_file"]
    assert len(current) == 11 and current[PANEL[0]].listed_price == 16879
    await send(zenon, first, failure=True)
    await send(zenon, book(False, [PANEL], bad=True), failure=True)
    assert current == await state(zenon)

    assert str(buyer) in (await client.get("/specification-pricing")).text

    async def verify_lotar(expected):
        by_item, _ = await c.spec_catalog.commercial([target.product_id])
        (offer,) = by_item[str(target.product_id)]
        assert not priced(line(), offer)
        assert not priced(line(), offer, context=dict(organization_guid=uuid4()))
        selected = priced(line(), offer, context=dict(organization_guid=buyer))
        assert (Decimal(selected["total"]) if selected else None) == expected

    await verify_lotar(230)
    panel = current[PANEL[0]]
    by_item, _ = await c.spec_catalog.commercial([panel.product_id])
    reasons = []
    assert not priced(line(unit="м"), *by_item[str(panel.product_id)], reasons=reasons)
    assert "единица цены" in reasons[0]
    detail = await c.catalog.product_detail(panel.product_id)
    assert detail["summary"]["price_from"] is None
    assert detail["selected"][0]["quote"]["label"] == "Розничная цена"

    for q in (FIRST[0], PANEL[0], PANEL[1]):
        results = ok(await client.get("/api/v1/products", params={"q": q}))
        assert results["total"] >= 1
    for item in [FIRST, SECOND, PANEL, fillers[0]]:
        row = dict(
            row_id=1,
            name=f"{item[1]} {item[0]}" if item in (PANEL, fillers[0]) else item[1],
            brand="",
            note="",
            article="",
            unit="шт.",
            quantity="1",
        )

        features = {"1": prepare(row, [])}
        exact = await c.spec_pricing.exact([row], features)
        if item in (FIRST, SECOND):
            assert exact["1"][0] == str(before[item[0]].product_id), features["1"].get(
                "article_decision"
            )
        else:
            assert not exact
            assert features["1"]["article_candidates"][0]["product_id"] == str(
                current[item[0]].product_id
            )
            assert features["1"]["article_decision"]["kind"] == "insufficient"
    for price in (None, 241):
        await send(lotar, book(True, [*reversed(rest), SECOND, (*FIRST[:2], price)]))
        updated = await state(lotar)
        assert current == await state(zenon)
        item = updated[FIRST[0]]
        assert item.product_id == target.product_id and item.id == target.id
        assert item.listed_price == price and item.is_available_in_source
        assert len(updated) == len(before)
        await verify_lotar(price)
    async with c.engine.connect() as conn:
        assert (
            len(
                list(
                    await conn.scalars(
                        select(price_lists.c.id).where(
                            price_lists.c.source_id == UUID(lotar), price_lists.c.path.is_not(None)
                        )
                    )
                )
            )
            == 2
        )
        old = await conn.scalar(
            select(versions.c.listed_price).where(versions.c.id == target.current_version_id)
        )
        assert old == 230
    bad = book(False, [PANEL, *fillers, (*PANEL[:2], 1)])
    report = await send(zenon, bad)
    assert report["conflicts"] == 0 and report["published_codes"] == 11
    selected = (await state(zenon))[PANEL[0]]
    assert selected.is_available_in_source and selected.id == current[PANEL[0]].id
    assert selected.retail_price == 1
    assert await state(lotar) == updated

    # Приёмка, повтор и адресный откат даже для нескольких предложений одной карточки.
    snapshot = await state(zenon)
    sid = UUID(zenon)
    another = snapshot[fillers[0][0]]
    await c.terms.initialize()
    await c.terms.pin()
    async with c.engine.begin() as conn:
        await conn.execute(
            offers.update().where(offers.c.id == another.id).values(product_id=selected.product_id)
        )
        data = await inputs(conn, [selected.product_id], offer_ids=[selected.id, another.id])
        assert len(data) == 2 and all(
            "zenon" not in r and r["fields"]["name"] == r["fields"]["catalog_name"]
            for r in data.values()
        )
        rows = await inputs(
            conn,
            [r.product_id for r in snapshot.values()],
            offer_ids=[r.id for r in snapshot.values()],
        )
    answers = {
        k: dict(request=model_row(i, rows[r.id]["fields"]), proposals=[])
        for i, (k, r) in enumerate(snapshot.items())
    }
    plan = tmp_path / "zenon"
    report = await prepare_plan(c.engine, sid, plan, answers, "test")
    digest = report["sha256"]
    assert report["changed"] == 11
    with pytest.raises(Conflict):
        await apply(c.engine, sid, plan, "0" * 64)
    assert (await apply(c.engine, sid, plan, digest))["updated"] == 11
    assert (await apply(c.engine, sid, plan, digest))["unchanged"] == 11
    async with c.engine.connect() as conn:
        data = await inputs(conn, [selected.product_id], offer_ids=[selected.id, another.id])
        assert any(f["value"] == "1.22×50" for f in data[selected.id]["previous"]["facts"])
        assert data[another.id]["previous"]["offer_id"] == str(another.id)
    assert (await apply(c.engine, sid, plan, digest, undo=True))["updated"] == 11
    assert (await apply(c.engine, sid, plan, digest, undo=True))["unchanged"] == 11
    async with c.engine.connect() as conn:
        data = await inputs(conn, [selected.product_id], offer_ids=[selected.id, another.id])
        assert all(not r["previous"] for r in data.values())
    # Вернуть раздельные карточки до проверок общих счётчиков и повторных публикаций.
    async with c.engine.begin() as conn:
        await conn.execute(
            offers.update().where(offers.c.id == another.id).values(product_id=another.product_id)
        )
    assert await state(zenon) == snapshot
    assert {k: r.current_version_id for k, r in (await state(zenon)).items()} == {
        k: r.current_version_id for k, r in snapshot.items()
    }
    assert await state(lotar) == updated
