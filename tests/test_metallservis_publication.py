# tests/test_metallservis_publication.py
"""Проверка границ московского источника и отбраковки нецелых архивов до приёмки."""

from datetime import date
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources.metallservis import publication

SOURCE = {
    "url": publication.BASE,
    "adapter": "metallservis",
    "config": {"allowed_hosts": ["mc.ru"]},
}
PAGE = """
<div class="pagePrice">
 <div class="PriceHeader">
  Все цены указаны с учетом НДС <span>на 28.12.26</span>
  <a class="RLinks price" href="#">Москва</a>
  <div data-appdropdown="city"><ul><li><a href="/price/msk">Москва</a></li></ul></div>
 </div>
 <ul class="pagePriceList">
  <li><a href="/prices/metserv.zip?v=10">Ложная ссылка</a><!-- Общий прайс по фирме --></li>
  <li><a href="/prices/chapter.zip" download>Отдельные категории</a></li>
  <li>
   <a style="display:none" download href="/prices/metserv.zip?v=1">старый</a>
   <a href="/prices/metserv.zip">Zip</a>
   <a href="../prices/metserv.zip?v=8#download" download><span>XLS</span></a>
   <!-- <a href="/prices/metserv.zip?v=7">Общий прайс по фирме</a> -->
   Общий прайс по фирме
  </li>
 </ul>
</div>
"""
EXAMPLES = Path("examples/Metallservis_Codex/examples")
BOOK = bytes.fromhex("D0CF11E0A1B11AE1") + bytes(504)


@pytest.fixture
def settings():
    return SimpleNamespace(
        http_timeout_seconds=8,
        upload_max_bytes=1_000_000,
        upload_zip_max_bytes=4_000_000,
        upload_zip_max_ratio=150,
        upload_max_sheets=32,
    )


def _zip(*items, compression=0):
    stream = BytesIO()
    with ZipFile(stream, "w", compression=compression) as result:
        for name, value in items:
            result.writestr(name, value)
    return stream.getvalue()


def _mock(monkeypatch, reply, *, page=None, robots=None):
    calls = []

    def request(req):
        calls.append(str(req.url))
        assert req.method == "GET" and "if-none-match" not in req.headers
        if req.url.path == "/robots.txt":
            return robots or httpx.Response(404)
        if req.url.path == "/price/msk":
            return httpx.Response(200, content=PAGE.encode() if page is None else page)
        return reply(req)

    monkeypatch.setattr(publication.http, "PinnedTransport", lambda: httpx.MockTransport(request))
    return calls


def test_discovery_prefers_download_and_requires_visible_label():
    result = publication.discover(PAGE)
    assert result == dict(
        url="https://mc.ru/prices/metserv.zip?v=8",
        links=["https://mc.ru/prices/metserv.zip?v=8", "https://mc.ru/prices/metserv.zip"],
        region="Москва",
        stamp="2026-12-28",
        vat_mode="included",
    )
    other = PAGE.replace("28.12.26", "01.01.2027").replace("?v=8", "")
    assert publication.discover(other)["url"] == "https://mc.ru/prices/metserv.zip"
    assert publication.discover(other)["stamp"] == "2027-01-01"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('href="#">Москва', 'href="#">Пенза'),
        ("с учетом НДС", "без НДС"),
        ("с учетом НДС", "с НДС в USD"),
        ("28.12.26", "30.02.26"),
        ("28.12.26", "29.12.26, ранее 12.11.26"),
        ("   Общий прайс по фирме", "   Раздел"),
        ("pagePriceList", "other"),
        ("PriceHeader", "other"),
        ("metserv.zip", "price_balash.zip"),
    ],
)
def test_discovery_rejects_ambiguous_page(before, after):
    with pytest.raises(SourceFormatError):
        publication.discover(PAGE.replace(before, after))


@pytest.mark.parametrize("target", ["https://outside.invalid", "http://mc.ru", "https://u@mc.ru"])
def test_discovery_refuses_unsafe_host(target):
    with pytest.raises(SourceAccessError):
        publication.discover(PAGE.replace("../prices/", target + "/prices/"))


@pytest.mark.skipif(not EXAMPLES.is_dir(), reason="Внешний архив МЕТАЛЛСЕРВИС отсутствует")
def test_owner_archive_and_fragment(settings):
    page = (EXAMPLES / "price_msk_fragment.txt").read_text("utf-8-sig")
    assert publication.discover(page)["url"] == "https://mc.ru/prices/metserv.zip?v=2"
    assert len(publication.unpack((EXAMPLES / "metserv.zip").read_bytes(), settings)) == 10


@pytest.mark.parametrize(
    "name", ["../a.xls", "/a.xls", "C:/a.xls", "a\\b.xls", "./a.xls", "a.zip", "a.xlsm", "A.xls"]
)
def test_file_paths_and_collisions(name, settings):
    value = _zip(("a.xls", BOOK), (name, BOOK)).replace(b"a/b.xls", b"a\\b.xls")
    with pytest.raises(SourceFormatError):
        publication.unpack(value, settings)


def test_archive_refuses_corruption_links_nested_payload_and_limits(settings):
    link = ZipInfo("link.xls")
    link.external_attr = 0o120777 << 16
    data = _zip(("a.xls", BOOK))
    assert publication.unpack(data, settings) == {"a.xls": BOOK}
    for raw in (
        data[:-13],
        data.replace(BOOK, BOOK[:-1] + b"x"),
        _zip(),
        _zip((link, BOOK)),
        _zip(("a.xls", data)),
        _zip(("a.xls", b"")),
        _zip(("a.xls", b"<html>")),
        _zip(("a.xls", BOOK + bytes(65536)), compression=ZIP_DEFLATED),
    ):
        with pytest.raises(SourceFormatError):
            publication.unpack(raw, settings)
    settings.upload_zip_max_bytes = 1023
    with pytest.raises(SourceFormatError):
        publication.unpack(_zip(("a.xls", BOOK), ("b.xls", BOOK)), settings)
    settings.upload_max_bytes = 100
    with pytest.raises(SourceFormatError):
        publication.unpack(data, settings)


async def test_probe_only_requests_listing(settings, monkeypatch):
    calls = _mock(
        monkeypatch, lambda req: pytest.fail("Архив не запрашивается"), page=PAGE.encode("cp1251")
    )
    result = await publication.probe(settings, SOURCE)
    assert result.ok and result.published_on == date(2026, 12, 28)
    assert calls == ["https://mc.ru/robots.txt", publication.BASE]


async def test_one_zip_request_per_run_even_for_same_page(settings, monkeypatch, tmp_path):
    payloads = [_zip(("x.xls", BOOK + bytes(i))) for i in [3, 9]]
    calls = _mock(
        monkeypatch,
        lambda req: httpx.Response(200, content=payloads.pop(0), headers={"ETag": "same"}),
    )
    path = tmp_path / "local.zip"
    original = await publication.download(settings, SOURCE, path)
    assert original["sha256"] == sha256(path.read_bytes()).hexdigest()
    assert original["members"]["x.xls"] == {
        "size": 515,
        "sha256": sha256(BOOK + bytes(3)).hexdigest(),
    }
    assert original["downloads"] == 1 and original["requests"] == 3 and original["retries"] == []
    updated = await publication.download(settings, SOURCE, path)
    assert original["etag"] == updated["etag"] and original["sha256"] != updated["sha256"]
    assert (
        calls
        == ["https://mc.ru/robots.txt", publication.BASE, "https://mc.ru/prices/metserv.zip?v=8"]
        * 2
    )


async def test_fallback_only_for_unavailability(settings, monkeypatch, tmp_path):
    def handle(req):
        if req.url.query:
            return httpx.Response(404)
        return httpx.Response(200, content=_zip(("a.xls", BOOK)))

    calls = _mock(monkeypatch, handle)
    result = await publication.download(settings, SOURCE, tmp_path / "file.zip")
    assert result["requests"] == 4 and result["retries"][0]["status"] == 404
    assert calls[-2:] == [
        "https://mc.ru/prices/metserv.zip?v=8",
        "https://mc.ru/prices/metserv.zip",
    ]
    assert result["download_url"] == calls[-2] and result["final_url"] == calls[-1]


@pytest.mark.parametrize(
    ("status", "headers", "data"),
    [
        (403, {}, b""),
        (401, {}, b""),
        (304, {}, b""),
        (429, {"Retry-After": "120"}, b""),
        (302, {"Location": "https://other.invalid/private"}, b""),
        (302, {"Location": "/prices/category.zip"}, b""),
        (200, {}, b"<html>page</html>"),
        (200, {"Content-Type": "text/html"}, _zip(("x.xls", BOOK))),
        (200, {"Content-Length": "1"}, _zip(("x.xls", BOOK))),
        (200, {}, _zip(("x.xls", BOOK))[:-5]),
    ],
)
async def test_no_retry_or_replacement_on_bad_result(
    settings, monkeypatch, tmp_path, status, headers, data
):
    path = tmp_path / "last.zip"
    path.write_bytes(b"last")
    calls = _mock(monkeypatch, lambda req: httpx.Response(status, headers=headers, content=data))
    with pytest.raises((SourceAccessError, SourceFormatError)):
        await publication.download(settings, SOURCE, path)
    assert len(calls) == 3 and path.read_bytes() == b"last"


async def test_robots_and_failed_probe(settings, monkeypatch):
    calls = _mock(
        monkeypatch,
        lambda req: None,
        robots=httpx.Response(200, text="User-agent: *\nDisallow: /price/"),
    )
    result = await publication.probe(settings, SOURCE)
    assert not result.ok and "robots" in result.error and len(calls) == 1


async def test_timeout_retry_limit_and_retry_after(settings, monkeypatch, tmp_path):
    delays = []
    monkeypatch.setattr(publication, "sleep", delays.append)

    def timeout(req):
        raise httpx.ReadTimeout("timeout")

    calls = _mock(monkeypatch, timeout)
    with pytest.raises(SourceAccessError, match="время"):
        await publication.download(settings, SOURCE, tmp_path / "a.zip")
    assert len(calls) == 4 and delays == [1]
    calls = _mock(monkeypatch, lambda req: httpx.Response(429, headers={"Retry-After": "2"}))
    with pytest.raises(SourceAccessError, match="429"):
        await publication.download(settings, SOURCE, tmp_path / "a.zip")
    assert len(calls) == 4 and calls[-1] == calls[-2] and delays == [1, 2]


async def test_robots_disallows_query_only_no_blocked_request(settings, monkeypatch, tmp_path):
    calls = _mock(
        monkeypatch,
        lambda req: httpx.Response(200, content=_zip(("a.xls", BOOK))),
        robots=httpx.Response(200, text="User-agent: *\nDisallow: /?\nDisallow: /prices/*?v="),
    )
    result = await publication.download(settings, SOURCE, tmp_path / "file.zip")
    assert calls == [
        "https://mc.ru/robots.txt",
        publication.BASE,
        "https://mc.ru/prices/metserv.zip",
    ]
    assert result["url"] == calls[-1] and result["download_url"].endswith("?v=8")
    assert result["downloads"] == 1 and not result["retries"]


def test_robots_literal_query_and_end_marker():
    rules = publication._rules(
        b"User-agent: *\nDisallow: /?\nDisallow: /prices/*.zip$\nAllow: /prices/other.zip\n"
    )
    assert not publication._allowed(rules, "https://mc.ru/?q=1")
    assert publication._allowed(rules, publication.BASE)
    assert not publication._allowed(rules, "https://mc.ru/prices/metserv.zip")
    assert publication._allowed(rules, "https://mc.ru/prices/other.zip")
    assert publication._allowed(rules, "https://mc.ru/prices/metserv.zip?x=5")
    own = publication._rules(
        b"User-agent: *\nDisallow: /private\nUser-agent: ProcurementPriceControl\nDisallow: /"
    )
    assert not publication._allowed(own, publication.BASE)


async def test_refusal_on_redirect_to_prohibited_query(settings, monkeypatch, tmp_path):
    calls = _mock(
        monkeypatch,
        lambda req: httpx.Response(302, headers={"Location": "?v=1"}),
        robots=httpx.Response(200, text="User-agent: *\nDisallow: /prices/*?v="),
    )
    with pytest.raises(SourceAccessError, match="robots"):
        await publication.download(settings, SOURCE, tmp_path / "file.zip")
    assert calls == [
        "https://mc.ru/robots.txt",
        publication.BASE,
        "https://mc.ru/prices/metserv.zip",
    ]


@pytest.mark.parametrize("rule", ["/prices/metserv.zip", "/prices/*", "/prices/"])
async def test_no_allowed_zip_no_download(settings, monkeypatch, tmp_path, rule):
    calls = _mock(
        monkeypatch,
        lambda req: pytest.fail("Архив не запрашивается"),
        robots=httpx.Response(200, text=f"User-agent: *\nDisallow: {rule}"),
    )
    with pytest.raises(SourceAccessError, match="robots"):
        await publication.download(settings, SOURCE, tmp_path / "file.zip")
    assert calls == ["https://mc.ru/robots.txt", publication.BASE]
