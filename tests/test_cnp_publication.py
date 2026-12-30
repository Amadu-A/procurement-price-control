# tests/test_cnp_publication.py
"""Регрессии реестра CNP, изоляции двух серий и приёмки оригиналов."""

import json
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources import http
from app.infrastructure.sources.cnp.publication import BASE, RETAIL, SPARES, Client, discover

_TITLE = "Прайс насосы CNP 2026 Розница Российская Федерация и Республика Беларусь"
_KZ = "Прайс насосы CNP 2026 Розница Республика Казахстан"
_ZIP = "Прайс ЗИП  01.11.2026"
_XLSX = '<a class="card-link" download="1 ноября excel 2026" href="../a/Прайс 1 ноября 2026 (1).xlsx">34 МБ</a>'
_PDF = '<a href="/abc/price.pdf" class="extra card-link">Новый прайс 4 января PDF 2027</a>'
_PARTS = '<a href="spares.xlsx" class="card-link">ЗИП</a>'
_LAST = "Sun, 01 Nov 2026 10:05:00 GMT"


def _section(title, links):
    return (
        f'<section class="price__section foo"><h5 class="price__section-head title-32">'
        f"{title}</h5><div>{links}</div></section>"
    )


def test_regions_reordered_links_dates_and_missing_formats():
    ignored = _section(_KZ, _XLSX.replace("../a/", "kz/"))
    equipment = _section(_TITLE.upper().replace(" ", "&nbsp; "), _XLSX + _PDF)
    parts = _section(_ZIP, _PARTS)
    listing = discover(parts + ignored + equipment)
    assert listing == discover(_section(_TITLE, _PDF + _XLSX) + ignored + parts)
    assert set(listing) == {SPARES, RETAIL}
    assert listing[SPARES] == {"2026-11-01": {"xlsx": BASE + "spares.xlsx"}}
    actual = listing[RETAIL]
    assert set(actual) == {"2026-11-01", "2027-01-04"}
    assert actual["2027-01-04"] == {"pdf": "https://www.cnprussia.ru/abc/price.pdf"}
    url = actual["2026-11-01"]["xlsx"]
    assert url.isascii() and "%20" in url
    assert unquote(url) == "https://www.cnprussia.ru/a/Прайс 1 ноября 2026 (1).xlsx"
    assert set(discover(equipment)) == {RETAIL}
    assert discover(_section(_TITLE, _PDF.replace("4 января PDF 2027", "4.1.2027"))) == {
        RETAIL: {"2027-01-04": actual["2027-01-04"]}
    }


@pytest.mark.parametrize(
    "links",
    [
        _XLSX.replace("1 ноября excel", "2 ноября excel"),
        _XLSX.replace("../a/", "http://www.cnprussia.ru/"),
        _XLSX.replace("../a/", "https://user@www.cnprussia.ru/"),
        _XLSX.replace("../a/", "https://www.cnprussia.ru.invalid/"),
        _XLSX.replace("excel", "PDF"),
        _PDF + _PDF.replace("price.pdf", "changed.pdf"),
        _PDF.replace("4 января PDF 2027", "31.02.2027"),
    ],
)
def test_bad_publication_does_not_suppress_spares(links):
    errors = {}
    assert discover(_section(_TITLE, links) + _section(_ZIP, _PARTS), errors) == discover(
        _section(_ZIP, _PARTS)
    )
    assert set(errors) == {RETAIL}
    with pytest.raises(SourceFormatError):
        discover(_section(_TITLE, links))


def _client(monkeypatch, settings, directory, reply, robots=404):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(robots, text="User-agent: *\nDisallow: /blocked/\n")
        return reply(request)

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    return Client(settings, directory), calls


def test_one_page_cached_robots_strong_etag_and_same_day_replacement(
    monkeypatch, settings, tmp_path, xlsx
):
    data = xlsx([["Прайс", 9]])
    updated = xlsx([["Прайс", 10]])
    serial = iter([200, 304, 200])

    def respond(request):
        if request.url.path == "/price/":
            return httpx.Response(200, text=_section(_ZIP, _PARTS))
        status = next(serial)
        conditional = request.headers.get("If-None-Match")
        if conditional:
            assert conditional == '"a1"' and request.headers["If-Modified-Since"] == _LAST
        if status == 304:
            assert conditional
            return httpx.Response(status)
        return httpx.Response(
            200,
            headers={"etag": '"a2"' if conditional else '"a1"', "last-modified": _LAST},
            content=updated if conditional else data,
        )

    client, calls = _client(monkeypatch, settings, tmp_path, respond)
    url = client.discover()[SPARES]["2026-11-01"]["xlsx"]
    before = client.fetch(url, "xlsx", None)
    assert before["sha256"] == sha256(data).hexdigest()
    assert before["filename"] == "spares.xlsx" and before["size"] == len(data)
    assert client.fetch(url, "xlsx", before) == before
    after = client.fetch(url, "xlsx", before)
    assert json.loads(json.dumps(after)) == after
    assert after["sha256"] == sha256(updated).hexdigest()
    assert sorted(p.read_bytes() for p in tmp_path.iterdir()) == sorted([data, updated])
    assert calls == ["/robots.txt", "/price/", *(["/price/spares.xlsx"] * 3)]


@pytest.mark.parametrize("changed", ["corrupt", "lost", "no_etag", "weak", "different", "partial"])
def test_untrusted_or_missing_validator_downloads_original(
    monkeypatch, settings, tmp_path, xlsx, changed
):
    data = xlsx([["Насос", 10]])

    def respond(request):
        assert "if-none-match" not in request.headers and "if-modified-since" not in request.headers
        return httpx.Response(200, headers={"ETag": '"a1"', "Last-Modified": _LAST}, content=data)

    client, _ = _client(monkeypatch, settings, tmp_path, respond)
    url = BASE + "spares.xlsx"
    meta = client.fetch(url, "xlsx")
    path = tmp_path / (meta["sha256"] + ".xlsx")
    if changed == "corrupt":
        path.write_bytes(b"!" * len(data))
    elif changed == "lost":
        path.unlink()
    elif changed == "no_etag":
        meta["etag"] = None
    elif changed == "weak":
        meta["etag"] = 'W/"a1"'
    elif changed == "different":
        meta["url"] = BASE + "old.xlsx"
    else:
        meta.pop("received_at")
    assert client.fetch(url, "xlsx", meta)["size"] == len(data)
    assert path.read_bytes() == data


def test_304_does_not_confirm_file_lost_during_request(monkeypatch, settings, tmp_path, xlsx):
    data = xlsx([["Прайс", 10]])
    path = tmp_path / (sha256(data).hexdigest() + ".xlsx")

    def respond(request):
        if "if-none-match" in request.headers:
            path.unlink()
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": '"new"'}, content=data)

    client, _ = _client(monkeypatch, settings, tmp_path, respond)
    previous = client.fetch(BASE + "file.xlsx", "xlsx")
    with pytest.raises(SourceFormatError, match="304"):
        client.fetch(BASE + "file.xlsx", "xlsx", previous)


@pytest.mark.parametrize(
    "target", ["https://offsite.test/", "http://www.cnprussia.ru/", "/blocked/f.xlsx"]
)
def test_stops_forbidden_redirect_before_remote_request(monkeypatch, settings, tmp_path, target):
    client, calls = _client(
        monkeypatch,
        settings,
        tmp_path,
        lambda _: httpx.Response(302, headers={"location": target}),
        robots=200,
    )
    with pytest.raises(SourceAccessError):
        client.fetch(BASE + "spares.xlsx", "xlsx")
    assert calls == ["/robots.txt", "/price/spares.xlsx"]


def test_format_crc_size_timeout_and_atomicity(monkeypatch, settings, tmp_path, xlsx):
    good = xlsx([["Товар"]])
    corrupt = bytearray(good)
    corrupt[58] ^= 1
    pdf = Path("tests/fixtures/price.pdf").read_bytes()
    path = tmp_path / "accepted.xlsx"
    path.write_bytes(good)
    for fmt, response in [
        ("xlsx", httpx.Response(200, content=bytes(corrupt))),
        ("xlsx", httpx.Response(200, content=good[:-64])),
        ("xlsx", httpx.Response(200, text="<html/>")),
        ("xlsx", httpx.Response(200, content=good, headers={"content-type": "text/html"})),
        ("xlsx", httpx.Response(200, content=good, headers={"content-length": "1234567890"})),
        ("xlsx", httpx.Response(200, content=good, headers={"content-length": str(len(good) + 1)})),
        ("xlsx", httpx.Response(304)),
        ("pdf", httpx.Response(200, content=pdf[:-12])),
        ("pdf", httpx.Response(200, content=good)),
    ]:
        client, _ = _client(monkeypatch, settings, tmp_path, lambda _, response=response: response)
        with pytest.raises((SourceAccessError, SourceFormatError)):
            client.fetch(BASE + "file." + fmt, fmt)
        assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == good

    def timeout(_):
        raise httpx.ReadTimeout("не для журнала")

    client, _ = _client(monkeypatch, settings, tmp_path, timeout)
    with pytest.raises(SourceAccessError, match="Истекло время"):
        client.fetch(BASE + "file.pdf", "pdf")
    client, _ = _client(monkeypatch, settings, tmp_path, lambda _: httpx.Response(200, content=pdf))
    assert client.fetch(BASE + "file.pdf", "pdf")["sha256"] == sha256(pdf).hexdigest()
