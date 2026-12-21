# tests/test_fiztech_ui.py
"""Одна карточка, групповые действия и независимое расписание серий ФИЗТЕХ."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from lxml import html
from playwright.sync_api import expect

from app.presentation import web
from tests.test_specification_browser import chromium  # noqa: F401

SERIES = ["Манометры ФТ", "Термометры ФТ", "Дополнительное оборудование ФТ", "ЗИП ФТ"]


async def _render(operator=True, active=False):
    owner = dict(
        name="ФИЗТЕХ",
        id="ft",
        inn="7017262078",
        files=[],
        agreement_count=0,
        offer_count=20,
    )
    sources = [
        dict(
            id=str(i),
            adapter="fiztech",
            kind="xlsx",
            supplier_id="ft",
            code="fiztech-" + str(i),
            config={},
            name=name,
            enabled=True,
            url="https://example.test/price/",
            refresh_interval_hours=168,
            refresh_time="08:00",
            refresh_weekday=5,
            next_refresh_at="2026-12-26T05:00:00+00:00",
            connection_ok=True,
        )
        for i, name in enumerate(SERIES)
    ]
    latest = [
        dict(id="j1", source_id="0", status="succeeded", progress=dict(product_rows=42)),
        dict(id="j2", source_id="1", status="failed", error="Ошибочный титул <pdf>"),
        dict(id="j3", source_id="2", status="succeeded", progress=dict(not_modified=True)),
    ]
    if active:
        latest.append(dict(id="j4", source_id="3", status="running", progress=dict(stage="Разбор")))
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=sources),
        supplier_list=AsyncMock(return_value=[owner]),
        latest_source_jobs=AsyncMock(return_value=latest),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Moscow")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    response = await web.suppliers(request, "")
    return response.body.decode("utf-8")


async def test_fiztech_group_status_and_permissions():
    body = await _render(active=True)
    tree = html.fromstring(body)
    assert len(tree.xpath("//article")) == 1
    assert len(tree.xpath("//form[@data-fiztech-schedule]")) == 4
    assert tree.xpath("//button[@data-fiztech-action='refresh' and @disabled]")
    assert tree.xpath("//section[@data-active-job='j4']")
    assert "Разбор" in body and "26.12.2026 08:00" in body
    assert "Успешно обработано · 2 из 4" in body
    assert "Проверено без изменений" in body
    assert "Ошибочный титул &lt;pdf&gt;" in body
    assert not tree.xpath("//article//input[@name='price_url'] | //form[@data-source-editor]")
    assert "Добавить источник прайса" not in body
    guest = await _render(operator=False)
    assert "Ошибочный титул" not in guest and "data-fiztech-action" not in guest
    assert "data-fiztech-schedule" not in guest and "Повторить обновление" not in guest


@pytest.fixture(scope="module")
def supplier_card():
    return asyncio.run(_render())


def test_fiztech_browser_actions(supplier_card, chromium):  # noqa: F811
    """Chromium получает шаблон и реальные модули, запросы перехватываются до сети."""
    calls = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        path = url.path
        if path == "/suppliers":
            return route.fulfill(body=supplier_card, content_type="text/html; charset=utf-8")
        if path.startswith("/static/"):
            return route.fulfill(path=web.WEB / path.lstrip("/"))
        if req.method == "GET":
            return route.fulfill(json=dict(progress={}, status="running"))
        assert req.headers["x-csrf-token"] == "test"
        calls.append((path, req.method, req.post_data_json))
        if path.endswith("/fiztech/check") or path.endswith("/fiztech/refresh"):
            rows = [
                dict(
                    name=name,
                    source_id=str(i),
                    ok=i != 1,
                    message=f"Серия {i} <pdf>",
                    job_id=None if i == 1 else "job" + str(i),
                )
                for i, name in enumerate(SERIES)
            ]
            return route.fulfill(json=dict(message="Успешно 3 из 4", results=rows))
        return route.fulfill(json=dict(id="new"))

    page = chromium.new_page()
    errors = []
    try:
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", serve)
        page.goto("http://prices.test/suppliers")
        page.locator("[data-supplier-details] > summary").click()
        page.locator('[data-fiztech-action="check"]').click()
        expect(page.locator("[data-supplier-connection-badge]")).to_contain_text("3 из 4")
        expect(page.locator("[data-series-check]").nth(1)).to_have_text("Серия 1 <pdf>")
        assert calls[-1][:2] == ("/api/v1/suppliers/ft/fiztech/check", "POST")
        section = page.locator('[data-fiztech-source="1"]')
        section.locator("summary").click()
        section.locator("select[name=refresh_interval_hours]").select_option("0")
        expect(section.locator("[data-calendar]")).to_be_hidden()
        with page.expect_navigation():
            section.locator("[type=submit]").click()
        assert calls[-1] == ("/api/v1/sources/1", "PATCH", dict(refresh_interval_hours=0))
        section.locator("summary").click()
        section.locator("[name=refresh_time]").fill("04:20")
        section.locator("[name=refresh_weekday]").select_option("2")
        with page.expect_navigation():
            section.locator("[type=submit]").click()
        assert calls[-1] == (
            "/api/v1/sources/1",
            "PATCH",
            dict(refresh_interval_hours=168, refresh_time="04:20", refresh_weekday=2),
        )
        page.locator('[data-fiztech-action="refresh"]').click()
        expect(page.locator("[data-series-status]").first).to_have_text("Серия 0 <pdf>")
        assert calls[-1][:2] == ("/api/v1/suppliers/ft/fiztech/refresh", "POST")
        section.locator("summary").click()
        section.locator("[data-series-refresh]").click()
        expect(section.locator("[data-series-status]")).to_have_text("В очереди")
        assert calls[-1][:2] == ("/api/v1/sources/1/refresh", "POST")
        assert not errors
    finally:
        page.close()


def test_fiztech_individual_series_from_prices(chromium):  # noqa: F811
    """Стандартный выбор источника допускает повтор одной серии и загрузку PDF."""
    body = web.templates.get_template("prices.html").render(
        operator=True,
        csrf="test",
        jobs=[],
        suppliers=[dict(id="ft", name="ФИЗТЕХ")],
        sources=[
            dict(id=i, name=name, supplier_id="ft", online=True, kind="xlsx")
            for i, name in enumerate(SERIES)
        ],
    )
    calls = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        assert url.hostname == "prices.test"
        path = url.path
        if path == "/prices":
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        if path.startswith("/static/"):
            return route.fulfill(path=web.WEB / path.lstrip("/"))
        assert req.headers["x-csrf-token"] == "test"
        calls.append((path, req.post_data_buffer))
        return route.fulfill(json=dict(id="new"))

    page = chromium.new_page()
    try:
        page.route("**/*", serve)
        page.goto("http://prices.test/prices")
        page.locator("[data-supplier]").select_option("ft")
        expect(page.locator("[data-source] option[data-owner]:enabled")).to_have_count(4)
        page.locator("[data-source]").select_option("2")
        with page.expect_navigation():
            page.locator("[data-download]").click()
        assert calls[-1][0] == "/api/v1/sources/2/refresh"
        page.locator("[data-supplier]").select_option("ft")
        page.locator("[data-source]").select_option("3")
        page.locator("[data-file]").set_input_files(
            dict(name="spares.pdf", mimeType="application/pdf", buffer=b"%PDF-1.6")
        )
        with page.expect_navigation():
            page.locator("[data-upload] [type=submit]").click()
        path, posted = calls[-1]
        assert path == "/api/v1/price-lists/upload"
        assert b'name="source_id"\r\n\r\n3' in posted and b'filename="spares.pdf"' in posted
    finally:
        page.close()
