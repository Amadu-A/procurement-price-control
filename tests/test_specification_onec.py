# tests/test_specification_onec.py
"""Совместимость Mapper, разных владельцев, строгих версий и тарифов одной партии."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import update

from app.application.specification_name_matching import model_row
from app.domain.catalog import fingerprint
from app.domain.specification_onec import links, quantities, reason_code
from app.domain.specification_prices import choose_price
from app.domain.specification_review import initial, make_registry
from app.infrastructure.database.schema import jobs
from app.infrastructure.specification_io import inspect_file, rows, write_json
from app.main import create_app
from app.presentation.onec_contract import PricedDocument, Review, example
from tests.test_postgres import flow as flow
from tests.test_specification_pricing import offer, price_rule
from tests.test_web_export import line, original, tariff

BASE = "/api/v1/specification-pricing"


def strip(result):
    result.pop("pricing_summary")
    for item in result["items"]:
        item.pop("pricing")
    return result


def test_examples_and_units():
    for key in ("automatic", "unpriced"):
        document = example(key)
        PricedDocument.model_validate(document)
        assert strip(document) == example("request")
    sample = example("automatic")["items"][0]["pricing"]
    assert sample["source_unit_price"] == "50.00" and sample["purchase_price"] == "5000.00"
    assert sample["effective_unit_price"] == "83.333333333333"
    assert links({"source_url": "https://example.org/"})["source_url"] is None
    assert (
        reason_code({"status": "no_price"}, {"calculation_error": "Неизвестна единица"}, {})
        == "unknown_package"
    )
    assert reason_code({}, {"refresh_status": "withdrawn"}, {}) == "source_failed"
    assert reason_code({}, {}, {"status": "error"}) == "extraction_failed"


def test_reel_agreement_and_supplier_failure():
    req = dict(unit="м", quantity="120", name="Провод")
    tariff = offer(
        price_unit="шт.",
        original_name="Провод бухта 100 м",
        vat_mode="unknown",
        retail_price=Decimal(5000),
    )
    context = dict(
        date=datetime(2026, 1, 1).date(),
        tax_comparison_mode="estimate",
        comparison_currency="RUB",
        quote_errors={"o": "Нет ответа"},
    )
    price = choose_price(req, [tariff], {}, context)
    assert price["total"] == "10000.00" and price["vat_rate"] is None
    assert (
        price["supplier_quantity"] == "2"
        and price["actual_quantity"] == "200"
        and price["excess_quantity"] == "80"
    )
    assert quantities(price, dict(Quantity="120", Units="м"))["source_unit_price"] == "50.00"
    assert reason_code(price, {}, {}) == "saved_after_failure"
    discounted = choose_price(
        req, [dict(tariff, vat_mode="included")], {"s": [price_rule()]}, context
    )
    assert discounted["total"] == "9000.00"


def test_limits_and_reserved(tmp_path):
    source = dict(
        Caption="Я" * 32000,
        Note="Н" * 20000,
        Brand="",
        Article="",
        UserComment1=" " * 32000,
        Pages="01",
        Units="м",
        Quantity="01",
    )
    doc = dict(items=[dict(source=source, index=0, matching={}, onec=None)])
    row = rows(doc, 1)[0]
    assert len(model_row(row)["note"]) == 1024 and len(source["Note"]) == 20000
    with pytest.raises(ValueError, match=r"items\[0\]\.source.Note.*20000"):
        rows({"items": [{"source": dict(source, Note=source["Note"] + "я")}]}, 1)
    with pytest.raises(ValueError, match="items"):
        rows(doc | dict(items=doc["items"] * 2), 1)
    path = tmp_path / "test.json"
    for extra in (
        dict(pricing_summary=None),
        dict(review={}),
        dict(items=[dict(source=source, pricing={})]),
    ):
        path.write_text(json.dumps(doc | extra), "utf8")
        with pytest.raises(ValueError, match="зарезервировано"):
            inspect_file(path, "test.json", 1, 1000000)


def test_swagger_and_permissions(settings):
    with TestClient(create_app(settings)) as c:
        html = c.get("/docs").text
        assert 'src="/static/swagger-ui/' in html and "https://" not in html
        schema = c.get("/openapi.json").json()
        models = schema["components"]["schemas"]
        for model, field in (("ReviewRow", "choices"), ("Pricing", "offers")):
            assert models[model]["properties"][field]["maxItems"] == 3
            assert models[model]["properties"]["web_" + field]["maxItems"] == 5
        assert schema["components"]["securitySchemes"]["OneCKey"]["name"] == "X-API-Key"
        route = schema["paths"][BASE + "/import-json"]["post"]
        assert route["security"] == [{"OneCKey": []}]
        assert [p["name"] for p in route["parameters"] if p["in"] == "query"] == ["web"]
        assert not {p["name"] for p in schema["paths"][BASE]["post"]["parameters"]} & {
            "refresh",
            "budget",
            "articles",
            "names",
        }
        assert "ВключатьОриентиры" not in c.get("/static/onec/pricing.bsl").text
        assert route["requestBody"]["content"]["application/json"]["example"] == example("request")
        assert c.post(BASE + "/import-json", json={}).json()["code"] == "unauthorized"
        headers = {"X-API-Key": settings.onec_api_key.get_secret_value()}
        assert c.post(BASE + "/index", headers=headers).status_code == 401
        assert c.post(BASE + "/import-json?web=true", json={}, headers=headers).status_code == 422
        assert (
            c.post(
                BASE + "/import-json", headers=headers, content=b" " * (settings.spec_max_bytes + 1)
            ).status_code
            == 413
        )


@pytest.mark.parametrize("position", [4, 5])
def test_onec_select_and_approve_later_web_offers(settings, monkeypatch, position):
    """Готовые наблюдения и файловый снимок без живого каталога и обращений к продавцам."""
    app = create_app(settings)
    container = app.state.container
    job = dict(
        id=uuid4(),
        status="succeeded",
        finished_at=datetime.now(UTC),
        filename="specification.json",
        parameters=dict(web=True, budget=True),
        progress=dict(currency="RUB", budget=True, result_path="automatic"),
    )
    local = [tariff(f"База {n}", "200.00") | dict(technical_key=str(n)) for n in range(4)]
    doc = original([line(0, *local)])
    web = [
        tariff(f"Интернет {n}", f"{n}00.00")
        | dict(
            offer_id=str(uuid4()),
            source_url=f"https://seller.example/item/{n}",
            product_id=None,
            product_card_url=None,
            supplier_id=None,
            source_type="web",
            selectable=True,
            verified=True,
            manual_only=False,
        )
        for n in range(1, 7)
    ]
    state = initial() | dict(
        online={"0": dict(choices=web, files=[])}, web=dict(status="completed", todo={})
    )
    folder = container.spec_documents.auto_folder(job)
    folder.mkdir(parents=True)
    write_json(folder / "result.json", doc)
    write_json(folder / "choices.json", make_registry(doc, [2]))
    write_json(folder / "review.json", state)

    @asynccontextmanager
    async def locked(ident, owner):
        assert ident == job["id"] and owner == "1c"
        yield job, None

    monkeypatch.setattr(container.spec_jobs, "get", AsyncMock(return_value=job))
    monkeypatch.setattr(container.spec_jobs, "locked", locked)
    monkeypatch.setattr(container.spec_jobs, "mark_web", AsyncMock())
    verify = AsyncMock(side_effect=lambda job, row, price, pages: price)
    monkeypatch.setattr(container.online, "recheck", verify)
    search = AsyncMock(side_effect=AssertionError("Повторный поиск Kimi"))
    monkeypatch.setattr(container.kimi, "search", search)
    path = f"{BASE}/{job['id']}"
    headers = {"X-API-Key": settings.onec_api_key.get_secret_value()}
    with TestClient(app, headers=headers) as client:
        review = Review.model_validate(client.get(path + "/review").json())
        row = review.rows[0]
        assert len(row.choices) == 3
        assert [x.offer_id for x in row.web_choices] == [x["offer_id"] for x in web[:5]]
        chosen = row.web_choices[position - 1]
        payload = dict(row_id=row.row_id, revision=review.revision, action="select")
        url = path + "/selection"
        assert client.patch(url, json=dict(payload, offer_id=web[5]["offer_id"])).status_code == 422
        changed = client.patch(url, json=dict(payload, offer_id=chosen.offer_id))
        assert changed.status_code == 200, changed.text
        draft = Review.model_validate(client.get(path + "/review").json())
        assert draft.rows[0].selected_offer_id == chosen.offer_id
        assert len(draft.rows[0].web_choices) == 5
        current = client.get(path + "/result.json?version=current&view=onec").json()
        assert (
            current["items"][0]["pricing"]["web_offers"] == changed.json()["rows"][0]["web_choices"]
        )
        approved = client.post(path + "/approve", json={"revision": draft.revision})
        assert approved.status_code == 200, approved.text
        assert Review.model_validate(approved.json()).status == "approved"
        result = client.get(path + "/result.json?version=approved&view=onec")
        assert result.status_code == 200, result.text
        price = PricedDocument.model_validate(result.json()).items[0].pricing
        assert price.offer_id == chosen.offer_id and price.total == chosen.total
        assert price.web_offer_url == chosen.web_offer_url == web[position - 1]["source_url"]
        assert len(price.offers) == 3 and len(price.web_offers) == 5
        assert price.web_offers[0].offer_id == chosen.offer_id
    search.assert_not_awaited()
    verify.assert_awaited_once()


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД")
async def test_onec_concurrent_and_frozen(flow):
    client, c = flow
    headers = {
        "X-API-Key": c.settings.onec_api_key.get_secret_value(),
        "Idempotency-Key": str(uuid4()),
    }
    doc = example("request")
    item = doc["items"][1]
    doc["items"][1] = dict(
        source={**item, "Note": "Ю" * 20000}, index=1, onec=None, matching=item["matching"]
    )
    url = BASE + "/import-json?names=false&refresh=false"

    async def send():
        response = await client.post(url, headers=headers, json=doc)
        assert response.status_code == 202, response.text
        return response.json()["job_id"]

    a, b = await asyncio.gather(send(), send())
    assert a == b
    for suffix in ("", "?web=false", "?articles=false&names=false&budget=false&refresh=true"):
        assert (
            await client.post(BASE + "/import-json" + suffix, headers=headers, json=doc)
        ).json()["job_id"] == a
    assert (await client.post(url + "&web=true", headers=headers, json=doc)).status_code == 409
    assert (await client.post(url, headers=headers, json=doc | dict(counter=2))).status_code == 409
    path = BASE + "/" + a
    assert (await client.get(path)).status_code == 404

    async def result(version):
        return await client.get(
            path + "/result.json?version=" + version + "&view=onec", headers=headers
        )

    assert (await result("approved")).status_code == 409
    job = await c.jobs.claim(UUID(a))
    assert (
        all(job[0]["parameters"][flag] for flag in ("articles", "names", "budget"))
        and not job[0]["parameters"]["refresh"]
    )
    await c.spec_pricing.execute(job[0])
    state = (await client.get(path, headers=headers)).json()
    assert state["available_versions"] == ["automatic"] and state["expires_at"]
    assert (await result("approved")).json()["code"] == "not_approved"
    initial = await result("automatic")
    assert initial.status_code == 200 and initial.json()["pricing_summary"]["unpriced"] == 3
    assert strip(initial.json()) == doc
    book = load_workbook(
        BytesIO((await client.get(path + "/result.xlsx", headers=headers)).content)
    )
    assert book.active["I2"].value is None and book.active["S3"].value == item["Note"] + "Ю" * 20000
    book.close()
    approved = await client.post(path + "/approve", json={"revision": 0}, headers=headers)
    assert approved.status_code == 200, approved.text
    frozen = await result("approved")
    assert strip(frozen.json()) == doc
    assert (await result("automatic")).content == initial.content
    assert (
        await client.patch(
            path + "/selection",
            headers=headers,
            json={"revision": 1, "row_id": "0", "action": "clear"},
        )
    ).status_code == 422
    assert (await result("approved")).content == frozen.content
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == UUID(a))
            .values(finished_at=datetime.now(UTC) - timedelta(days=120))
        )
    assert (await result("approved")).status_code == 410


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД")
async def test_old_fingerprint_and_optional_web(flow, monkeypatch):
    client, c = flow
    header = {
        "X-API-Key": c.settings.onec_api_key.get_secret_value(),
        "Idempotency-Key": str(uuid4()),
        "Content-Type": "application/json",
    }
    raw = json.dumps(
        {"items": [{"Caption": "Болт М20х80 ГОСТ 7798-70", "Units": "шт", "Quantity": 5}]}
    ).encode()
    doc = sha256(raw).hexdigest()
    prior = dict(
        articles=False,
        names=False,
        refresh=True,
        organization_guid=None,
        project_code=None,
        comparison_currency="RUB",
        tax_comparison_mode="estimate",
    )
    filename = "specification.json"
    old = await c.spec_jobs.create(
        "1c",
        "spec_pricing",
        prior,
        header["Idempotency-Key"],
        fingerprint([filename, doc, prior]),
        filename=filename,
        total=1,
    )
    url = BASE + "/import-json"

    async def send(suffix, body=raw):
        return await client.post(url + suffix, headers=header, content=body)

    repeated = await send("?names=false&articles=false&refresh=true&budget=false")
    assert repeated.json()["job_id"] == str(old)
    assert (await send("", raw + b" ")).status_code == 409
    assert (await send("?web=true")).status_code == 409
    assert (await send("?project_code=renamed")).status_code == 409
    header["Idempotency-Key"] = str(uuid4())
    org, contract = str(uuid4()), str(uuid4())
    c.settings.spec_web_region = "Омск"
    response = await send(
        f"?web=true&web_mode=missing&web_region=ignored&organization_guid={org}&contract_guid={contract}&project_code=shop&comparison_currency=RUB&tax_comparison_mode=with_vat&refresh=true"
    )
    assert response.status_code == 202, response.text
    ident = response.json()["job_id"]
    job, _ = await c.jobs.claim(UUID(ident))
    params = job["parameters"]
    assert params == dict(
        articles=True,
        names=True,
        budget=True,
        refresh=False,
        web=True,
        web_region="Омск",
        web_mode="no_local_offers",
        web_snapshot=True,
        web_provider="kimi",
        organization_guid=org,
        contract_guid=contract,
        project_code="shop",
        comparison_currency="RUB",
        tax_comparison_mode="with_vat",
    )

    async def forbidden(*args, **kwargs):
        pytest.fail("Запрос к поставщику из спецификации")

    for service, method in (
        (c.jobs, "enqueue"),
        (c.vi, "quote"),
        (c.import_price, "execute"),
        (c.refresh_offer_quote, "execute"),
    ):
        monkeypatch.setattr(service, method, forbidden)
    # При ошибке извлечения поиск приостанавливается до первого платного запроса.
    monkeypatch.setattr(
        c.models,
        "extract",
        AsyncMock(
            return_value=dict(
                finish="stop", content=json.dumps(dict(items=[dict(row_id=0, characteristics=[])]))
            )
        ),
    )
    monkeypatch.setattr(c.vectors, "current", AsyncMock(return_value=(None, False)))
    provider = AsyncMock(return_value={"offers": [], "errors": [], "metrics": {"requests": 1}})
    monkeypatch.setattr(c.kimi, "search", provider)
    await c.spec_pricing.execute(job)
    assert await c.online.step()
    assert provider.await_count > 0
    review = (await client.get(BASE + "/" + ident + "/review", headers=header)).json()
    assert review["web"]["status"] == "completed" and review["web"]["processed"] == 1


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД")
async def test_same_input_reuses_only_model_facts_between_operators_and_onec(flow, monkeypatch):
    client, c = flow
    label = "Компенсатор резиновый антивибрационный"
    row = dict(Caption=label, Units="шт", Quantity=1, Note=str(uuid4()))
    headers = {"X-API-Key": c.settings.onec_api_key.get_secret_value()}

    async def extract(batch):
        # Модель может укоротить тип изделия при следующем обращении.
        value = label if model.await_count == 1 else "Компенсатор резиновый"
        fact = dict(name="Тип изделия", value=value, evidence=value, unit=None)
        return dict(
            finish="stop",
            content=json.dumps(dict(items=[dict(row_id=0, characteristics=[fact])])),
        )

    model = AsyncMock(side_effect=extract)
    monkeypatch.setattr(c.models, "extract", model)
    monkeypatch.setattr(c.vectors, "current", AsyncMock(return_value=(None, False)))
    commercial = AsyncMock(wraps=c.spec_catalog.commercial)
    monkeypatch.setattr(c.spec_catalog, "commercial", commercial)

    async def calculate(item, machine):
        if machine:
            reply = await client.post(
                BASE + "/import-json", headers=headers, json=dict(items=[item])
            )
        else:
            body = json.dumps(dict(items=[item])).encode()
            reply = await client.post(
                BASE, files={"file": ("sample.json", body, "application/json")}
            )
        assert reply.status_code == 202
        path = BASE + "/" + reply.json()["job_id"]
        job, _ = await c.jobs.claim(UUID(reply.json()["job_id"]))
        await c.spec_pricing.execute(job)
        auth = headers if machine else {}
        status = (await client.get(path, headers=auth)).json()
        assert "caption_key" not in status["progress"]
        facts = (await client.get(path + "/characteristics.json", headers=auth)).json()
        return job, status["progress"]["caption_calls"], facts

    first, calls, facts = await calculate(row, False)
    assert calls == 1
    second, calls, repeated = await calculate(dict(row, Quantity=2), True)
    assert calls == 0 and repeated == facts and model.await_count == 1
    assert commercial.await_count == 2 and second["id"] != first["id"]
    _, calls, _ = await calculate(dict(row, Note="с фланцем " + row["Note"]), True)
    assert calls == 1
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id.in_([first["id"], second["id"]]))
            .values(finished_at=datetime.now(UTC) - timedelta(days=120))
        )
    _, calls, _ = await calculate(row, True)
    assert calls == 1
