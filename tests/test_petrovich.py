# tests/test_petrovich.py
"""Карточка, безопасность переходов, единицы, таймеры и восстановление пагинации."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from lxml import html

from app.application.source_ports import SourceFormatError
from app.domain.source_schedule import next_check
from app.domain.specification_prices import PriceUnavailable, source_tariffs
from app.infrastructure.sources import petrovich as p

FIXTURES = Path(__file__).parent / "fixtures" / "petrovich"
CARD = (FIXTURES / "603758.html").read_text(encoding="utf-8")
PAGES = (FIXTURES / "pagination-minimal.html").read_text(encoding="utf-8")
CAT = p.Category("12106", "Трубы", p.SITE + "catalog/12106/", ("Трубы",))


def parsed(card=CARD):
    return p.item(html.fromstring(card))


def sample(card=CARD, recipient=""):
    return p.row(
        dict(parsed(card), category_path=CAT.path),
        1,
        dict(price_region="Москва", gold_organization_guid=recipient),
    )


def test_fixture():
    product = parsed()
    assert product["code"] == "603758"
    assert product["name"] == "Труба профильная 40х20х2 мм 3 м"
    assert product["url"] == "https://petrovich.ru/product/603758/"
    assert product["unit"] == "шт." and product["unit_label"] == "За штуку"
    assert product["price_quantity"] == "1"
    assert (product["retail"], product["gold"]) == ("517.00", "502.00")
    assert {e["name"]: e["value"] for e in product["param"]} == {
        "Тип товара": "Труба профильная",
        "Тип сечения": "Прямоугольный",
        "Материал": "Сталь",
        "Длина": "3 м",
        "Ширина": "40 мм",
        "Высота": "20 мм",
        "Толщина металла": "2 мм",
    }
    row = sample(CARD.replace("603758", "000864"))
    assert row["source_key"] == "000864"
    assert not any(row["values"].get(k) for k in ("article", "mpn", "vat_rate", "pack_quantity"))
    assert parsed(CARD.replace("штуку", "метр"))["unit"] == "м"
    assert parsed(CARD.replace("штуку", "футосажень"))["unit"] is None
    assert parsed(CARD.replace(">517<", ">1 234 567,89<"))["retail"] == "1234567.89"


def test_booking():
    buyer = uuid4()
    context = dict(tax_comparison_mode="with_vat")

    def offer(card):
        data = sample(card, str(buyer))
        return dict(data["values"], source_terms=data["raw"]["source_terms"])

    assert source_tariffs(offer(CARD), context)[0].amount == Decimal("517")
    assert source_tariffs(offer(CARD), dict(context, organization_guid=uuid4()))[0].amount == 517
    assert source_tariffs(offer(CARD), dict(context, organization_guid=buyer))[0].amount == 502
    empty = CARD.replace(">517<", "><")
    with pytest.raises(PriceUnavailable):
        source_tariffs(offer(empty), context)
    assert source_tariffs(offer(empty), dict(context, organization_guid=buyer))[0].amount == 502
    crossed = CARD.replace('data-line-through="false"', 'data-line-through="true"')
    assert not sample(crossed)["values"]["is_available_in_source"]
    assert parsed(empty.replace(">502<", ">—<"))["gold"] is None
    for damaged in (
        CARD.replace("price-r__text", "unknown"),
        CARD.replace(">603758<", ">12<"),
        CARD.replace("product-title", "x"),
        CARD.replace(">517<", ">517 87<"),
    ):
        with pytest.raises(SourceFormatError):
            parsed(damaged)


def test_registry():
    if not p.REGISTRY.exists():
        pytest.skip("Реестр поставщика в examples не входит в Git")
    meta, cats = p.registry()
    assert meta["sha256"] == "0d00832ab127bcfe5a56be8a55a000f05fbc451f976b0acbd9af6f94c8787803"
    assert len({c.url for c in cats}) == len({c.external_id for c in cats}) == 2775
    assert meta["parents"] == 462 and sum(not c.parent for c in cats) == 2313
    assert next(c.path for c in cats if c.external_id == "12106")[-1] == "Трубы профильные стальные"


def test_calendar():
    start = datetime(2026, 12, 18, 21, 5, tzinfo=UTC)
    for offset in (-600, -1, 0, 1, 7 * 3600):
        got = next_check(p.profile({}), start + timedelta(seconds=offset), "Europe/Moscow")
        assert got == start + timedelta(days=7 if offset >= 0 else 0)


def test_boundaries():
    assert p.permitted(CAT.url, "document", CAT.url)
    assert p.allowed_redirect(CAT.url, CAT.url + "?p=0")
    assert not p.allowed_redirect(CAT.url, CAT.url + "?p=1")
    assert not p.allowed_redirect(CAT.url, p.SITE + "product/603758/")
    assert not p.allowed_redirect(CAT.url, "https://internal.example/catalog/12106/")
    assert p.permitted("https://cs.p-static.ru/img.png", "image")
    for addr in [
        p.SITE + "product/603758/",
        p.SITE + "%70roduct/1",
        p.SITE + "robots.txt",
        "https://petrovich.ru.invalid/",
        "http://petrovich.ru/",
        "https://127.0.0.1",
        "https://petrovich.ru@localhost/",
        "https://petrovich.ru:8888/catalog/",
    ]:
        assert not p.permitted(addr, "document", addr) and not p.permitted(addr, "fetch")
    assert not p.permitted(CAT.url, "document", CAT.url + "?p=1")
    assert p.pagination(PAGES, CAT, 1) == CAT.url + "?p=1"
    for href in ["/catalog/12106/?p=2", "/product/10/", "https://evil.example/", "/catalog/12105/"]:
        with pytest.raises(SourceFormatError):
            p.pagination(PAGES.replace("/catalog/12106/?p=1", href), CAT, 1)


def screen(**values):
    return {
        **dict(
            cities=["Москва"],
            busy=False,
            empty=False,
            children=False,
            cards=[CARD],
            pagination=PAGES,
        ),
        **values,
    }


def test_mixed_pages():
    shift = (
        PAGES.replace("disabled>1", "disabled>8")
        .replace('?p=1">2', '?p=8">9')
        .replace('?p=2">3', '?p=9">10')
    )
    assert p.pagination(shift, CAT, 8) == CAT.url + "?p=8"
    with pytest.raises(SourceFormatError):
        p.pagination(shift, CAT, 1)
    only = '<div><button data-test="products-next-button">Дальше</button></div>'
    assert p.pagination(only, CAT, 1) == "button"
    assert p.pagination(only.replace("button data", "button disabled data"), CAT, 1) is None
    data = screen(
        pagination="", cards=[CARD, CARD.replace('page="0"', 'page="1"').replace("603758", "002")]
    )
    assert [i["code"] for i in p.extract(data, CAT, 2, "Москва", {"603758"})[2]] == ["002"]
    with pytest.raises(p.Stop):
        p.extract(screen(), CAT, 1, "Казань", set())
    for bad in [
        screen(cards=[]),
        screen(busy=True),
        screen(cards=[CARD.replace('page="0"', 'page="1"')]),
    ]:
        with pytest.raises(SourceFormatError):
            p.extract(bad, CAT, 1, "Москва", set())
    with pytest.raises(SourceFormatError):
        p.extract(screen(), CAT, 1, "Москва", {"603758"})
    assert (
        p.extract(screen(cards=[], pagination="", empty=True), CAT, 1, "Москва", set())[0]
        == "empty"
    )
    parent = p.Category("1", "Сталь", p.SITE + "catalog/1/", ("Сталь",), True)
    assert (
        p.extract(screen(cards=[], pagination="", children=True), parent, 1, "Москва", set())[0]
        == "children"
    )


class Page:
    def __init__(self):
        self.opened = []
        self.number = 0
        self.clicks = 0

    def is_closed(self):
        return False

    async def goto(self, url, **kw):
        assert "/product/" not in url
        self.opened.append(url)
        self.url = url
        self.number = int(url.split("?p=")[1]) if "?p=" in url else 0
        return SimpleNamespace(status=200)

    def locator(self, key):
        assert key == p.NEXT
        return self

    async def click(self, **kw):
        self.number += 1
        self.clicks += 1


async def test_tabs_pagination_restart(monkeypatch):
    net = p.Network(10)
    page = Page()
    cats = [CAT] + [
        p.Category(str(i), "другие", p.SITE + f"catalog/{i}/", ("другие",)) for i in range(1, 5)
    ]
    saved = {}
    waits = []

    async def save(key, entry, items):
        saved.setdefault(key, []).append(entry)

    async def observe(page, seconds, network):
        waits.append(seconds)
        n = page.number
        if "/1/" in page.url:
            return screen(cards=[], pagination="")
        if "/2/" in page.url and not n:
            return screen(
                pagination='<div><button data-test="products-next-button"></button></div>'
            )
        if page.url == CAT.url:
            return screen()
        if page.url == CAT.url + "?p=1":
            buttons = PAGES.replace("disabled>1", "disabled>2")
        else:
            buttons = ""
        return screen(
            pagination=buttons,
            cards=[CARD.replace('page="0"', f'page="{n}"').replace("603758", str(603758 + n))],
        )

    monkeypatch.setattr(p, "observe", observe)
    await p.Crawl(net, "Москва", save).run([page], cats, {})
    assert waits == [10, 6, 6, 10, 10, 6, 10, 10]
    assert page.opened == [CAT.url, CAT.url + "?p=1", CAT.url + "?p=2", *(c.url for c in cats[1:])]
    assert page.clicks == 1
    assert saved["1"][0]["state"] == "error" and saved["4"][0]["state"] == "products"
    assert len(saved["2"]) == 2 and len(saved["12106"]) == 3
    resumed = Page()
    await p.Crawl(net, "Москва", save).run([resumed], cats, {**saved, "12106": saved["12106"][:1]})
    assert resumed.opened == [CAT.url + "?p=1", CAT.url + "?p=2"]


@pytest.mark.parametrize("code", [403, 429])
async def test_global_stop(code):
    page = Page()

    async def refuse(url, **kwargs):
        page.opened.append(url)
        return SimpleNamespace(status=code, headers={"retry-after": "600"})

    page.goto = refuse
    net = p.Network(10)
    with pytest.raises(p.Stop) as exc:
        await p.Crawl(net, "Москва", None).run([page], [CAT, CAT], {})
    assert exc.value.retry_after == 600 and page.opened == [CAT.url] and not exc.value.temporary


@pytest.mark.parametrize("permitted", [True, False])
async def test_intermediate_401_waits_for_dom(monkeypatch, permitted):
    page = Page()
    waits, saved = [], []

    async def challenge(url, **kwargs):
        page.opened.append(url)
        page.url = url
        return SimpleNamespace(status=401, headers={})

    async def observe(page, seconds, network):
        waits.append(seconds)
        return screen(
            pagination="", cards=[CARD] if permitted else [], cities=["Москва"] if permitted else []
        )

    async def save(key, entry, items):
        saved.append(entry["state"])

    page.goto = challenge
    monkeypatch.setattr(p, "observe", observe)
    crawl = p.Crawl(p.Network(10), "Москва", save)
    if permitted:
        await crawl.run([page], [CAT], {})
        assert saved == ["products"]
    else:
        with pytest.raises(p.Stop) as exc:
            await crawl.run([page], [CAT], {})
        assert exc.value.http_status == 401 and not saved
    assert waits == [10] and page.opened == [CAT.url]


async def test_second_page_failure_keeps_first_page(monkeypatch):
    net = p.Network(10)
    stored = []

    async def save(key, entry, items):
        stored.append((entry["number"], entry["state"]))

    async def read(page, *args):
        return screen() if page.number == 0 else screen(busy=True)

    monkeypatch.setattr(p, "observe", read)
    await p.Crawl(net, "Москва", save).run([Page()], [CAT], {})
    assert stored == [(1, "products"), (2, "error")]


async def test_captcha_stops_without_another_request():
    class Captcha:
        async def evaluate(self, *args):
            return {"captcha": True}

    with pytest.raises(p.Stop, match="CAPTCHA"):
        await p.observe(Captcha(), 10, p.Network(1))


def test_separate_observations_of_tariffs():
    first = dict(parsed(), category="1", category_url=CAT.url, page=1, observed_at="1")
    newer = dict(
        first,
        retail="519.00",
        gold=None,
        observed_tariffs=["retail"],
        category="2",
        observed_at="2",
    )
    result = p.consolidate([first, newer])
    assert result["gold"] == "502.00" and result["retail"] == "519.00"
    assert result["price_conflicts"] == {"retail": ["517.00", "519.00"]}
    assert result["categories"] == ["1", "2"]
    withdrawn = dict(newer, retail=None, observed_tariffs=["retail", "gold"])
    assert p.consolidate([first, withdrawn])["gold"] is None
