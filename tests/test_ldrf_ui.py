# tests/test_ldrf_ui.py
"""Подключение ЛД через общую форму без предварительных обращений к поставщику."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile
from lxml import html
from playwright.sync_api import expect

from app.application.source_ports import SourceAccessError
from app.application.specification_refresh import channel
from app.application.supplier_connections import ConnectionSettingsError, SupplierConnections
from app.composition.container import SourceDownloader
from app.domain.ldrf import URL
from app.infrastructure.sources.http import DownloadSession, SupplierHTTP
from app.presentation import catalog_api, web
from app.presentation.schemas import ConnectionCheck, SourceCreate, SourceSettings
from tests.test_specification_browser import chromium  # noqa: F401

SOURCE = {
    "name": "Прайс и остатки ЛД",
    "id": uuid4(),
    "supplier_id": uuid4(),
    "revision": 1,
    "kind": "xlsx",
    "code": "ldrf_products",
    "adapter": "ldrf",
    "url": URL,
    "auth_required": False,
    "full_catalog": True,
    "enabled": True,
    "config": {"parser": "ldrf", "schedule_timezone": "Europe/Moscow"},
    "refresh_interval_hours": 168,
    "refresh_weekday": 5,
    "refresh_time": "03:00",
    "next_refresh_at": datetime(2027, 1, 2, tzinfo=UTC),
}


async def test_source_has_no_probe_credentials_or_generic_upload(tmp_path, settings):
    source = SOURCE.copy()
    download = Mock()
    catalog = SimpleNamespace(get_source=AsyncMock(return_value=source))
    connections = SupplierConnections(catalog, download, None, tmp_path)
    calendar = {"refresh_interval_hours": 0}
    assert (await connections.prepare(source, calendar, check=True)).values == calendar
    for fields in ({"url": None}, {"config": {}}, {"enabled": False}, {"auth_required": True}):
        with pytest.raises(ConnectionSettingsError, match="расписание"):
            await connections.prepare(source, fields, check=True)
    for ident, changes in [(source["id"], {}), (None, {"url": URL})]:
        with pytest.raises(ConnectionSettingsError, match="ТД ЛД"):
            await connections.check(ident, changes)
    download.download.assert_not_called()
    container = SimpleNamespace(
        settings=settings,
        catalog=catalog,
        connections=connections,
        vi=Mock(),
        storage=SimpleNamespace(staging=lambda ident: tmp_path / str(ident)),
        jobs=SimpleNamespace(enqueue=AsyncMock()),
    )
    request = SimpleNamespace(
        session=dict(operator=True, csrf="test"),
        method="POST",
        headers={"X-CSRF-Token": "test"},
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
    )
    with pytest.raises(HTTPException) as error:
        await catalog_api.upload(
            request, source["id"], UploadFile(BytesIO(b"example"), filename="example.xlsx")
        )
    assert error.value.status_code == 422 and not list(tmp_path.iterdir())
    with pytest.raises(HTTPException) as unavailable:
        await catalog_api.find_vi_products(request, source["id"], search="123")
    assert unavailable.value.status_code == 409
    with pytest.raises(ConnectionSettingsError):
        await catalog_api.check_connection(request, ConnectionCheck(source_id=source["id"]))
    with pytest.raises(ConnectionSettingsError):
        await catalog_api.patch_source(
            request, source["id"], SourceSettings(url="https://other.invalid"), True
        )
    with pytest.raises(ConnectionSettingsError):
        await catalog_api.create_source(
            request, source["supplier_id"], SourceCreate(url=URL, enabled=True), True
        )
    assert (
        channel(
            dict(
                source_adapter="ldrf", source_kind="xlsx", source_id=source["id"], can_refresh=True
            ),
            {},
        )
        is None
    )
    container.jobs.enqueue.assert_not_awaited()
    container.vi.search.assert_not_called()
    download.download.assert_not_called()


@pytest.mark.parametrize(
    "target", [URL, "https://лд.рф/", "https://WWW.ЛД.РФ:443/api/v1/external/stocks/import"]
)
async def test_generic_probe_and_redirect_cannot_reach_ldrf(tmp_path, target):
    download = Mock()
    generic = dict(
        adapter="generic",
        kind="xlsx",
        url=target,
        config={"allowed_hosts": [urlsplit(target).hostname]},
    )
    connections = SupplierConnections(None, download, None, tmp_path)
    with pytest.raises(ConnectionSettingsError, match="ТД ЛД"):
        await connections.probe(generic)
    download.download.assert_not_called()
    session = DownloadSession(
        {**generic, "url": "https://other.invalid/"}, None, 10, Mock(), Mock()
    )
    with pytest.raises(SourceAccessError, match="ТД ЛД"), session.response(target):
        pytest.fail("Запрос к ЛД через обычную загрузку не допускается")
    session.public.stream.assert_not_called()
    session.private.stream.assert_not_called()
    with pytest.raises(SourceAccessError, match="ТД ЛД"):
        SupplierHTTP(5, 1024).download({**SOURCE, "url": "https://other.invalid/"}, tmp_path, None)
    downloader = SourceDownloader(Mock(), Mock())
    with pytest.raises(SourceAccessError, match="ТД ЛД"):
        downloader.download(generic, tmp_path, None)
    with pytest.raises(SourceAccessError, match="ТД ЛД"):
        downloader.download({**SOURCE, "kind": "openapi"}, tmp_path, None)
    downloader.vi.download.assert_not_called()
    downloader.websites.download.assert_not_called()


async def _render(*, operator=True, job=None, **changes):
    source = dict(SOURCE, parser="ldrf", **changes)
    owner = dict(
        id=source["supplier_id"],
        name="ООО «ТД „ЛД“»",
        inn="7447276227",
        kpp="744901001",
        files=[],
        agreement_count=0,
        offer_count=20,
    )
    catalog = SimpleNamespace(
        source_list=AsyncMock(return_value=[source]),
        supplier_list=AsyncMock(return_value=[owner]),
        latest_source_jobs=AsyncMock(
            return_value=[dict(job, source_id=source["id"])] if job else []
        ),
        supplier_choices=AsyncMock(return_value=[owner]),
        source_choices=AsyncMock(return_value=[source]),
        job_list=AsyncMock(return_value=[]),
    )
    container = SimpleNamespace(
        catalog=catalog, settings=SimpleNamespace(supplier_timezone="Europe/Vilnius")
    )
    request = SimpleNamespace(
        session=dict(operator=operator, csrf="test"),
        app=SimpleNamespace(state=SimpleNamespace(container=container)),
        url=SimpleNamespace(path="/suppliers"),
    )
    page = (await web.suppliers(request, "")).body.decode()
    request.url.path = "/prices"
    prices = (await web.prices(request)).body.decode()
    assert str(source["supplier_id"]) not in prices and str(source["id"]) not in prices
    history = (await web.prices(request, source["id"])).body.decode()
    catalog.job_list.assert_awaited_with(source_id=source["id"])
    assert "data-upload" not in history
    return {"/suppliers": page, "/prices": history}


async def test_http_success_does_not_replace_last_price_on_failed_import():
    moment = datetime(2026, 12, 28, 12, 20, tzinfo=UTC)
    pages = await _render(
        accepted_at=moment,
        connection_http_status=200,
        connection_checked_at=moment,
        connection_ok=True,
        job=dict(id=uuid4(), status="failed", error="Приёмка отклонена", progress={}),
    )
    body = pages["/suppliers"]
    assert "HTTP 200" in body and "Ошибка обновления" in body and "Приёмка отклонена" in body
    assert "28.12.2026 15:20" in body and "02.01.2027 03:00" in body
    page = html.fromstring(body)
    assert page.xpath("//article//input[@name='price_url' and @readonly]/@value") == [URL]
    assert page.xpath("//article//input[@name='kpp' and @readonly]")
    assert not page.xpath(
        "//article//textarea[@name='config'] | //article//input[@name='auth_required']"
    )
    guest = (await _render(operator=False))["/suppliers"]
    assert URL not in guest and "data-source-editor" not in guest
    active = (await _render(job=dict(id=uuid4(), status="running", progress={})))["/suppliers"]
    assert html.fromstring(active).xpath("//button[@data-refresh-supplier and @disabled]")


@pytest.fixture(scope="module")
def pages():
    return asyncio.run(_render())


def test_calendar_and_manual_refresh_without_probe(pages, chromium):  # noqa: F811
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
        return route.fulfill(json=dict(id="new"))

    tab = chromium.new_page()
    ident = str(SOURCE["id"])
    endpoint = "/api/v1/sources/" + ident
    try:
        tab.on("pageerror", lambda exc: errors.append(str(exc)))
        tab.route("**/*", serve)
        tab.goto("http://prices.test/suppliers#ldrf-" + ident)
        form = tab.locator("[data-source-editor]")
        expect(form).to_be_visible()
        expect(form.locator("[data-connection-status]")).to_contain_text("Не проверено")
        expect(form.locator("[data-check-connection]")).to_have_count(0)
        expect(form.locator("[name=refresh_weekday]")).to_have_value("5")
        expect(form.locator("[name=refresh_time]")).to_have_value("03:00")
        expect(form.get_by_text("История проверок")).to_have_attribute(
            "href", "/prices?source_id=" + ident
        )
        form.locator("[name=refresh_interval_hours]").select_option("0")
        with tab.expect_navigation():
            form.get_by_text("Сохранить расписание").click()
        assert calls == [(endpoint, "", "PATCH", {"refresh_interval_hours": 0})]
        form.get_by_text("Обновить прайс").click()
        expect(tab).to_have_url("http://prices.test/prices?source_id=" + ident)
        assert calls[-1][:3] == (endpoint + "/refresh", "", "POST")
        assert len(calls) == 2 and not errors
    finally:
        tab.close()
