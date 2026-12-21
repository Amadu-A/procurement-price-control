# tests/test_adl_ui.py
"""Карточка, проверка подключения и ручная загрузка АДЛ через общие формы."""

import asyncio
from datetime import UTC, date, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from lxml import html
from playwright.sync_api import expect

from app.application.supplier_connections import ConnectionSettingsError, SupplierConnections
from app.domain.adl_pricing import evaluate
from app.infrastructure.sources.adl.publication import BASE, AdlClient
from app.presentation import catalog_api, web
from tests.test_specification_browser import chromium  # noqa: F401

_MESSAGE = "Цены актуальны. Обновлений на сайте нет"
_SOURCE = {
    "name": "Прайсы АДЛ",
    "id": uuid4(),
    "supplier_id": uuid4(),
    "revision": 1,
    "kind": "xlsx",
    "code": "adl",
    "adapter": "adl",
    "url": BASE,
    "auth_required": False,
    "auth_credentials_encrypted": None,
    "full_catalog": False,
    "enabled": True,
    "config": {"parser": "adl", "allowed_hosts": ["adl.ru"]},
    "refresh_interval_hours": 168,
    "refresh_weekday": 3,
    "refresh_time": "04:00",
    "next_refresh_at": "2026-12-24T01:00:00+00:00",
}


async def test_connection_checks_listing_without_file_requests(tmp_path):
    source = _SOURCE.copy()
    catalog = SimpleNamespace(
        get_source=AsyncMock(return_value=source),
        record_connection=AsyncMock(return_value=True),
    )
    accepted = {"promo/кампания": dict(title="Кампания", stamp="2026-11-03")}
    adl = SimpleNamespace(accepted=AsyncMock(return_value=accepted))
    calls = []

    async def probe(current):
        client = AdlClient(None, current)
        client.listing = lambda: calls.append("page") or accepted.copy()
        return await client.probe(adl)

    con = SupplierConnections(catalog, None, None, tmp_path, adl_probe=probe)
    result = await con.check(source["id"], {})
    assert result.ok and result.http_status == 200 and calls == ["page"]
    catalog.record_connection.assert_awaited_once_with(source, result)
    adl.accepted.assert_awaited_once_with(source["id"])
    adl.accepted.return_value = {
        **accepted,
        "promo/другая": dict(title="Другая", stamp="2026-10-10"),
    }
    failure = await con.check(source["id"], {})
    assert not failure.ok and "Другая" in failure.error and "исчезла" in failure.error
    assert calls == ["page", "page"]
    for change in ({"url": None}, {"name": "Другой"}, {"config": {}}, {"auth_required": True}):
        with pytest.raises(ConnectionSettingsError, match="АДЛ"):
            await con.prepare(source, change)
    updated = await con.prepare(source, {"refresh_interval_hours": 0})
    assert updated.values["refresh_interval_hours"] == 0
    assert updated.values["config"] == source["config"]


@pytest.mark.parametrize("filename", ["example.csv", "example.PDF", "example.XLSX"])
async def test_manual_upload_reuses_registered_source(settings, tmp_path, filename):
    queue = AsyncMock(return_value=None)
    container = SimpleNamespace(
        settings=settings,
        catalog=SimpleNamespace(get_source=AsyncMock(return_value=_SOURCE)),
        storage=SimpleNamespace(staging=lambda ident: tmp_path / str(ident)),
        jobs=SimpleNamespace(enqueue=queue),
    )
    request = SimpleNamespace(
        session=dict(operator=True, csrf="test"),
        method="POST",
        headers={"X-CSRF-Token": "test"},
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
    )
    file = UploadFile(BytesIO(b"example"), filename=filename)
    if filename.endswith(".csv"):
        with pytest.raises(HTTPException) as error:
            await catalog_api.upload(request, _SOURCE["id"], file)
        assert error.value.status_code == 422 and not list(tmp_path.iterdir())
        queue.assert_not_called()
        return
    queue.return_value = uuid4()
    job = await catalog_api.upload(request, _SOURCE["id"], file)
    assert job.id == queue.return_value
    assert queue.await_args.args == (_SOURCE["id"], "operator")
    assert queue.await_args.kwargs["filename"] == filename


async def _render(operator=True, partial=False):
    owner = dict(
        id=_SOURCE["supplier_id"],
        name="АДЛ",
        inn="7718625072",
        files=[],
        agreement_count=0,
        offer_count=20,
    )
    source = dict(_SOURCE, parser="adl", online=True)
    job = dict(
        id=uuid4(),
        source_id=source["id"],
        supplier_name=owner["name"],
        source_name=source["name"],
        status="succeeded",
        kind="refresh",
        actor="scheduler",
        created_at=datetime.now(UTC),
        progress=dict(
            message="Частично обновлено" if partial else _MESSAGE,
            series=[
                dict(title="Оборудование", stamp="2026-10-09T12:30:01", status="unchanged"),
                dict(
                    title="Акция <пример>",
                    stamp="2026-11-03",
                    status="error" if partial else "unchanged",
                    reason="Служебное <уточнение>",
                ),
            ],
        ),
    )
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=[source]),
        supplier_list=AsyncMock(return_value=[owner]),
        latest_source_jobs=AsyncMock(return_value=[job]),
        supplier_choices=AsyncMock(return_value=[owner]),
        source_choices=AsyncMock(return_value=[source]),
        job_list=AsyncMock(return_value=[job]),
        journal=AsyncMock(
            return_value=[dict(details=job["progress"], created_at=job["created_at"])]
        ),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Moscow")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    pages = {}
    for route in [web.suppliers, web.prices, web.journal]:
        request.url.path = "/" + route.__name__
        response = await route(request, "") if route is web.suppliers else await route(request)
        pages[request.url.path] = response.body.decode("utf-8")
    return pages


async def test_adl_series_rendering_and_permissions():
    pages = await _render()
    for body in pages.values():
        assert _MESSAGE in body
        assert "09.10.2026 12:30:01" in body and "03.11.2026" in body
        assert "03.11.2026 00:00" not in body
        assert "Акция &lt;пример&gt;" in body and "Служебное &lt;уточнение&gt;" in body
    page = html.fromstring(pages["/suppliers"])
    assert len(page.xpath("//article//form[@data-source-editor]")) == 1
    assert page.xpath("//article//input[@name='price_url' and @readonly]")
    assert page.xpath("//article//input[@name='inn' and @readonly]")
    assert not page.xpath(
        "//article//textarea[@name='config'] | //article//input[@name='auth_required']"
    )
    assert "24.12.2026 04:00" in pages["/suppliers"]
    partial = await _render(partial=True)
    assert all("Частично обновлено" in body and "Ошибка" in body for body in partial.values())
    guest = await _render(False)
    assert "Служебное" not in guest["/suppliers"] + guest["/prices"]
    assert "data-source-editor" not in guest["/suppliers"] and "data-upload" not in guest["/prices"]


def _drawer(base, *, rate=None, promos=None):
    terms = dict(adl=True, base=base, rate=rate, promos=promos or [])
    result = evaluate(terms, day=date(2026, 12, 21))
    terms.update(result)
    offer = dict(
        id="item",
        source_kind="xlsx",
        terms_source_terms=terms,
        terms_available_quantity=8,
        terms_vat_rate=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        quote=dict(amount=result["amount"], label="Розничная цена", currency="RUB", secondary=None),
        prices=[],
    )
    body = web.templates.get_template("product_drawer.html").render(
        detail=dict(id="id", name="Контрольный товар", attributes={}),
        supplier_groups=[dict(name="АДЛ", offers=[offer], history=[offer])],
        articles=[],
        operator=False,
    )
    return html.fromstring(body)


def test_drawer_keeps_base_and_promotion_sources_and_limit():
    base = dict(
        stamp="2026-10-08T19:00:01",
        currency="RUB",
        unit="шт",
        status="priced",
        net="6000",
        url="https://adl.ru/files/price.xlsx",
        sheet="Насосы",
        price_cell="F11",
    )
    promo = dict(
        stamp="2026-11-03",
        currency="RUB",
        unit="шт",
        quantity="1",
        status="candidate",
        net="5408.01",
        page=7,
        code="396966",
        series="promo/насосы",
        url="https://adl.ru/sale.pdf",
    )
    tree = _drawer(base, promos=[promo])
    text = " ".join(tree.text_content().split())
    assert "5 408,01 ₽" in text and "6000 ₽ без НДС" in text
    assert "Лимит акции" in text and "До 1 шт" in text and "В наличии" not in text
    assert "03.11.2026 · стр. 7" in text and "396966" in text
    assert "08.10.2026 19:00:01" in text and "Насосы · F11" in text
    assert {base["url"], promo["url"]} <= set(tree.xpath("//a/@href"))


def test_drawer_separates_rate_date_from_publication_date():
    base = dict(
        stamp="2026-10-08T19:00:01",
        currency="ADL_UE",
        unit="шт",
        status="priced",
        net="165",
        url="javascript:invalid()",
        formula="1 у.е. = курс Евро ЦБ + 5%",
    )
    rate = dict(
        day="2026-12-21",
        effective="2026-12-19",
        eur="100",
        url="https://www.cbr.ru/scripts/XML_daily.asp",
    )
    tree = _drawer(base, rate=rate)
    text = " ".join(tree.text_content().split())
    assert "17 325,00 ₽" in text and "165 у. е." in text
    assert "100 ₽/EUR от 19.12.2026" in text and "оценка на 21.12.2026" in text
    assert rate["url"] in tree.xpath("//a/@href") and base["url"] not in tree.xpath("//a/@href")
    missing = _drawer(base).text_content()
    assert "Нет подтверждённого курса" in missing and "165 у. е." in missing
    assert "17 325" not in missing


@pytest.fixture(scope="module")
def pages():
    return asyncio.run(_render())


def test_adl_standard_forms(pages, chromium):  # noqa: F811
    calls = []
    errors = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        path = url.path
        if path in pages:
            return route.fulfill(body=pages[path], content_type="text/html; charset=utf-8")
        if path.startswith("/static/"):
            return route.fulfill(path=web.WEB / path.lstrip("/"))
        assert req.headers["x-csrf-token"] == "test"
        data = req.post_data_buffer if path.endswith("/upload") else req.post_data_json
        calls.append((path, req.method, data))
        if path.endswith("/check"):
            return route.fulfill(json=dict(ok=True, http_status=200))
        return route.fulfill(json=dict(id="new"))

    tab = chromium.new_page()
    ident = str(_SOURCE["id"])
    endpoint = "/api/v1/sources/" + ident
    try:
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        tab.route("**/*", serve)
        tab.goto("http://prices.test/suppliers")
        tab.locator("[data-supplier-details] > summary").click()
        form = tab.locator("[data-source-editor]")
        form.locator("[data-check-connection]").click()
        expect(form.locator("[data-connection-status]")).to_contain_text("HTTP 200")
        assert calls == [("/api/v1/sources/check", "POST", {"source_id": ident})]
        form.locator("[name=refresh_interval_hours]").select_option("0")
        with tab.expect_navigation():
            form.locator("[type=submit]").click()
        assert calls[-1] == (endpoint, "PATCH", {"refresh_interval_hours": 0})
        if not form.is_visible():
            tab.locator("[data-supplier-details] > summary").click()
        with tab.expect_navigation():
            form.locator("[data-refresh-supplier]").click()
        assert calls[-1][:2] == (endpoint + "/refresh", "POST")
        tab.locator("[data-supplier]").select_option(str(_SOURCE["supplier_id"]))
        expect(tab.locator("[data-source]")).to_have_value(ident)
        expect(tab.locator("[data-file-date]")).to_contain_text("исходное имя")
        expect(tab.locator("[data-file]")).to_have_attribute("accept", ".xlsx,.pdf")
        tab.locator("[data-file]").set_input_files(
            dict(name="promo.PDF", mimeType="application/pdf", buffer=b"%PDF-1.6")
        )
        with tab.expect_navigation():
            tab.locator("[data-upload] [type=submit]").click()
        assert calls[-1][0] == "/api/v1/price-lists/upload"
        assert b'filename="promo.PDF"' in calls[-1][2] and ident.encode() in calls[-1][2]
        assert not errors
    finally:
        tab.close()
