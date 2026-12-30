# tests/test_ridan_publication.py
"""Сетевой контракт Ридан, обновление байтов по старой ссылке и защита архива."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import httpx
import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources.ridan import publication

PAGE = """
<a href="https://other.invalid/outside.pdf">Не документ</a>
<div id="PRICE-GROUP-ID-1"><h4>Тепловая <span>автоматика</span></h4>
<a href="/a.XLSX?download=1#hash"><b>Насосное</b><span>оборудование</span>, от 19.05.2026 (xls)</a>
<a href="/a.XLSX?download=1">ещё раз</a>
<a href="files/b.zip">Прайс-лист «Ридан» с 14.09.2026 (ZIP)</a>
<a href="/thermal.PDF">Прайс-лист «Ридан» с 14.09.2026</a>
<a href="/unknown.pdf">Прайс-лист «Ридан» другая серия</a></div>
<div id="price-group-id-3"><h4>Тёплый пол и снеготаяние</h4>
<a href="/floor.pdf">ПРАЙС-ЛИСТ RIDAN с 15.12.2026 (pdf)</a></div>
<div id="price-group-id-9"><h2>Новый раздел</h2><a href="/news.xls">Новый прайс</a></div>
"""


def test_discovery_uses_heading_and_label():
    result = publication.discover(PAGE)
    assert [r["key"] for r in result] == [
        "pumps",
        "thermal_zip",
        "thermal_pdf",
        "unknown",
        "floor_heat",
        "unknown",
    ]
    assert result[0]["url"] == "https://ridan.ru/a.XLSX?download=1"
    assert result[0]["stamp"] == "2026-05-19" and result[-1]["stamp"] is None
    assert result[1]["url"] == "https://ridan.ru/files/b.zip"
    assert publication._file_date("abc_s_08_04_2026.xlsx") == "2026-04-08"
    assert publication._file_date("abc_s_31_02_2026.xlsx") is None


def test_ambiguous_dates_and_empty_index():
    with pytest.raises(SourceFormatError):
        publication.discover(PAGE.replace("ещё раз", "от 01.01.2027"))
    with pytest.raises(SourceFormatError):
        publication.discover("<html><a href='file.pdf'>Другой раздел</a></html>")


@pytest.mark.parametrize(
    "href", ("http://ridan.ru/a", "//outside.invalid/a", "https://u@ridan.ru/a", "/%5cfile")
)
def test_scope_of_download(href):
    with pytest.raises(SourceAccessError):
        publication.discover(PAGE.replace("/a.XLSX?download=1", href))


def _book(value="Тест"):
    stream = BytesIO()
    book = Workbook()
    book.active["A1"] = value
    book.save(stream)
    return stream.getvalue()


def _zip(members):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, content in members:
            archive.writestr(name, content)
    return stream.getvalue()


def test_books_keep_path_and_bytes(tmp_path: Path):
    archive = tmp_path / "test.zip"
    members = [("excel/a.xlsx", _book()), ("excel/b.xlsx", _book("Книга 2"))]
    archive.write_bytes(_zip(members))
    assert publication.books(archive) == dict(members)


@pytest.mark.parametrize(
    "name",
    ("../a.xlsx", "/a.xlsx", "C:/a.xlsx", "a\\b.xlsx", "a.zip", "a.xlsm", "./a.xlsx", "A.xlsx"),
)
def test_bad_archive_paths_and_case_collisions(tmp_path: Path, name: str):
    archive = tmp_path / "test.zip"
    sample = _book()
    # ZipInfo при записи на Windows меняет путь. Проверяем именно переданные байты.
    archive.write_bytes(
        _zip([("a.xlsx", sample), (name, sample)]).replace(b"a/b.xlsx", b"a\\b.xlsx")
    )
    with pytest.raises(SourceFormatError):
        publication.books(archive)


def test_refuse_symlink_recursive_container_and_crc_error(tmp_path: Path):
    archive = tmp_path / "test.zip"
    link = ZipInfo("a.xlsx")
    link.external_attr = 0o120777 << 16
    cases = (
        _zip([(link, _book())]),
        _zip([("b.xlsx", _zip([("c.xlsx", _book())]))]),
        _zip([("a.xlsx", _book())])[:-10],
    )
    for content in cases:
        archive.write_bytes(content)
        with pytest.raises(SourceFormatError):
            publication.books(archive)


def _client(directory, monkeypatch, handle):
    def request(req):
        assert req.method == "GET"
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return handle(req)

    monkeypatch.setattr(publication.http, "PinnedTransport", lambda: httpx.MockTransport(request))
    settings = SimpleNamespace(
        http_timeout_seconds=6,
        upload_max_bytes=80000,
        upload_zip_max_bytes=1_000_000,
        upload_zip_max_ratio=100,
    )
    return publication.Client(settings, directory)


def test_time_limit_redirects_and_same_url_with_new_data(tmp_path: Path, monkeypatch):
    docs = [_book("1"), _book("2")]
    calls = []

    def handler(req):
        if req.url.path == "/price-lists":
            return httpx.Response(200, text=PAGE)
        if req.url.path == "/a.XLSX":
            return httpx.Response(302, headers={"Location": "/new.xlsx"})
        assert req.url.path == "/new.xlsx" and "if-none-match" not in req.headers
        calls.append(req.url.path)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, content=docs[len(calls) - 2], headers={"ETag": '"same"'})

    delays = []
    monkeypatch.setattr(publication, "sleep", delays.append)
    client = _client(tmp_path, monkeypatch, handler)
    entry = client.discover()[0]
    first = client.fetch(entry)
    assert first["attempts"] == 2 and delays == [2]
    assert first["url"] == entry["url"] and first["final_url"].endswith("/new.xlsx")
    second = client.fetch(entry)
    assert first["sha256"] != second["sha256"] and second["attempts"] == 1
    for data in docs:
        assert (tmp_path / f"{sha256(data).hexdigest()}.xlsx").read_bytes() == data


@pytest.mark.parametrize(
    "status,headers,data,exception",
    (
        (200, {}, b"", SourceFormatError),
        (200, {"content-type": "text/html"}, b"<html>", SourceFormatError),
        (200, {}, b"%PDF-1.6", SourceFormatError),
        (302, {"Location": "https://other.invalid/private"}, b"", SourceAccessError),
        (429, {"Retry-After": "3600"}, b"", SourceAccessError),
        (403, {}, b"", SourceAccessError),
    ),
)
def test_no_publication_on_refusal_or_damage(
    tmp_path: Path, monkeypatch, status, headers, data, exception
):
    calls = []

    def handle(req):
        calls.append(req.url.path)
        return httpx.Response(status, headers=headers, content=data)

    client = _client(tmp_path, monkeypatch, handle)
    with pytest.raises(exception):
        client.fetch(publication.discover(PAGE)[0])
    assert calls == ["/a.XLSX"] and not list(tmp_path.iterdir())
