# tests/test_fiztech_publication.py
"""Раздельная проверка четырёх ссылок и штатного HTTP-транспорта ФИЗТЕХ."""

from datetime import date
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from app.application.source_ports import SourceAccessError, SourceDownload, SourceFormatError
from app.application.supplier_connections import SupplierConnections
from app.infrastructure.sources import http
from app.infrastructure.sources.fiztech.publication import select_file, series_code

_BASE = "https://supplier.example/price/"
_HOSTS = {"supplier.example"}
_SOURCE = dict(
    url=_BASE,
    kind="xlsx",
    adapter="fiztech",
    code="fiztech-gauges",
    enabled=True,
    config={"allowed_hosts": list(_HOSTS), "fiztech_series": "gauges"},
)
_LINK = '<a href="../folder/Прайс-лист%20манометры АО «ПО Физтех».pdf?t=123&amp;token=1"><span>Скачать прайс-лист</span> Манометры ФТ</a>'
_PDF = Path("tests/fixtures/price.pdf")


def _pick(body: str, series="gauges", modified=None):
    return select_file(body.encode(), _BASE, f"fiztech-{series}", _HOSTS, modified)


def test_select_only_visible_exact_series_preserving_href():
    wrong = _LINK.replace("folder", "old")
    body = f"""
    <!-- {wrong} -->
    <div hidden>{wrong}</div><span class="d-none">{wrong}</span>
    <div aria-hidden="true">{wrong}</div><template>{wrong}</template>
    <div style="font-size:10pt; display: none !important">{wrong}</div>
    {wrong.replace("Манометры ФТ", "Термометры ФТ")}
    {wrong.replace("манометры", "термометры")}
    {_LINK}"""
    item = _pick(body)
    assert (
        unquote(item.url)
        == "https://supplier.example/folder/Прайс-лист манометры АО «ПО Физтех».pdf?t=123&token=1"
    )
    assert "%2520" not in item.url and "%CC%86" in item.url and item.day is None


@pytest.mark.parametrize(
    ("code", "label", "file"),
    [
        ("gauges", "Манометры", "манометры"),
        ("thermometers", "Термометры", "термометры"),
        ("equipment", "Дополнительное оборудование", "дополнительное оборудование"),
        ("spares", "ЗИП", "запасных частей"),
    ],
)
def test_series_contract(code, label, file):
    link = f'<a href="/Новые/Прайс-лист {file} АО &quot;ПО Физтех&quot;.pdf"><span>Скачать ПРАЙС‑ЛИСТ {label} ФТ</span></a>'
    assert _pick(link, code).url.endswith(".pdf")
    assert series_code({"config": {"fiztech_series": code}}) == f"fiztech-{code}"
    if code != "gauges":
        with pytest.raises(SourceFormatError):
            _pick(link, "gauges")


def test_multiple_candidates_require_date_not_query_timestamp():
    other = _LINK.replace("folder", "other").replace("t=123", "t=987654321")
    with pytest.raises(SourceFormatError, match="разные прайсы"):
        _pick(_LINK + other)
    by_http = _pick(_LINK + other, modified=lambda url: 100 if "/folder/" in url else 50)
    assert "/folder/" in by_http.url
    result = _pick("<div>от 10.02.2026" + _LINK + "</div><div>от 09.02.2026" + other + "</div>")
    assert "/folder/" in result.url and result.day == date(2026, 2, 10)


def _client(monkeypatch, settings, pages, download):
    def respond(request):
        assert request.url.host == "supplier.example"
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/price/":
            assert (
                "If-None-Match" not in request.headers
                and "If-Modified-Since" not in request.headers
            )
            return httpx.Response(200, text=next(pages), headers={"Content-Type": "text/html"})
        return download(request)

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    return http.SupplierHTTP(10, 5_000_000, settings=settings)


def test_resource_scoped_conditions_and_new_path(monkeypatch, settings, tmp_path):
    from app.infrastructure.sources.fiztech import parser

    original = _PDF.read_bytes()
    revisions = []

    def inspect(path, code, settings):
        assert path.read_bytes() == original and code == "fiztech-gauges"
        revisions.append(code)
        return "2026-10"

    monkeypatch.setattr(parser, "inspect_pdf", inspect)

    def download(request):
        if request.headers.get("If-None-Match"):
            assert request.headers["If-None-Match"] == '"v1"' and request.url.query.startswith(
                b"t=123"
            )
            return httpx.Response(304)
        return httpx.Response(
            200, headers={"etag": '"v1"', "content-type": "application/pdf"}, content=original
        )

    pages = iter([_LINK, _LINK, _LINK.replace("123", "456"), _LINK.replace("folder", "renamed")])
    client = _client(monkeypatch, settings, pages, download)
    path = tmp_path / "price.xlsx"
    first = client.download(_SOURCE, path, None)
    assert client.download(_SOURCE, path, first).not_modified
    path.unlink()
    changed = client.download(_SOURCE, path, first)
    assert "t=456" in changed.url and path.read_bytes() == original
    moved = client.download(_SOURCE, path, changed)
    assert "/renamed/" in moved.url and len(revisions) == 3


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404),
        httpx.Response(304),
        httpx.Response(200, text="<html>Прайс временно недоступен</html>"),
        httpx.Response(200, content=b"%PDF-1.6"),
        httpx.Response(200, content=b""),
        httpx.Response(200, content=_PDF.read_bytes(), headers={"Content-Type": "text/html"}),
        httpx.Response(200, content=_PDF.read_bytes(), headers={"Content-Type": "application/pdf"}),
        httpx.Response(302, headers={"location": "https://unknown.example/price.pdf"}),
        httpx.Response(302, headers={"location": "http://supplier.example/price.pdf"}),
    ],
)
def test_no_publication_on_invalid_response(monkeypatch, settings, tmp_path, response):
    client = _client(monkeypatch, settings, iter([_LINK]), lambda _: response)
    original = tmp_path / "accepted.pdf"
    original.write_bytes(b"accepted")
    with pytest.raises((SourceAccessError, SourceFormatError)):
        client.download(_SOURCE, original, SourceDownload(_BASE + "wrong.pdf", etag='"other"'))
    assert original.read_bytes() == b"accepted"


async def test_probe_uses_profile_with_no_code(monkeypatch, settings, tmp_path):
    from app.infrastructure.sources.fiztech import parser

    calls = []

    def inspect(path, code, settings):
        calls.append(code)
        return "2026-10"

    monkeypatch.setattr(parser, "inspect_pdf", inspect)
    client = _client(
        monkeypatch,
        settings,
        iter([_LINK]),
        lambda _: httpx.Response(200, content=_PDF.read_bytes()),
    )
    connections = SupplierConnections(None, client, None, tmp_path)
    source = connections.settings(_SOURCE, {})
    result = await connections.probe(source)
    assert result.ok and result.filename.endswith(".pdf") and calls == ["fiztech-gauges"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("code", "digest"),
    [
        ("gauges", "3d28a36ff81720408007632c73c34f2881d56ab1ee5ff40a68553fd50e216694"),
        ("thermometers", "d9c698e6a510b02be77902b4cc3f1959d8b69ac8d58331502fed674a8962fe4f"),
        ("equipment", "8afce1f5396f528ec8547c88a585c79153bed4381d7fddbac513186eb3312706"),
        ("spares", "dadd89654addbe61ec22dd3922a9ddd99cd030a11d2f731b6af5ee0f4639e7f0"),
    ],
)
def test_original_html_and_pdf(monkeypatch, settings, tmp_path, code, digest):
    root = Path(".tmp/temp/fiztech")
    page = root / "price.html"
    pdf = root / f"{code}.pdf"
    if not page.exists() or not pdf.exists() or sha256(pdf.read_bytes()).hexdigest() != digest:
        pytest.skip("Нужны локальные исходники ФИЗТЕХ контрольной редакции")

    def download(request):
        assert request.url.path.startswith("/service/")
        assert b"%2520" not in request.url.raw_path
        if code == "gauges":
            assert b"%CC%86" in request.url.raw_path
        return httpx.Response(
            200, headers={"content-type": "application/pdf"}, content=pdf.read_bytes()
        )

    source = {
        **_SOURCE,
        "code": f"fiztech-{code}",
        "config": {**_SOURCE["config"], "fiztech_series": code},
    }
    client = _client(monkeypatch, settings, iter([page.read_text(encoding="utf-8")]), download)
    target = tmp_path / "original.pdf"
    result = client.download(source, target, None)
    assert result.filename.endswith(".pdf") and sha256(target.read_bytes()).hexdigest() == digest
