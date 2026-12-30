# tests/test_cnp_ui.py
"""Карточка CNP, единый календарь двух серий и отображение условий розничной цены."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from lxml import html
from playwright.sync_api import expect

from app.presentation import catalog_api, web
from tests.test_specification_browser import chromium  # noqa: F401

MASTER, SPARES, OWNER = uuid4(), uuid4(), uuid4()
URL = "https://www.cnprussia.ru/price/"
SERIES = [
    dict(key="cnp_retail_rf_by", title="Оборудование", stamp="2026-11-01", status="accepted"),
    dict(key="cnp_retail_rf_by", title="Оборудование", stamp="2027-01-04", status="pending"),
    dict(key="cnp_spares", title="ЗИП", stamp="2026-11-01", status="accepted", count=3000),
]


async def _render(operator=True, status="succeeded"):
    """Рендерим основной источник вторым, чтобы проверить независимость от сортировки."""
    now = datetime(2026, 12, 30, 8, 15, tzinfo=UTC)
    source = dict(
        adapter="cnp",
        parser="cnp",
        supplier_id=OWNER,
        name="Оборудование и ЗИП",
        kind="xlsx",
        enabled=True,
        config=dict(parser="cnp", cnp_status=SERIES),
        code="cnp_retail_rf_by",
        id=MASTER,
        url=URL,
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="03:00",
        connection_http_status=200,
        connection_ok=True,
        accepted_at=now,
        last_checked_at=now,
        next_refresh_at=datetime(2027, 1, 2, tzinfo=UTC),
    )
    sources = [dict(source, code="cnp_spares", id=SPARES, name="ЗИП"), source]
    owner = dict(
        id=OWNER, name="CNP Russia", files=[], agreement_count=0, offer_count=20, online=True
    )
    job = dict(
        id=uuid4(),
        source_id=MASTER,
        status=status,
        created_at=now,
        kind="refresh",
        actor="scheduler",
        progress=dict(series=SERIES),
        error="Ошибка <формата>" if status == "failed" else None,
    )
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=sources),
        supplier_list=AsyncMock(return_value=[owner]),
        latest_source_jobs=AsyncMock(return_value=[job]),
        supplier_choices=AsyncMock(return_value=[owner]),
        source_choices=AsyncMock(return_value=sources),
        job_list=AsyncMock(return_value=[job]),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Moscow")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    page = (await web.suppliers(request, "")).body.decode()
    request.url.path = "/prices"
    prices = (await web.prices(request)).body.decode()
    assert str(OWNER) not in prices and str(SPARES) not in prices and str(MASTER) not in prices
    history = (await web.prices(request, MASTER)).body.decode()
    catalog.job_list.assert_awaited_with(source_id=MASTER)
    return {"/suppliers": page, "/prices": history}


async def test_history_and_permissions():
    pages = await _render(status="failed")
    body = pages["/suppliers"]
    assert "Ошибка &lt;формата&gt;" in body and "Ошибка обновления" in body
    assert "30.12.2026 11:15" in body and "02.01.2027 03:00" in body
    assert "04.01.2027 00:00 МСК" in body and f"/?source={SPARES}" in body
    assert f"/api/v1/sources/{SPARES}" not in body
    for page in pages.values():
        assert "Прайсы CNP" in page and "АДЛ" not in page
        assert "Ожидает вступления в силу" in page and "позиций 3 000" in page
    page = html.fromstring(body)
    assert page.xpath("//article//input[@name='price_url' and @readonly]/@value") == [URL]
    assert not page.xpath(
        "//article//textarea[@name='config'] | //article//input[@name='auth_required']"
    )
    guest = (await _render(operator=False, status="failed"))["/suppliers"]
    assert "data-source-editor" not in guest and "&lt;формата&gt;" not in guest
    active = (await _render(status="running"))["/suppliers"]
    assert html.fromstring(active).xpath("//button[@data-refresh-supplier and @disabled]")


def test_one_missing_series_prevents_green_success_badge():
    source = dict(
        adapter="cnp",
        accepted_at=datetime.now(UTC),
        config=dict(cnp_status=[SERIES[0], dict(SERIES[2], status="error", reason="Сбой ЗИП")]),
    )
    result = web._series_result(source, dict(status="succeeded"))
    assert result["status"] == "failed" and result["error"] == "Сбой ЗИП"


async def test_separate_file_cannot_replace_verified_pair(tmp_path, settings):
    queue = AsyncMock()
    container = SimpleNamespace(
        settings=settings,
        catalog=SimpleNamespace(get_source=AsyncMock(return_value=dict(adapter="cnp"))),
        storage=SimpleNamespace(staging=lambda ident: tmp_path / str(ident)),
        jobs=SimpleNamespace(enqueue=queue),
    )
    request = SimpleNamespace(
        session=dict(operator=True, csrf="test"),
        method="POST",
        headers={"X-CSRF-Token": "test"},
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
    )
    with pytest.raises(HTTPException) as error:
        await catalog_api.upload(request, MASTER, UploadFile(BytesIO(b"a"), filename="one.xlsx"))
    assert error.value.status_code == 422 and not list(tmp_path.iterdir())
    queue.assert_not_called()


@pytest.fixture(scope="module")
def pages():
    return asyncio.run(_render())


def test_one_calendar_and_manual_refresh_without_probe(pages, chromium):  # noqa: F811
    calls = []
    errors = []

    def serve(route):
        """Перехватываем все обращения браузера, включая проверку источника."""
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        if url.path in pages:
            return route.fulfill(body=pages[url.path], content_type="text/html; charset=utf-8")
        if url.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / url.path.lstrip("/"))
        assert req.headers["x-csrf-token"] == "test"
        calls.append((url.path, url.query, req.method, req.post_data_json))
        return route.fulfill(json=dict(id="new"))

    tab = chromium.new_page()
    endpoint = f"/api/v1/sources/{MASTER}"
    try:
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        tab.route("**/*", serve)
        tab.goto(f"http://prices.test/suppliers#cnp-{MASTER}")
        form = tab.locator("[data-source-editor]")
        expect(form).to_have_count(1)
        expect(form).to_be_visible()
        expect(form.locator("[data-check-connection]")).to_have_count(0)
        expect(form.locator("[name=refresh_weekday]")).to_have_value("5")
        expect(form.locator("[name=refresh_time]")).to_have_value("03:00")
        expect(form.get_by_text("История проверок")).to_have_attribute(
            "href", f"/prices?source_id={MASTER}"
        )
        with tab.expect_navigation():
            form.get_by_text("Сохранить расписание").click()
        assert calls == [
            (
                endpoint,
                "",
                "PATCH",
                dict(refresh_weekday=5, refresh_interval_hours=168, refresh_time="03:00"),
            )
        ]
        form.get_by_text("Обновить прайс").click()
        expect(tab).to_have_url(f"http://prices.test/prices?source_id={MASTER}")
        assert calls[-1][:3] == (endpoint + "/refresh", "", "POST")
        assert len(calls) == 2 and not errors
    finally:
        tab.close()


def test_product_card_keeps_series_limits_apart_from_exact_attributes():
    terms = dict(
        cnp=True,
        page=3,
        section="CDM",
        filename="Прайс.pdf",
        url="https://www.cnprussia.ru/upload/sample.pdf",
        stock_program_mark="v",
        effective="2026-11-01",
        received_at="2026-12-30T06:35:00Z",
        limits={"Максимальная мощность": "до 200 кВт"},
        conditions=["Скидки <по согласованию>"],
    )
    attributes = dict(characteristics=[dict(name="Мощность", value="0.37", unit="кВт")])
    offer = dict(
        id="item",
        source_kind="xlsx",
        terms_source_terms=terms,
        terms_available_quantity=8,
        terms_vat_rate=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        quote=dict(amount=415, label="Розничная цена", currency="USD", secondary=None),
        prices=[],
    )
    body = web.templates.get_template("product_drawer.html").render(
        detail=dict(id="id", name="Контрольный товар", attributes=attributes),
        supplier_groups=[dict(name="CNP Russia", offers=[offer], history=[offer])],
        articles=[],
        operator=False,
    )
    page = html.fromstring(body)
    text = " ".join(page.text_content().split())
    [facts] = page.xpath("//section[@aria-label='Характеристики']/dl")
    assert "0,37 кВт" in facts.text_content() and "до 200 кВт · по серии" in facts.text_content()
    assert len(attributes["characteristics"]) == 1
    assert "Складская программа" in text and "В наличии" not in text
    assert "01.11.2026" in text and "стр. 3" in text and "30.12.2026 09:35" in text
    assert "Скидки &lt;по согласованию&gt;" in body and "курс CNP на день платежа" in text
    assert terms["url"] in page.xpath("//a/@href")
    assert web.cnp_evidence("https://www.cnprussia.ru.evil.invalid/file") is None
    assert web.cnp_evidence("javascript:invalid()") is None


def test_spares_distinguish_zero_and_blank():
    render = web.templates.get_template("product_drawer.html").module.cnp_basis
    terms = dict(
        sheet="Мотор",
        row=20,
        supplier_code="B-001",
        filename="parts.xlsx",
        effective="2026-11-01",
        received_at="2026-12-30T06:35:00Z",
    )
    for kind, label in (("zero", "Указан ноль"), ("missing", "Ячейка не заполнена")):
        body = render(dict(terms, price_kind=kind))
        assert label in body and "B-001" in body and "Мотор · строка 20" in body
