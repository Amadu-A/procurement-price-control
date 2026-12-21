# tests/test_adl_publication.py
"""Снимок реестра, сравнение дат, защищённая загрузка и официальный курс."""

import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources import http
from app.infrastructure.sources.adl.publication import BASE, AdlClient, action, discover, plan
from app.infrastructure.sources.adl.rates import fetch_eur
from app.infrastructure.sources.santech.parser import SantechParser

_GUID = "12345678-1234-1234-1234-123456789abc"
_BOOK = f"/files/{_GUID}/product.XLSX?"
_KEY = f"xlsx/{_GUID}"
_CAMPAIGN = "promo/цены «раздел»"
_PDF = "/upload/iblock/abc/prices.PDF"
_DATE = "09.10.2026 19:30:01"
_PROMO = "08.10.2026"
_EXAMPLES = Path("examples/ADL_Codex")


def _block(href=_BOOK, stamp=_DATE, title="Прайс", section="Арматура"):
    return f"""<h2>{section}</h2><table><tbody><tr>
        <td>{title}</td><td>{stamp}</td>
        <td><a href="{href}">Скачать</a></td>
        </tr></tbody></table>"""


def _page(stamp=_DATE, campaign=_PROMO):
    return (
        _block(_PDF, campaign, "Цены «Раздел»", "Специальные предложения")
        + _block(stamp=stamp)
        + _block(stamp=stamp, section="Котловая автоматика")
    )


def _client(monkeypatch, respond):
    source = {
        "url": BASE,
        "config": {
            "allowed_hosts": ["adl.ru"],
            "respect_robots_txt": False,
            "robots_exempt_hosts": ["adl.ru"],
        },
    }
    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    return AdlClient(http.SupplierHTTP(10, 5_000_000), source)


def test_manifest_and_all_url_aliases(settings, tmp_path, monkeypatch):
    page = _EXAMPLES / "price_fixture.html"
    if not page.exists():
        pytest.skip("Контрольный снимок АДЛ есть только на рабочем месте")
    expected = json.loads((_EXAMPLES / "manifest.json").read_text(encoding="utf-8"))
    actual = discover(page.read_text(encoding="utf-8"))
    assert actual.keys() == expected.keys() and len(actual) == 14
    assert sum(len(it["sections"]) for it in actual.values()) == 17
    for key, entry in actual.items():
        for field in ("title", "sections", "filename", "stamp", "url"):
            assert entry[field] == expected[key][field]
    assert all(step["action"] == "unchanged" for step in plan(actual, expected))
    originals = _EXAMPLES / "adl"
    if not originals.is_dir():
        pytest.skip("Оригиналы АДЛ есть только на рабочем месте")

    def respond(request):
        return httpx.Response(200, content=(originals / Path(request.url.path).name).read_bytes())

    client = _client(monkeypatch, respond)
    client.http.validate_zip = SantechParser(settings).validate_zip
    for key, entry in actual.items():
        assert client.download(entry, tmp_path / entry["filename"]) == expected[key]["sha256"]


def test_latest_valid_stamp_sections_aliases_and_visibility():
    ignored = _block(stamp="31.12.2026 23:59:59", section="Скрытая")
    page = (
        "<!--"
        + ignored
        + "-->"
        + f'<div hidden>{ignored}</div><div style="DISPLAY: none">{ignored}</div>'
        + _page()
        + _block(stamp="08.10.2026 18:31:00", section="Контрольный раздел")
    )
    found = discover(page)
    assert len(found) == 2
    assert found[_KEY]["stamp"] == "2026-10-09T19:30:01"
    assert found[_KEY]["sections"] == ["Арматура", "Котловая автоматика", "Контрольный раздел"]
    assert found[_KEY]["url"] == BASE.removesuffix("/price/") + _BOOK[:-1]
    assert found[_CAMPAIGN]["stamp"] == "2026-10-08"
    assert found[_CAMPAIGN]["raw_stamp"] == _PROMO
    renamed = discover(
        _page()
        .replace(_GUID, _GUID[:-1] + "f")
        .replace("Цены «Раздел»", "цены&nbsp;&quot;РАЗДЕЛ&quot;")
        .replace("iblock/abc", "iblock/xyz")
    )
    assert _CAMPAIGN in renamed
    steps = plan(renamed, found)
    assert [s["key"] for s in steps] == [_KEY, _CAMPAIGN]
    assert [s["action"] for s in steps] == ["unchanged", "unchanged"]
    assert "xyz" in steps[1]["item"]["url"]
    assert len(plan({}, found)) == 2
    assert all(s["action"] == "missing" for s in plan({}, found))


def test_ambiguous_series_and_unknown_extension():
    bad = discover(_block() + _block(href=_BOOK.replace("product", "other")))
    assert action(bad[_KEY]) == "review"
    previous = discover(_block() + _block(_BOOK.replace(_GUID, _GUID[:-1] + "1")))
    one = discover(_block(_BOOK.replace(_GUID, _GUID[:-1] + "2")))
    assert sorted(s["action"] for s in plan(one, previous)) == ["missing", "missing", "review"]
    for href in ("/archive.zip", "http://adl.ru" + _BOOK, "https://outside.test" + _BOOK):
        (step,) = plan(discover(_block(href)), {})
        assert step["action"] == "review" and step["reason"]


def test_alias_disambiguation_and_continuity_across_multiple_editions():
    duplicate = _BOOK.replace(_GUID, _GUID[:-1] + "1").replace("product", "other")
    accepted = discover(_block() + _block(duplicate))
    moved = _BOOK.replace(_GUID, _GUID[:-1] + "2")
    found = discover(_block(moved) + _block(duplicate))
    steps = plan(found, accepted)
    assert steps[0]["key"] == _KEY and steps[0]["action"] == "unchanged"
    updated = {step["key"]: step["item"] for step in steps}
    renamed = discover(_block(moved.replace("product", "new"), title="Новый") + _block(duplicate))
    assert plan(renamed, updated)[0]["key"] == _KEY
    assert action({"stamp": "2026-10-10 00:00:00"}, {"stamp": "2026-10-10T00:00:00"}) == "unchanged"
    assert action({"stamp": "2026-02-29"}) == "review"


def test_new_guid_and_old_publication_on_one_page():
    accepted = discover(_block())
    new = _BOOK.replace(_GUID, _GUID[:-1] + "3")
    combined = discover(_block() + _block(new, "09.10.2026 19:30:02", section="Автоматика"))
    (step,) = plan(combined, accepted)
    assert step["key"] == _KEY and step["action"] == "download"
    assert step["item"]["url"].endswith(new[:-1])
    assert step["item"]["sections"] == ["Арматура", "Автоматика"]
    (conflict,) = plan(discover(_block() + _block(new)), accepted)
    assert conflict["action"] == "review"


def test_robots_and_allowed_hosts_enforced_per_redirect(monkeypatch, tmp_path):
    seen = []

    def respond(request):
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /blocked/\n")
        if request.url.path == "/price/":
            return httpx.Response(200, text=_page())
        return httpx.Response(302, headers={"Location": "/blocked/"})

    client = _client(monkeypatch, respond)
    client.source["config"] = {"allowed_hosts": ["adl.ru"]}
    found = client.listing()
    with pytest.raises(SourceAccessError, match="robots.txt"):
        client.download(found[_KEY], tmp_path / "test.xlsx")
    assert seen == ["/robots.txt", "/price/", _BOOK[:-1]]


@pytest.mark.parametrize("stamp", ["", "29.02.2026 05:55:00", "09.10.2026", "08.10.2026 19:30:00"])
def test_review_does_not_prevent_other_series(stamp):
    saved = discover(_page())
    changes = plan(discover(_page(stamp, "10.10.2026")), saved, force=_KEY)
    assert [s["action"] for s in changes] == ["review", "download"]
    assert changes[0]["reason"]
    assert saved[_KEY]["stamp"] == "2026-10-09T19:30:01"


@pytest.mark.parametrize(
    ("page", "force", "requested"),
    [
        (_page(), None, []),
        (_page("09.10.2026 19:30:02"), None, [_BOOK[:-1]]),
        (_page(campaign="09.10.2026"), None, [_PDF]),
        (_page(), _CAMPAIGN, [_PDF]),
    ],
)
def test_one_snapshot_then_only_the_required_file(
    monkeypatch, tmp_path, xlsx, page, force, requested
):
    seen = []
    book = xlsx([["Прайс", "Цена"], ["Пример", 15]])
    pdf = Path("tests/fixtures/price.pdf").read_bytes()

    def respond(request):
        assert request.method == "GET"
        seen.append(request.url.path)
        if request.url.path == "/price/":
            return httpx.Response(200, text=page)
        content = book if request.url.path == _BOOK[:-1] else pdf
        return httpx.Response(200, content=content)

    client = _client(monkeypatch, respond)
    saved = discover(_page())
    steps = plan(client.listing(), saved, force)
    for step in steps:
        if step["action"] == "download":
            target = tmp_path / step["item"]["filename"]
            digest = client.download(step["item"], target)
            assert digest == sha256(target.read_bytes()).hexdigest()
    assert seen == ["/price/", *requested]
    assert action(saved[_KEY], {**saved[_KEY], "missing_original": True}) == "download"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "http://adl.ru/file"}),
        httpx.Response(302, headers={"Location": "https://other.example/file"}),
        httpx.Response(404),
        httpx.Response(200, text="<html>Ошибка</html>"),
        httpx.Response(200, content=b"PK\x03\x04"),
        httpx.Response(200, content=b"%PDF-1.6"),
        httpx.Response(200, headers={"Content-Length": "5000001"}),
    ],
)
def test_failure_never_erases_original_or_updates_the_date(monkeypatch, tmp_path, response):
    client = _client(monkeypatch, lambda _: response)
    old = discover(_page())
    new = discover(_page("09.10.2026 19:30:02"))
    path = tmp_path / "accepted.xlsx"
    path.write_bytes(b"accepted")
    with pytest.raises((SourceAccessError, SourceFormatError)):
        client.download(new[_KEY], path)
    assert path.read_bytes() == b"accepted"
    assert list(tmp_path.iterdir()) == [path]
    assert plan(new, old)[0]["action"] == "download"


def test_rate_on_weekend_is_for_one_euro(monkeypatch):
    def respond(request):
        assert str(request.url) == "https://www.cbr.ru/scripts/XML_daily.asp?date_req=18/10/2026"
        return httpx.Response(
            200,
            content=b"""
        <ValCurs Date="17.10.2026">
         <Valute><CharCode>USD</CharCode><Value>1</Value></Valute>
         <Valute><CharCode>EUR</CharCode><Nominal>10</Nominal><Value>1000,1234</Value></Valute>
        </ValCurs>""",
        )

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    value, effective, url = fetch_eur(date(2026, 10, 18), 10)
    assert value == Decimal("100.01234")
    assert effective == date(2026, 10, 17)
    assert url.endswith("18/10/2026")


@pytest.mark.parametrize(
    "payload",
    [
        "<html>Ошибка</html>",
        '<ValCurs Date="17.10.2026"/>',
        "<!DOCTYPE xml><ValCurs/>",
        '<ValCurs Date="17.10.2026"><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>NaN</Value></Valute></ValCurs>',
        '<ValCurs Date="17.10.2026"><Valute><CharCode>EUR</CharCode><Nominal>0</Nominal><Value>1</Value></Valute></ValCurs>',
        '<ValCurs Date="19.10.2026"><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>100</Value></Valute></ValCurs>',
    ],
)
def test_no_rate_without_official_confirmation(monkeypatch, payload):
    def respond(_):
        return httpx.Response(200, text=payload)

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    with pytest.raises(SourceFormatError):
        fetch_eur(date(2026, 10, 18), 10)
