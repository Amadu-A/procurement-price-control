# tests/test_cbr_api.py
"""Сквозной расчёт, смена продавца и утверждение в изолированном контуре 1С."""

import os
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import insert, update

from app.domain import currency
from app.infrastructure.database.schema import offers, products, sources, suppliers, versions
from app.presentation.onec_contract import PricedDocument
from tests.test_adl_pricing import _BASE
from tests.test_cbr_rates import DAY, snap
from tests.test_gazovik_payment import madas
from tests.test_postgres import create_supplier, ok
from tests.test_postgres import flow as flow

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД"
)


async def test_mixed_approval_after_midnight(flow, monkeypatch):
    client, c = flow
    merchant = [
        await create_supplier(client, "Контроль " + name)
        for name in ("оптовой цены USD", "рублей", "условной единицы", "оплаты в евро")
    ]
    keys = [uuid4() for _ in range(3)]
    articles = ["FX-" + uuid4().hex[:10] for _ in keys]
    ids = [uuid4() for _ in merchant]
    async with c.engine.begin() as conn:
        await conn.execute(
            update(suppliers)
            .where(suppliers.c.id == UUID(merchant[0][0]["id"]))
            .values(inn="5047257410")
        )
        await conn.execute(
            update(sources)
            .where(sources.c.id == UUID(merchant[0][1]["id"]))
            .values(code="kipa_equipment", config={"parser": "kipa_xlsx"})
        )
        for pid, code in zip(keys, articles, strict=True):
            await conn.execute(
                insert(products).values(
                    id=pid,
                    identity_key=code,
                    mpn=code,
                    unit="шт.",
                    attributes={"brand": "Завод"},
                    name="Адаптер " + code,
                )
            )
        for i, ((supplier, source), k) in enumerate(zip(merchant, (0, 0, 1, 2), strict=True)):
            stamp = uuid4()
            await conn.execute(
                insert(offers).values(
                    id=ids[i],
                    product_id=keys[k],
                    supplier_id=UUID(supplier["id"]),
                    source_id=UUID(source["id"]),
                    source_item_key=articles[k],
                    mpn_raw=articles[k],
                    original_brand="Завод",
                    original_name="Адаптер " + articles[k],
                    source_details=dict(madas()["source_details"], name="Адаптер " + articles[k])
                    if i == 3
                    else None,
                )
            )
            price = [1780, 120000, None, 3094][i]
            terms = [
                dict(single_gross_price=True),
                {},
                dict(adl=True, base=dict(_BASE, net="100"), retail_only=True),
                madas()["source_terms"],
            ][i]
            await conn.execute(
                insert(versions).values(
                    id=stamp,
                    offer_id=ids[i],
                    value_hash=articles[k],
                    currency=["USD", "RUB", "RUB", "EUR"][i],
                    source_terms=terms,
                    price_quantity=1,
                    price_unit="шт.",
                    price_status="numeric",
                    source_type="price_list",
                    price_with_vat=price,
                    listed_price=price,
                    vat_mode="excluded" if i == 2 else "included",
                )
            )
            await conn.execute(
                update(offers).where(offers.c.id == ids[i]).values(current_version_id=stamp)
            )
    today = [DAY]
    monkeypatch.setattr(currency, "today", lambda: today[0])

    async def current(day):
        today[0] += timedelta(days=1)
        return snap(day=day)

    reader = AsyncMock(side_effect=current)
    monkeypatch.setattr(c.spec_catalog, "currency_snapshot", reader)
    monkeypatch.setattr(c.vectors, "current", AsyncMock(return_value=(None, False)))
    monkeypatch.setattr(
        c.models, "extract", AsyncMock(return_value=dict(finish="stop", content='{"items":[]}'))
    )
    headers = {"X-API-Key": c.settings.onec_api_key.get_secret_value()}
    base = "/api/v1/specification-pricing"
    doc = dict(
        items=[
            dict(
                source=dict(
                    Caption="Адаптер",
                    Brand="Завод",
                    Article=code,
                    Units="шт.",
                    Quantity=2 if i == 0 else 1,
                )
            )
            for i, code in enumerate(articles)
        ]
    )
    job = ok(await client.post(base + "/import-json", headers=headers, json=doc), 202)["job_id"]
    path = base + "/" + job
    await c.spec_pricing.execute((await c.jobs.claim(UUID(job)))[0])

    async def result(version):
        data = ok(
            await client.get(
                path + "/result.json?version=" + version + "&view=onec", headers=headers
            )
        )
        PricedDocument.model_validate(data)
        assert data["pricing_summary"]["currency_snapshot"]["day"] == str(DAY)
        return [r["pricing"] for r in data["items"]]

    original = await result("automatic")
    assert [r["total"] for r in original] == ["240000.00", "9450.00", "278460.00"]
    assert original[0]["offer_id"] == str(ids[1])
    option = next(x for x in original[0]["offers"] if x["offer_id"] == str(ids[0]))
    assert option["valuation"]["original"] == "1780.00" and not option["order_allowed"]
    updated = ok(
        await client.patch(
            path + "/selection",
            headers=headers,
            json=dict(revision=0, row_id="0", action="select", offer_id=str(ids[0])),
        )
    )
    assert (await result("current"))[0]["total"] == "320400.00"
    ok(
        await client.post(
            path + "/approve", headers=headers, json={"revision": updated["revision"]}
        )
    )
    approved = await result("approved")
    assert approved[0]["total"] == "320400.00" and not approved[0]["order_allowed"]
    assert approved[0]["valuation"] == option["valuation"]
    assert await result("automatic") == original
    reader.assert_awaited_once_with(DAY)
    response = await client.get(path + "/result.xlsx?version=current", headers=headers)
    assert response.status_code == 200
    wb = load_workbook(BytesIO(response.content))
    assert wb.active["I2"].value == 160200 and wb.active["L2"].value == 320400
    assert "1780.00 USD" in wb.active["I2"].comment.text
    wb.close()
