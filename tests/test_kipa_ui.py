# tests/test_kipa_ui.py
"""Проверка комплекта, расписание, ручная загрузка и карточка насосов КИПА."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from lxml import html
from playwright.sync_api import expect

from app.domain import currency
from app.infrastructure.database.catalog import price_options
from app.infrastructure.sources.kipa import KipaParser
from app.presentation import web
from tests.kipa_books import TABS, kipa_book
from tests.test_cbr_rates import DAY, pump, snap
from tests.test_specification_browser import chromium  # noqa: F401

SOURCE, OWNER, OTHER = uuid4(), uuid4(), uuid4()
URL = "https://www.kipa.ru/docs/"
NOW = datetime(2026, 12, 30, 8, 15, tzinfo=UTC)


def manifest(edition):
    files = {}
    for code in TABS:
        filename = f"price_KIPA_{code}_{edition}.xlsx"
        files[code] = dict(
            filename=filename,
            url=f"https://www.kipa.ru/assets/docs/{filename}?v=2",
            sha256="a" * 64,
            rows=2,
            models=2,
        )
    return dict(edition=edition, files=files, url=URL)


async def render(operator=True, active=False):
    source = dict(
        id=SOURCE,
        supplier_id=OWNER,
        name="Насосы КИПА",
        adapter="generic",
        code="kipa_equipment",
        parser="kipa_xlsx",
        config=dict(parser="kipa_xlsx"),
        kind="xlsx",
        url=URL,
        enabled=True,
        online=True,
        connection_ok=True,
        connection_http_status=200,
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="08:00",
        accepted_at=NOW,
        last_checked_at=NOW,
        next_refresh_at=datetime(2027, 1, 2, 5, tzinfo=UTC),
        kipa=manifest("2026-2"),
    )
    extra = dict(
        source,
        id=OTHER,
        code="kipa_grandfar_pumps",
        name="GRANDFAR",
        parser="grandfar_xlsx",
        config=dict(parser="grandfar_xlsx"),
        url=None,
        enabled=False,
        online=False,
        kipa=None,
        refresh_interval_hours=0,
    )
    seller = dict(id=OWNER, name="КИПА", files=[], agreement_count=0, offer_count=20, online=True)
    job = dict(
        id=uuid4(),
        source_id=SOURCE,
        actor="scheduler",
        created_at=NOW,
        kind="refresh",
        status="running" if active else "succeeded",
        progress=dict(kipa=source["kipa"], product_rows=8),
    )
    failure = dict(
        job, id=uuid4(), status="failed", progress=dict(series="INL"), error="Сбой <XLSX>"
    )
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=[source, extra]),
        supplier_list=AsyncMock(return_value=[seller]),
        latest_source_jobs=AsyncMock(return_value=[job]),
        source_choices=AsyncMock(return_value=[source, extra]),
        supplier_choices=AsyncMock(return_value=[seller]),
        job_list=AsyncMock(return_value=[job, failure]),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Moscow")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    supplier = (await web.suppliers(request, "")).body.decode()
    catalog.latest_source_jobs.assert_awaited_once_with([SOURCE])
    request.url.path = "/prices"
    prices = (await web.prices(request)).body.decode()
    return {"/suppliers": supplier, "/prices": prices}


async def test_files_history_calendar_and_rights():
    pages = await render()
    for page in pages.values():
        assert "Прайсы АДЛ" not in page
        assert "Сбой &lt;XLSX&gt;" in page
        files = html.fromstring(page).xpath("//details[@data-kipa-files]//a/@href")
        assert sorted(files) == sorted(f["url"] for f in manifest("2026-2")["files"].values())
    body = pages["/suppliers"]
    assert "Принятая редакция" in body and "История ошибок по сериям" in body
    assert "02.01.2027 08:00" in body and "02.01.2027 05:00 UTC" in body
    assert f'value="{SOURCE}"' in pages["/prices"] and f'value="{OTHER}"' in pages["/prices"]
    guest = (await render(operator=False))["/suppliers"]
    assert "Прайсы КИПА" in guest and "data-source-editor" not in guest and "Сбой" not in guest
    running = html.fromstring((await render(active=True))["/suppliers"])
    assert running.xpath("//button[@data-refresh-supplier and @disabled]")
    assert running.xpath("//button[@data-kipa-check and @disabled]")
    assert not web.kipa_evidence("https://www.kipa.ru.example.org/assets/docs/test.xlsx")
    assert not web.kipa_evidence("http://www.kipa.ru/assets/docs/test.xlsx")
    assert not web.kipa_evidence("https://user@www.kipa.ru/assets/docs/test.xlsx")
    status = web._series_result(dict(is_kipa=True, connection_checked_at=NOW), None)
    assert status["message"] == "Прайс не принят"


@pytest.fixture(scope="module")
def pages():
    return asyncio.run(render())


def test_check_refresh_schedule_and_manual_upload(pages, chromium):  # noqa: F811
    calls = []
    errors = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        if url.path in pages:
            return route.fulfill(body=pages[url.path], content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / url.path.lstrip("/"))
        assert req.headers["x-csrf-token"] == "test"
        upload = url.path.endswith("/upload")
        calls.append((url.path, url.query, req.method, None if upload else req.post_data_json))
        if url.path.endswith("/check"):
            if len(calls) == 1:
                return route.fulfill(json=dict(ok=True, http_status=200, kipa=manifest("2027-1")))
            return route.fulfill(json=dict(ok=False, http_status=200, error="Нет INK"))
        return route.fulfill(json=dict(id="new"))

    tab = chromium.new_page()
    endpoint = f"/api/v1/sources/{SOURCE}"
    try:
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        tab.route("**/*", serve)
        tab.goto(f"http://prices.test/suppliers#kipa-{SOURCE}")
        form = tab.locator("[data-source-editor]:has([data-kipa])")
        expect(form).to_be_visible()
        expect(form.locator("[name=price_url]")).to_have_value(URL)
        expect(form.locator("[name=price_url]")).not_to_be_editable()
        expect(form.locator("[name=refresh_weekday]")).to_have_value("5")
        expect(form.locator("[name=refresh_time]")).to_have_value("08:00")
        check = form.get_by_text("Проверить подключение", exact=True)
        check.click()
        found = form.locator("[data-kipa-discovered]")
        expect(found.locator("a")).to_have_count(4)
        expect(found).to_contain_text("2027-1")
        expect(form.locator("[data-kipa-files]")).to_contain_text("2026-2")
        tab.set_viewport_size(dict(width=390, height=800))
        form.locator("[data-kipa-files] summary").click()
        assert form.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        tab.set_viewport_size(dict(width=1280, height=950))
        assert calls == [("/api/v1/sources/check", "", "POST", dict(source_id=str(SOURCE)))]
        check.click()
        expect(form.locator("[data-connection-status]")).to_contain_text("HTTP 200 · Нет INK")
        expect(found).to_be_empty()
        expect(form.locator("[data-kipa-files]")).to_contain_text("2026-2")
        with tab.expect_navigation():
            form.get_by_text("Сохранить расписание").click()
        assert calls[-1] == (
            endpoint,
            "",
            "PATCH",
            dict(refresh_interval_hours=168, refresh_weekday=5, refresh_time="08:00"),
        )
        form.get_by_text("Обновить прайс", exact=True).click()
        expect(tab).to_have_url(f"http://prices.test/prices?source_id={SOURCE}")
        assert calls[-1][:3] == (endpoint + "/refresh", "", "POST")
        tab.goto("http://prices.test/prices")
        tab.locator("[data-supplier]").select_option(str(OWNER))
        tab.locator("[data-source]").select_option(str(SOURCE))
        expect(tab.locator("[data-file-formats]")).to_have_text("Сводная книга XLSX")
        tab.locator("[data-file]").set_input_files(
            dict(name="test.xlsx", mimeType="application/octet-stream", buffer=kipa_book())
        )
        with tab.expect_navigation():
            tab.get_by_text("Загрузить прайс", exact=True).click()
        assert calls[-1][:3] == ("/api/v1/price-lists/upload", "", "POST")
        assert len(calls) == 5 and not errors
    finally:
        tab.close()


@pytest.mark.parametrize("rate", ["82.0458", None])
def test_shared_card_basis_and_price(settings, tmp_path, rate):
    path = tmp_path / "test.xlsx"
    path.write_bytes(kipa_book(price=563))
    parsed = KipaParser(settings).parse_configured(path, {}, lambda *_: None).rows[0]
    details = parsed["source_details"]
    details["kipa"] = dict(
        manifest("2026-2")["files"]["CNK"], edition="2026-2", code="CNK", sheet="ЦНК", cell="H6"
    )
    source = pump(listed_price=Decimal(563), price_with_vat=Decimal(563), price_unit="шт")
    row = currency.evaluate(source, DAY, snap(rate))
    [quote] = price_options(row)
    offer = dict(
        id=uuid4(),
        source_details=details,
        terms_source_terms=row["source_terms"],
        terms_vat_mode="included",
        terms_vat_rate=None,
        terms_available_quantity=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        quote=quote,
        prices=[quote],
        catalog_received_at=NOW,
    )
    card = dict(id=uuid4(), name="Общая карточка", attributes={}, supplier_count=2, articles=[])
    body = web.templates.get_template("product_drawer.html").render(
        detail=card, supplier_groups=[dict(name="КИПА", offers=[offer], history=[])], articles=[]
    )
    listing = dict(card, display_prices=[dict(quote, kipa_name=details["name"])], price_from=None)
    table = str(web.templates.get_template("catalog_row.html").module.catalog_row(listing, ""))
    for page in (body, table):
        assert details["name"] in page and "Общая карточка" in page
    text = " ".join(" ".join(html.fromstring(body).itertext()).split())
    assert "Мощность по режимам" in text and "ЦНК · H6" in text and "2026-2" in text
    assert "USD / шт с НДС" in text and "Ставка НДС" in text
    assert "Дата прайса Не указана" in text and "Получено 30.12.2026" in text
    if rate:
        assert "46 191,79 ₽" in text and "Дата оценки 25.12.2026" in text
        assert "82,0458 ₽/USD от 25.12.2026" in text
    else:
        assert "нет курса ЦБ" in text and "563,00 USD" in text and "₽" not in text
