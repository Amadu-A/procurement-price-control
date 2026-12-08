# tests/test_publications.py
"""Выбор свежего документа, загрузка разных форматов и динамическая публикация."""

import os
import shutil
from pathlib import Path

import httpx
import pytest
from openpyxl import Workbook

from app.application.source_ports import (
    BrowserUnavailable,
    SourceAccessError,
    SourceDownload,
    SourceFormatError,
)
from app.composition.container import Container
from app.infrastructure.sources import http
from app.infrastructure.sources.browser import BrowserPublication

BASE = "https://supplier.example"
SOURCE = dict(
    url=BASE + "/prices",
    kind="xlsx",
    adapter="generic",
    config={"allowed_hosts": ["supplier.example"]},
)
FIXTURES = Path("tests/fixtures")


def test_catalog_with_merged_variant_names_and_section_headers(tmp_path, settings):
    book = Workbook()
    sheet = book.active
    for row in [
        ["Трубы"],
        ["Полимерные"],
        [None, "Артикул", "Наименование", "Размер/количество", "Цена за единицу"],
        [None, "VT.01", "Труба", "15 мм", 90],
        [None, "VT.01", None, "20 мм", 110],
        [None, None, None, None, None],
        ["Фитинги"],
        [None, "Артикул", "Наименование", "Размер/количество", "Цена за единицу"],
        [None, "VT.02", "Фитинг", "15 мм", "цена по запросу"],
    ]:
        sheet.append(row)
    for area in ("A1:E1", "A2:E2", "C4:C6", "A7:E7"):
        sheet.merge_cells(area)
    path = tmp_path / "catalog.xlsx"
    book.save(path)
    book.close()
    result = Container(settings).import_price.parse(path, SOURCE, lambda *_: None)
    assert result.counts["unique_items"] == 3
    rows = result.rows
    assert rows[0]["source_key"] != rows[1]["source_key"]
    assert rows[1]["values"]["name"] == "Труба" and rows[1]["values"]["listed_price"] == "110"
    assert rows[1]["values"]["category_path"] == ["Трубы", "Полимерные"]
    assert rows[2]["values"]["category_path"] == ["Трубы", "Фитинги"]
    assert rows[2]["values"]["price_flags"]["listed_price"] == "on_request"


def mock_site(monkeypatch, handler):
    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(handler))


def test_publication_revisited_on_each_refresh(tmp_path, monkeypatch, xlsx):
    newest = 3
    transfers = []
    book = xlsx([["SKU", "Product Name", "Price"], ["001", "Valve", 30]])

    def respond(request):
        url = request.url.path
        if url == "/robots.txt":
            return httpx.Response(404)
        if url == "/prices":
            assert "If-None-Match" not in request.headers
            nav = '<nav><a href="/prices">Прайс</a></nav>'
            files = "".join(
                f'<div>Прайс-лист от {day} декабря 2026 года<br><a href="/sheet-{day}.xlsx" download>скачать</a></div>'
                for day in (newest, 1)
            )
            return httpx.Response(
                200,
                text=nav
                + files
                + '<div>Каталог PDF <a download href="/catalog.pdf">скачать</a></div>',
            )
        assert url == f"/sheet-{newest}.xlsx"
        transfers.append((url, request.headers.get("If-None-Match")))
        if request.headers.get("If-None-Match"):
            return httpx.Response(304)
        return httpx.Response(200, content=book, headers={"ETag": '"v1"'})

    mock_site(monkeypatch, respond)
    client = http.SupplierHTTP(5, 1_000_000)
    path = tmp_path / "price.xlsx"
    first = client.download(SOURCE, path, None)
    assert client.download(SOURCE, path, first).not_modified
    newest = 8
    result = client.download(SOURCE, path, first)
    assert result.url.endswith("/sheet-8.xlsx") and not result.not_modified
    assert transfers == [
        ("/sheet-3.xlsx", None),
        ("/sheet-3.xlsx", '"v1"'),
        ("/sheet-8.xlsx", None),
    ]


def test_follow_sections_compare_files_using_server_dates(tmp_path, monkeypatch):
    transfers = []

    def respond(request):
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(404)
        if path == "/prices":
            return httpx.Response(
                200, text='<a href="/archive">Прайсы прошлых лет</a><a href="/docs">Документы</a>'
            )
        if path in ("/archive", "/docs"):
            return httpx.Response(200, text=f'<a download href="{path}.csv">Прайс</a>')
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Last-Modified": f"{'Tue, 08' if path == '/docs.csv' else 'Mon, 07'} Dec 2026 12:00:00 GMT"
                },
            )
        transfers.append(path)
        return httpx.Response(
            200,
            content=b"SKU,Product Name,Price\n0001,X,12\n",
            headers={"Content-Disposition": 'attachment; filename="new.csv"'},
        )

    mock_site(monkeypatch, respond)
    result = http.SupplierHTTP(5, 20000).download(SOURCE, tmp_path / "file", None)
    assert result.filename == "new.csv" and transfers == ["/docs.csv"]


def test_nested_current_full_series_beats_partial_and_other_series(tmp_path, monkeypatch):
    pages = {
        "/prices": """<div>Полный оптовый прайс 01.12.2026 <a href='/old.csv'>Скачать</a></div>
            <a href='/editions'>Оптовые прайс-листы</a>
            <a href='/retail'>Розничные прайсы</a>
            <a href='/promo'>Акционные прайсы</a>""",
        "/editions": """<a href='/prices'>Прайсы</a>
            <div>Полный прайс от 05.12.2026 <a href='/current.csv'>Скачать</a></div>
            <div>Прайс новинок 08.12.2026 <a href='/partial.csv'>Скачать</a></div>""",
    }

    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path in pages:
            return httpx.Response(200, text=pages[req.url.path])
        assert req.url.path == "/current.csv"
        return httpx.Response(200, content=b"Product Name,Price\nPipe,15\n")

    mock_site(monkeypatch, respond)
    source = {**SOURCE, "name": "Оптовый прайс", "full_catalog": True}
    result = http.SupplierHTTP(5, 20000).download(source, tmp_path / "file", None)
    assert result.filename == "current.csv" and result.published_on.isoformat() == "2026-12-05"
    pages["/prices"] = "<div>Частичный прайс от 08.12.2026 <a href='/partial.csv'>Скачать</a></div>"
    with pytest.raises(SourceFormatError, match="не найдена"):
        http.SupplierHTTP(5, 20000).download(source, tmp_path / "file", None)


def test_robots_exception_scoped_by_source_host_and_redirect(tmp_path, monkeypatch, caplog):
    csv = b"Product Name,Price\nValve,1\n"
    redirects = []
    blocked = False
    visited = []

    def respond(req):
        visited.append((req.url.host, req.url.path))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /files/\n")
        if req.url.path == "/prices":
            return httpx.Response(200, text='<a href="/files/data.csv">Прайс</a>')
        if redirects:
            return httpx.Response(302, headers={"Location": redirects[0]})
        return httpx.Response(403 if blocked else 200, content=csv)

    mock_site(monkeypatch, respond)
    client = http.SupplierHTTP(5, 20000)
    path = tmp_path / "file"
    with pytest.raises(SourceAccessError, match="robots.txt"):
        client.download(SOURCE, path, None)
    exempt = {
        **SOURCE,
        "id": "test-source",
        "config": {
            "allowed_hosts": ["supplier.example", "cdn.example"],
            "respect_robots_txt": False,
            "robots_exempt_hosts": ["supplier.example", "unlisted.example"],
        },
    }
    visited.clear()
    assert client.download(exempt, path, None).filename == "data.csv"
    assert all(p != "/robots.txt" for _, p in visited)
    assert "test-source" in caplog.text and "supplier.example" in caplog.text
    blocked = True
    with pytest.raises(SourceAccessError, match="403"):
        client.download(exempt, path, None)
    redirects.append("https://cdn.example/files/data.csv")
    with pytest.raises(SourceAccessError, match="robots.txt"):
        client.download(exempt, path, None)
    assert ("cdn.example", "/robots.txt") in visited and (
        "cdn.example",
        "/files/data.csv",
    ) not in visited
    redirects[0] = "https://unlisted.example/files/data.csv"
    with pytest.raises(SourceAccessError, match="не разрешён"):
        client.download(exempt, path, None)
    assert all(host != "unlisted.example" for host, _ in visited)
    with pytest.raises(SourceAccessError, match="robots.txt"):
        client.download(SOURCE, path, None)


def test_static_and_direct_http_survive_unavailable_chromium(tmp_path, monkeypatch):
    body = "<main id='app'><a href='/ordinary.csv'>Прайс</a></main><script src='/app.js'></script>"

    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/prices":
            return httpx.Response(200, text=body)
        assert req.url.path == "/ordinary.csv"
        return httpx.Response(200, content=b"Product Name,Price\nValve,12\n")

    def unavailable(_timeout):
        raise httpx.ConnectError("grid unavailable")

    mock_site(monkeypatch, respond)
    browser = BrowserPublication("http://grid.invalid")
    monkeypatch.setattr(browser, "browser", unavailable)
    client = http.SupplierHTTP(5, 20000, renderer=browser)
    for url in (SOURCE["url"], BASE + "/ordinary.csv"):
        assert (
            client.download({**SOURCE, "url": url}, tmp_path / "file", None).filename
            == "ordinary.csv"
        )
    body = """<div>Прайс 01.12.2026 <a href='/old.csv'>Скачать</a></div>
        <div>Прайс 08.12.2026 <button onclick='getLatest()'>Скачать</button></div>"""
    with pytest.raises(BrowserUnavailable, match="Chromium"):
        client.download(SOURCE, tmp_path / "file", None)
    body = """<a href='/old.csv'>Архивный прайс</a>
        <script>fetch('/prices/current').then(r => r.text()).then(s => document.body.innerHTML = s)</script>"""
    with pytest.raises(BrowserUnavailable, match="Chromium"):
        client.download(SOURCE, tmp_path / "file", None)


def test_newer_section_requires_access_even_when_an_archive_is_public(tmp_path, monkeypatch):
    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/prices":
            return httpx.Response(
                200,
                text="<a href='/old.csv'>Прайс 01.12.2026</a><a href='/current'>Действующие прайсы</a>",
            )
        assert req.url.path == "/current"
        return httpx.Response(200, text='<form><input type="password"></form>')

    mock_site(monkeypatch, respond)
    with pytest.raises(SourceAccessError, match="авторизация"):
        http.SupplierHTTP(5, 20000).download(SOURCE, tmp_path / "file", None)


def test_opaque_section_file_must_match_configured_series(tmp_path, monkeypatch):
    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/prices":
            return httpx.Response(200, text="<a href='/documents'>Документы</a>")
        assert req.url.path == "/documents"
        return httpx.Response(
            200,
            content=b"Product Name,Price\nOther,10\n",
            headers={"Content-Disposition": 'attachment; filename="unrelated.csv"'},
        )

    mock_site(monkeypatch, respond)
    source = {**SOURCE, "config": {**SOURCE["config"], "link_text": "Оптовый прайс"}}
    with pytest.raises(SourceFormatError, match="не найдена"):
        http.SupplierHTTP(5, 20000).download(source, tmp_path / "file", None)


@pytest.mark.parametrize("extension", ["xls", "csv", "pdf", "scan"])
def test_real_format_returns_same_keys_prices_and_source_bytes(extension, tmp_path, settings):
    if extension == "scan" and not shutil.which("tesseract"):
        pytest.skip("Нужен Tesseract с rus+eng, включён в образ проекта")
    if extension == "csv":
        original = (
            'SKU;Product Name;Price\r\n0017;"Кран; ABC";120,50\r\n0018;Труба;35,25\r\n'.encode(
                "cp1251"
            )
        )
    else:
        original = (
            FIXTURES / ("price-scan.pdf" if extension == "scan" else "price." + extension)
        ).read_bytes()
    target = tmp_path / "staged.xlsx"
    target.write_bytes(original)
    parsed = Container(settings).import_price.parse(target, SOURCE, lambda *_: None)
    assert parsed.counts["file_format"] == ("pdf" if extension == "scan" else extension)
    assert [
        (item["source_key"], float(item["values"]["listed_price"])) for item in parsed.rows
    ] == [("0017", 120.50), ("0018", 35.25)]
    assert target.read_bytes() == original


@pytest.mark.parametrize("extension", ["xls", "pdf", "csv"])
def test_opaque_link_returns_named_original(extension, tmp_path, monkeypatch):
    content = (
        (FIXTURES / ("price." + extension)).read_bytes()
        if extension != "csv"
        else b"Product Name,Price\nValve,1\n"
    )

    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/prices":
            return httpx.Response(
                200, text='<div>Оптовый прайс <a href="/download">Скачать</a></div>'
            )
        return httpx.Response(
            200, content=content, headers={"Content-Type": "application/octet-stream"}
        )

    mock_site(monkeypatch, respond)
    path = tmp_path / "price"
    result = http.SupplierHTTP(5, 100000).download(SOURCE, path, None)
    assert path.read_bytes() == content and result.filename.endswith("." + extension)


def test_pdf_limit_rejected(tmp_path, monkeypatch):
    mock_site(
        monkeypatch,
        lambda req: (
            httpx.Response(404)
            if req.url.path == "/robots.txt"
            else httpx.Response(200, content=(FIXTURES / "price.pdf").read_bytes())
        ),
    )
    with pytest.raises(SourceFormatError, match="страниц"):
        http.SupplierHTTP(5, 100000, pdf_pages=1).download(SOURCE, tmp_path / "bad", None)
    assert not (tmp_path / "bad").exists()


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_GRID_URL"), reason="Нужен изолированный Selenium Chromium"
)
def test_newer_browser_generated_file_beats_static_archive(tmp_path, monkeypatch):
    body = """<meta charset="utf-8"><div>Прайс от 01.12.2026 <a href="/old.csv">Скачать</a></div>
    <div data-price-list>Прайс от 8 декабря 2026 года <button id="export">Скачать</button></div>
    <script>document.querySelector('#export').onclick=()=>{
        const doc = new Blob(['Product Name,Price\\nValve,81\\n'],{type:'text/csv'});
        const a=document.createElement('a'); a.href=URL.createObjectURL(doc); a.download='latest.csv';
        a.click(); URL.revokeObjectURL(a.href);
    }</script>"""

    def respond(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert req.url.path == "/prices"
        return httpx.Response(200, text=body)

    mock_site(monkeypatch, respond)
    client = http.SupplierHTTP(
        15, 100000, renderer=BrowserPublication(os.environ["PPC_TEST_GRID_URL"])
    )
    target = tmp_path / "file"
    result = client.download(SOURCE, target, None)
    assert result.url == SOURCE["url"] and result.filename == "latest.csv"
    assert result.published_on.isoformat() == "2026-12-08" and target.read_bytes().endswith(
        b",81\n"
    )


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_GRID_URL"), reason="Нужен изолированный Selenium Chromium"
)
def test_render_click_and_select_newest_in_real_chromium(tmp_path, monkeypatch):
    files = []

    def respond(req):
        assert req.url.host == "supplier.example"
        if req.url.path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nDisallow: /publications\nDisallow: /files/\n"
            )
        if req.url.path == "/prices":
            return httpx.Response(
                200,
                text='<meta charset="utf-8"><div id="listing"></div><script src="/build.js"></script>',
            )
        if req.url.path == "/build.js":
            js = """fetch('/publications').then(r=>r.json()).then(days=>{for(const day of days){
                const row=document.createElement('div'),button=document.createElement('button');
                row.textContent='Прайс от '+day+' декабря 2026 года '; button.textContent='Скачать';
                button.onclick=()=>location.assign('/files/'+day+'.csv');row.append(button);document.body.append(row);
            }}); fetch('http://other.invalid/private').catch(()=>{});"""
            return httpx.Response(200, text=js, headers={"content-type": "application/javascript"})
        if req.url.path == "/publications":
            return httpx.Response(200, json=[1, 8, 3])
        files.append(req.url.path)
        return httpx.Response(200, content=b"Product Name,Price\nValve,2\n")

    mock_site(monkeypatch, respond)
    client = http.SupplierHTTP(
        15, 100000, renderer=BrowserPublication(os.environ["PPC_TEST_GRID_URL"])
    )
    with pytest.raises(SourceFormatError, match="не найдена"):
        client.download(SOURCE, tmp_path / "file", None)
    assert files == []
    source = {
        **SOURCE,
        "config": {
            **SOURCE["config"],
            "respect_robots_txt": False,
            "robots_exempt_hosts": ["supplier.example"],
        },
    }
    result = client.download(
        source, tmp_path / "file", SourceDownload(BASE + "/files/1.csv", '"old"')
    )
    assert result.url == BASE + "/files/8.csv" and files == ["/files/8.csv"]
