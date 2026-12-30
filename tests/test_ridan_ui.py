# tests/test_ridan_ui.py
"""Карточка поставщика Ридан, история документов и ручные действия оператора."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from lxml import html
from playwright.sync_api import expect

from app.presentation import web
from tests.test_specification_browser import chromium  # noqa: F401

MASTER, OWNER, OTHER = uuid4(), uuid4(), uuid4()
URL = "https://ridan.ru/price-lists"
SERIES = [
    dict(
        key="scroll",
        vendor="ridan",
        title="Спиральные компрессоры",
        stamp="2026-11-01",
        status="accepted",
        count=555,
        sha256="a" * 64,
        url="https://ridan.ru/files/example.pdf",
    ),
    dict(key="mche", vendor="ridan", title="Микроканальные", stamp="2027-01-03", status="pending"),
    dict(
        key="cross_pl01",
        vendor="ridan",
        title="Справочник",
        stamp=None,
        status="partial",
        reason="Ошибка <формата>",
        url="https://ridan.ru.example.org/price-lists",
        count=5,
    ),
]


async def _render(operator=True, active=False, extra=False):
    now = datetime(2026, 12, 30, 8, 15, tzinfo=UTC)
    source = dict(
        id=MASTER,
        supplier_id=OWNER,
        name="Прайсы Ридан",
        adapter="ridan",
        code="ridan",
        parser="ridan",
        config=dict(parser="ridan", ridan_status=SERIES),
        kind="xlsx",
        url=URL,
        enabled=True,
        connection_ok=True,
        connection_http_status=200,
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="06:00",
        accepted_at=now,
        last_checked_at=now,
        next_refresh_at=datetime(2027, 1, 2, 3, tzinfo=UTC),
    )
    sources = [source]
    if extra:
        sources.append(
            dict(
                source,
                id=OTHER,
                name="Отдельный прайс",
                code="other",
                adapter="http",
                parser="xlsx",
                config={},
            )
        )
    owner = dict(id=OWNER, name="Ридан", files=[], agreement_count=0, offer_count=20, online=True)
    job = dict(
        id=uuid4(),
        source_id=MASTER,
        status="running" if active else "succeeded",
        created_at=now,
        kind="refresh",
        actor="scheduler",
        progress=dict(series=SERIES),
        error=None,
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
    assert f'value="{MASTER}"' not in prices
    if extra and operator:
        assert f'value="{OTHER}"' in prices
    history = (await web.prices(request, MASTER)).body.decode()
    catalog.job_list.assert_awaited_with(source_id=MASTER)
    return {"/suppliers": page, "/prices": history}


async def test_partial_and_permissions():
    pages = await _render()
    for page in pages.values():
        assert "Прайсы Ридан" in page and "Прайсы АДЛ" not in page
        assert "Частично обновлено" in page and "Ожидает вступления в силу" in page
        assert "Ошибка &lt;формата&gt;" in page and "связей 5" in page
        assert "https://ridan.ru/files/example.pdf" in page and "ridan.ru.example.org" not in page
    body = pages["/suppliers"]
    assert "02.01.2027 06:00" in body
    card = html.fromstring(body)
    assert card.xpath("//article//input[@name='price_url' and @readonly]/@value") == [URL]
    assert not card.xpath(
        "//article//textarea[@name='config'] | //article//input[@name='auth_required']"
    )
    assert not card.xpath("//article//span[contains(@class,'badge--succeeded')]")
    guest = (await _render(operator=False))["/suppliers"]
    assert "data-source-editor" not in guest and "&lt;формата&gt;" not in guest
    running = html.fromstring((await _render(active=True))["/suppliers"])
    assert running.xpath("//button[@data-refresh-supplier and @disabled]")
    assert running.xpath("//button[@data-ridan-check and @disabled]")
    other = html.fromstring((await _render(extra=True))["/suppliers"])
    assert len(other.xpath("//article//form[@data-source-editor]")) == 2
    assert len(other.xpath("//article//textarea[@name='config']")) == 1
    assert len(other.xpath("//article//input[@name='auth_required']")) == 1


@pytest.fixture(scope="module")
def pages():
    return asyncio.run(_render())


def test_independent_actions(pages, chromium):  # noqa: F811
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
        calls.append((url.path, url.query, req.method, req.post_data_json))
        if url.path.endswith("/check"):
            return route.fulfill(json=dict(ok=True, http_status=200, filename="Документов 17"))
        return route.fulfill(json=dict(id="new"))

    tab = chromium.new_page()
    endpoint = f"/api/v1/sources/{MASTER}"
    try:
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        tab.route("**/*", serve)
        tab.goto(f"http://prices.test/suppliers#ridan-{MASTER}")
        form = tab.locator("[data-source-editor]")
        expect(form).to_have_count(1)
        expect(form).to_be_visible()
        expect(form.locator("[name=refresh_weekday]")).to_have_value("5")
        expect(form.locator("[name=refresh_time]")).to_have_value("06:00")
        expect(form.get_by_text("История проверок")).to_have_attribute(
            "href", f"/prices?source_id={MASTER}"
        )
        form.get_by_text("Проверить подключение", exact=True).click()
        expect(form.locator("[data-connection-status]")).to_contain_text("Документов 17")
        expect(tab.locator("[data-supplier-connection-badge]")).to_have_text("Частично обновлено")
        assert calls == [("/api/v1/sources/check", "", "POST", dict(source_id=str(MASTER)))]
        form.locator("[name=refresh_time]").fill("08:00")
        with tab.expect_navigation():
            form.get_by_text("Сохранить расписание").click()
        assert calls[-1] == (
            endpoint,
            "",
            "PATCH",
            dict(refresh_weekday=5, refresh_interval_hours=168, refresh_time="08:00"),
        )
        form.get_by_text("Обновить прайс", exact=True).click()
        expect(tab).to_have_url(f"http://prices.test/prices?source_id={MASTER}")
        assert calls[-1][:3] == (endpoint + "/refresh", "", "POST")
        assert len(calls) == 3 and not errors
    finally:
        tab.close()
