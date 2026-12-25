# tests/test_kimi_integration.py
"""Цепочка 1С и worker на изолированной PostgreSQL, без внешнего поиска и сети продавцов."""

import os
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from openpyxl import load_workbook

from app.presentation.onec_contract import PricedDocument
from tests.test_kimi_cards import HIT, NAME, URL
from tests.test_postgres import flow as flow
from tests.test_postgres import ok
from tests.test_specification_onec import BASE

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД"
)


async def test_kimi_worker_mapper_approval_and_excel(flow, monkeypatch):
    client, c = flow
    headers = {
        "X-API-Key": c.settings.onec_api_key.get_secret_value(),
        "Idempotency-Key": str(uuid4()),
    }
    document = dict(
        items=[
            dict(
                source=dict(Caption=NAME, Quantity=q, Units="шт.", Note="Только для расчёта"),
                index=i,
                onec=dict(onec_guid=str(uuid4())),
                matching={},
            )
            for i, q in enumerate([10, 7])
        ]
    )
    offers = [HIT, dict(HIT, url=URL + "/kg", price="233.98", unit="кг")]
    search = AsyncMock(
        return_value=dict(offers=offers, errors=[], metrics={"requests": 1, "web_search_call": 1})
    )
    monkeypatch.setattr(c.kimi, "search", search)
    monkeypatch.setattr(c.vectors, "current", AsyncMock(return_value=(None, False)))
    monkeypatch.setattr(
        c.models,
        "extract",
        AsyncMock(
            return_value=dict(
                finish="stop", content='{"items":[{"row_id":0,"characteristics":[]}]}'
            )
        ),
    )
    rate = 223

    def load_page(url, settings, allow_render=False):
        assert url in {URL, URL + "/kg"}
        amount = f"{rate} ₽/шт." if url == URL else "233,98 ₽/кг"
        return dict(
            body=f'<main><h1>{NAME}</h1><p class="price">{amount}</p><p class="stock">В наличии</p></main>',
            final=url,
        )

    monkeypatch.setattr("app.infrastructure.specification_web.load_page", load_page)
    url = BASE + "/import-json?web=true"
    ident = ok(await client.post(url, headers=headers, json=document), 202)["job_id"]
    assert ok(await client.post(url, headers=headers, json=document), 202)["job_id"] == ident
    path = f"{BASE}/{ident}"

    async def get(suffix=""):
        return ok(await client.get(path + suffix, headers=headers))

    async def select(row, oid, revision):
        return await client.patch(
            path + "/selection",
            headers=headers,
            json=dict(row_id=row, revision=revision, action="select", offer_id=oid),
        )

    job, _ = await c.jobs.claim(UUID(ident))
    await c.spec_pricing.execute(job)
    pending = await get()
    assert not pending["ready"] and not pending["web_complete"] and pending["status"] == "running"
    assert not pending["available_versions"]
    assert pending["web"]["status"] == "running"
    search.assert_not_awaited()
    assert await c.online.step()
    search.assert_awaited_once()
    query = search.await_args.args[0]
    assert query["name"] == NAME and set(query) == {
        "name",
        "article",
        "brand",
        "unit",
        "region",
        "quantity",
    }
    assert query["quantity"] == "10 или 7"
    status = await get()
    assert status["ready"] and status["web_complete"] and status["web"]["processed"] == 2
    automatic = await get("/result.json?version=automatic&view=onec")
    review = await get("/review")
    rev = review["revision"]
    current = await get("/result.json?version=current&view=onec")
    assert current == automatic
    PricedDocument.model_validate(current)
    ids = []
    for row, item, total in zip(
        review["rows"], current["items"], ["2230.00", "1561.00"], strict=True
    ):
        web = item["pricing"]["web_offers"]
        assert web == row["web_choices"]
        priced, unpriced = web
        assert priced["verified"] and priced["selectable"] and priced["total"] == total
        assert priced["source_unit_price"] == "223.00" and priced["web_offer_url"] == URL
        assert priced["product_id"] is priced["product_card_url"] is priced["offer_url"] is None
        assert not unpriced["verified"] and not unpriced["selectable"]
        assert unpriced["total"] is None and unpriced["raw_price"] == "233.98"
        assert (await select(row["row_id"], unpriced["offer_id"], rev)).status_code == 422
        ids.append(priced["offer_id"])
    assert ids[0] != ids[1]
    assert (await select("1", ids[0], rev)).status_code == 422
    for i, oid in enumerate(ids):
        change = ok(await select(str(i), oid, rev))
        rev = change["revision"]
        chosen = next(r for r in change["rows"] if r["row_id"] == str(i))
        assert chosen["selected_offer_id"] == oid and chosen["selected_source"] == "web"
    assert change["summary"]["budget_total"] == "3791.00"

    rate = 224
    approval = {"revision": rev}
    terms = ok(await client.post(path + "/approve", headers=headers, json=approval), 409)
    assert terms["code"] == "terms" and len(terms["changes"]) == 2
    approval["confirmation"] = terms["confirmation"]
    approved = ok(await client.post(path + "/approve", headers=headers, json=approval))
    assert approved["status"] == "approved" and approved["summary"]["budget_total"] == "3808.00"
    frozen = await get("/result.json?version=approved&view=onec")
    PricedDocument.model_validate(frozen)
    for i, item in enumerate(frozen["items"]):
        assert (
            item["onec"] == document["items"][i]["onec"]
            and item["source"] == document["items"][i]["source"]
        )
        p = item["pricing"]
        assert p["offer_id"] == ids[i] and p["web_offer_url"] == URL
        assert p["offer_version_id"] == p["web_offers"][0]["offer_version_id"]
        assert p["offer_version_id"] != review["rows"][i]["web_choices"][0]["offer_version_id"]
        assert not any(v["selectable"] for v in p["web_offers"])
    xlsx = await client.get(path + "/result.xlsx", headers=headers)
    assert xlsx.status_code == 200
    book = load_workbook(BytesIO(xlsx.content))
    try:
        for i, total in enumerate([2240, 1568], 2):
            assert book.active[f"I{i}"].value == 224 and book.active[f"L{i}"].value == total
            assert book.active[f"AB{i}"].hyperlink.target == URL
            assert book.active[f"AC{i}"].value is None
    finally:
        book.close()
    assert (await select("0", ids[0], approved["revision"])).status_code == 422
    assert await get("/result.json?version=approved&view=onec") == frozen
    assert await get("/result.json?version=automatic&view=onec") == automatic
    xlsx = await client.get(path + "/result.xlsx?version=automatic", headers=headers)
    book = load_workbook(BytesIO(xlsx.content))
    try:
        # Страница не подтвердила регион и продавца. До ручного выбора это ориентир.
        assert automatic["items"][0]["pricing"]["total"] is None
        assert book.active["I2"].value == 223 and book.active["L2"].value is None
    finally:
        book.close()
    search.assert_awaited_once()
