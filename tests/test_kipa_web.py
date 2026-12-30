# tests/test_kipa_web.py
"""Регрессии выбора и совместной загрузки четырёх документов КИПА без выхода в сеть."""

from hashlib import sha256
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources import http
from app.infrastructure.sources.kipa_web import KipaWeb, select_links
from app.infrastructure.sources.santech.parser import SantechParser

_URL = "https://www.kipa.ru/docs/"
_SOURCE = {"url": _URL, "config": {"allowed_hosts": ["www.kipa.ru", "kipa.ru"]}}
_TITLES = {"CNK": "серии ЦНК", "MNV": "серий МНВ и МНВН", "INK": "серии ИНК", "INL": "серии ИНЛ"}


def _link(code, edition="2026-2"):
    return (
        f'<a class="doc" href="../assets/docs/Price_KiPa_{code}_{edition}.xlsx?v=3#file">'
        f"<span>XLSX</span><span>насосы&nbsp; КИПА <b>{_TITLES[code]}</b> ({edition})</span></a>"
    )


def _page(extra=""):
    unrelated = (
        '<a href="/assets/docs/price_KIPA_CNK_2026-1.pdf">PDF</a>'
        '<a href="/assets/docs/price_GRANDFAR_INL_2026-1.xlsx">Другой бренд</a>'
    )
    links = "".join(_link(code) for code in reversed(_TITLES))
    return (
        f'<details data-category="catalogs">{links}{unrelated}{extra}</details>'
        f'<details data-category="manuals">{_link("INK", "2026-1")}</details>'
        f"<script>{_link('CNK', '2026-1')}</script>"
    )


def test_unique_links_keep_path_case_and_query_with_dynamic_edition():
    reference = select_links(_page().encode(), _URL)
    assert select_links(_page(_link("MNV")).replace('class="doc"', "").encode(), _URL) == reference
    assert reference["edition"] == "2026-2"
    assert set(reference["files"]) == set(_TITLES)
    for code, item in reference["files"].items():
        assert item["url"] == f"https://www.kipa.ru/assets/docs/Price_KiPa_{code}_2026-2.xlsx?v=3"
        assert _TITLES[code] in item["title"]
    changed = select_links(_page().replace("2026-2", "2027-10").encode(), "https://kipa.ru/docs/")
    assert changed["edition"] == "2027-10"
    assert (
        changed["files"]["MNV"]["url"]
        == "https://kipa.ru/assets/docs/Price_KiPa_MNV_2027-10.xlsx?v=3"
    )


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (_page().replace(_link("CNK"), ""), "CNK · нет"),
        (_page().replace(_link("MNV"), ""), "MNV · нет"),
        (_page().replace("серий МНВ и МНВН", "серии МНВ"), "MNV · подпись"),
        (_page().replace("серии ИНК", "серии ИНЛ"), "INK · подпись"),
        (_page().replace("серии ИНЛ", "серии ИНЛВ"), "INL · подпись"),
        (_page().replace("насосы", "насосыК"), "подпись"),
        (_page().replace("catalogs", "manuals"), "нет ссылки"),
        (_page().replace("../assets/", "https://bad.example/assets/"), "адрес"),
        (_page().replace("../assets/", "http://www.kipa.ru/assets/"), "адрес"),
        (_page().replace("../assets/", "https://name@kipa.ru/assets/"), "адрес"),
        (_page(_link("CNK", "2027-1")), "CNK · несколько"),
        (_page(_link("INK").replace("?v=3", "?v=4")), "INK · несколько"),
        (_page().replace(_link("INL"), _link("INL", "2027-1")), "разные редакции"),
    ],
)
def test_incomplete_or_ambiguous_catalog_is_not_accepted(page, reason):
    with pytest.raises(SourceFormatError, match=reason) as caught:
        select_links(page.replace("?v=3", "?private=hidden").encode(), _URL)
    assert caught.value.http_status == 200
    assert "Найдены ссылки" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.fixture
def books(xlsx):
    return {code: xlsx([[code, 42]]) for code in _TITLES}


def _web(monkeypatch, settings, books, override=None):
    calls = []

    def respond(request):
        assert request.method == "GET"
        assert "if-none-match" not in request.headers and "if-modified-since" not in request.headers
        calls.append(str(request.url))
        if override and (replacement := override(request)) is not None:
            return replacement
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/docs/":
            return httpx.Response(200, text=_page())
        assert request.url.query == b"v=3"
        code = request.url.path.split("_")[2]
        return httpx.Response(200, content=books[code], headers={"ETag": '"unchanged"'})

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    supplier = http.SupplierHTTP(
        settings.http_timeout_seconds,
        settings.upload_max_bytes,
        validate_zip=SantechParser(settings).validate_zip,
    )
    return KipaWeb(supplier, settings), calls


async def test_probe_only_reads_index_and_missing_link_is_failure(monkeypatch, settings):
    client, calls = _web(monkeypatch, settings, {})
    assert (await client.discover(_SOURCE))["edition"] == "2026-2"
    assert calls == ["https://www.kipa.ru/robots.txt", _URL]
    bad, _ = _web(monkeypatch, settings, {}, lambda _: httpx.Response(200, text="<html>OK</html>"))
    with pytest.raises(SourceFormatError, match="CNK · нет"):
        await bad.discover(_SOURCE)


async def test_refresh_checks_every_book_again_even_with_same_links(
    monkeypatch, settings, tmp_path, books, xlsx, caplog
):
    client, calls = _web(monkeypatch, settings, books)
    caplog.set_level("INFO", logger="httpx")
    progress = AsyncMock()
    manifest = await client.download(_SOURCE, tmp_path, progress)
    assert [call.kwargs["series"] for call in progress.await_args_list] == list(_TITLES)
    expected = ["https://www.kipa.ru/robots.txt", _URL]
    for code, data in books.items():
        item = manifest["files"][code]
        expected.append(item["url"])
        assert item["filename"] == f"Price_KiPa_{code}_2026-2.xlsx"
        assert item["final_url"] == item["url"]
        assert item["size"] == len(data)
        assert item["sha256"] == sha256(data).hexdigest()
        assert (tmp_path / f"{code}.xlsx").read_bytes() == data
    assert calls == expected
    books["INK"] = xlsx([["INK", 88]])
    after = await client.download(_SOURCE, tmp_path, progress)
    assert after["files"]["INK"]["sha256"] != manifest["files"]["INK"]["sha256"]
    assert calls == expected * 2
    assert "?v=3" not in caplog.text


@pytest.mark.parametrize("repeat", [False, True])
async def test_retry_304_once_for_each_unavailable_document(
    monkeypatch, settings, tmp_path, books, repeat
):
    counts = {"docs": 0, "MNV": 0}

    def override(request):
        for key in counts:
            if key == "docs" and request.url.path == "/docs/" or f"_{key}_" in request.url.path:
                counts[key] += 1
                if counts[key] == 1 or (key == "MNV" and repeat):
                    return httpx.Response(304)

    client, _ = _web(monkeypatch, settings, books, override)
    if repeat:
        with pytest.raises(SourceAccessError, match="MNV.*304"):
            await client.download(_SOURCE, tmp_path, AsyncMock())
        assert not list(tmp_path.iterdir())
    else:
        await client.download(_SOURCE, tmp_path, AsyncMock())
        assert len(list(tmp_path.glob("*.xlsx"))) == 4
    assert counts == {"docs": 2, "MNV": 2}


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("mime", "Тип"),
        ("html", "другой документ"),
        ("corrupt", "XLSX"),
        ("short", "неполный"),
        ("empty", "Пустой"),
        ("duplicate", "дублирует книгу CNK"),
        ("timeout", "время ожидания"),
        ("429", "HTTP 429"),
    ],
)
async def test_one_bad_file_leaves_all_four_old_parts_and_next_refresh_recovers(
    monkeypatch, settings, tmp_path, books, failure, reason
):
    def override(request):
        if "_INL_" not in request.url.path:
            return
        data = books["INL"]
        if failure == "timeout":
            raise httpx.ReadTimeout("private message")
        return {
            "mime": httpx.Response(200, content=data, headers={"content-type": "text/html"}),
            "html": httpx.Response(200, content=b"<html/>"),
            "corrupt": httpx.Response(200, content=data[:-50]),
            "short": httpx.Response(
                200, content=data, headers={"content-length": str(len(data) + 1)}
            ),
            "empty": httpx.Response(200),
            "duplicate": httpx.Response(200, content=books["CNK"]),
            "429": httpx.Response(429, headers={"Retry-After": "24"}),
        }[failure]

    for code in books:
        (tmp_path / f"{code}.xlsx").write_bytes(b"old")
    client, calls = _web(monkeypatch, settings, books, override)
    error = SourceAccessError if failure in ("timeout", "429") else SourceFormatError
    with pytest.raises(error, match=f"INL.*{reason}") as caught:
        await client.download(_SOURCE, tmp_path, AsyncMock())
    message = str(caught.value)
    assert "Price_KiPa_INL" in message and "?v=3" not in message and "private" not in message
    if failure == "429":
        assert caught.value.temporary and caught.value.retry_after == 24
    assert len(calls) == 6
    assert len(list(tmp_path.iterdir())) == 4
    assert all(p.read_bytes() == b"old" for p in tmp_path.iterdir())
    client, _ = _web(monkeypatch, settings, books)
    await client.download(_SOURCE, tmp_path, AsyncMock())
    assert all((tmp_path / f"{code}.xlsx").read_bytes() == data for code, data in books.items())


@pytest.mark.parametrize(
    "url", ["http://kipa.ru/a", "https://169.254.169.254/", "https://kipa.ru:8443/"]
)
async def test_every_redirect_is_checked_before_request(
    monkeypatch, settings, tmp_path, books, url
):
    def override(request):
        if "_CNK_" in request.url.path:
            return httpx.Response(302, headers={"Location": url})

    client, calls = _web(monkeypatch, settings, books, override)
    with pytest.raises(SourceAccessError, match="CNK.*HTTPS"):
        await client.download(_SOURCE, tmp_path, AsyncMock())
    assert url not in calls
    assert not list(tmp_path.iterdir())


async def test_document_uses_final_url_and_keeps_book_redirect(
    monkeypatch, settings, tmp_path, books
):
    def override(request):
        if str(request.url) == _URL:
            return httpx.Response(301, headers={"Location": "https://kipa.ru/docs/"})
        if "_MNV_" in request.url.path:
            return httpx.Response(302, headers={"Location": "/files/latest.xlsx"})
        if request.url.path == "/files/latest.xlsx":
            return httpx.Response(200, content=books["MNV"])

    client, calls = _web(monkeypatch, settings, books, override)
    result = await client.download(_SOURCE, tmp_path, AsyncMock())
    assert result["url"] == "https://kipa.ru/docs/"
    assert result["files"]["MNV"]["url"].startswith("https://kipa.ru/assets/")
    assert result["files"]["MNV"]["final_url"] == "https://kipa.ru/files/latest.xlsx"
    assert calls.count("https://kipa.ru/robots.txt") == 1


async def test_partial_index_even_with_all_four_links_is_not_trusted(monkeypatch, settings):
    def override(request):
        if request.url.path == "/docs/":
            body = _page().encode()
            return httpx.Response(200, content=body, headers={"content-length": str(len(body) + 1)})

    client, calls = _web(monkeypatch, settings, {}, override)
    with pytest.raises(SourceFormatError, match="неполный"):
        await client.discover(_SOURCE)
    assert len(calls) == 2


async def test_robots_and_total_size_limit_are_enforced(monkeypatch, settings, tmp_path, books):
    def override(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /assets/docs/")

    client, calls = _web(monkeypatch, settings, books, override)
    with pytest.raises(SourceAccessError, match="CNK.*robots"):
        await client.download(_SOURCE, tmp_path, AsyncMock())
    assert len(calls) == 2
    limited = settings.model_copy(update={"upload_max_bytes": sum(map(len, books.values())) - 1})
    client, _ = _web(monkeypatch, limited, books)
    with pytest.raises(SourceAccessError, match="INL.*размер"):
        await client.download(_SOURCE, tmp_path, AsyncMock())
    assert not list(tmp_path.iterdir())


async def test_invalid_source_never_sends_credentials(monkeypatch, settings):
    client, calls = _web(monkeypatch, settings, {})
    for source in ({"auth_required": True}, {"url": "https://kipa.ru/another/"}):
        with pytest.raises(SourceAccessError, match="документации"):
            await client.discover({**_SOURCE, **source})
    assert calls == []


@pytest.mark.parametrize("stage", ["/robots.txt", "/docs/"])
async def test_index_failure_retains_the_failing_stage(monkeypatch, settings, stage):
    def override(request):
        if request.url.path == stage:
            raise httpx.ConnectError("private message")

    client, _ = _web(monkeypatch, settings, {}, override)
    with pytest.raises(SourceAccessError) as caught:
        await client.discover(_SOURCE)
    assert stage in str(caught.value)
    assert ("robots.txt" in str(caught.value)) == (stage == "/robots.txt")
    assert "private" not in str(caught.value) and caught.value.temporary
