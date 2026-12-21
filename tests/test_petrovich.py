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
from app.domain.specification_quantities import order_units
from app.infrastructure.sources import petrovich as p

FIXTURES = Path(__file__).parent / "fixtures" / "petrovich"
CARD = (FIXTURES / "603758.html").read_text(encoding="utf-8")
PAGES = (FIXTURES / "pagination-minimal.html").read_text(encoding="utf-8")
CAT = p.Category("12106", "Трубы", p.MOSCOW + "catalog/12106/", ("Трубы",))


def parsed(card=CARD):
    return p.item(html.fromstring(card))


def sample(card=CARD):
    return p.row(
        dict(parsed(card), category_path=CAT.path),
        1,
        dict(price_region="Москва"),
    )


def test_fixture():
    product = parsed()
    assert product["code"] == "603758"
    assert product["name"] == "Труба профильная 40х20х2 мм 3 м"
    assert product["url"] == "https://moscow.petrovich.ru/product/603758/"
    assert product["unit"] == "шт." and product["unit_label"] == "За штуку"
    assert product["price_quantity"] == "1"
    assert product["retail"] == "502.00"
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
    assert parsed(CARD.replace(">502<", ">1 234 567,89<"))["retail"] == "1234567.89"


def test_one_public_price_outside_agreements():
    data = sample()
    assert data["values"]["listed_price"] == data["values"]["retail_price"] == "502.00"
    assert data["values"]["price_flags"] == {"retail_price": "numeric"}
    assert data["values"]["is_available_in_source"]
    assert data["raw"]["availability"] is True
    terms = data["raw"]["source_terms"]
    assert terms["retail_only"] is True
    assert not {"additional_prices", "conditional_tariff"} & terms.keys()
    offer = dict(data["values"], source_terms=terms, purchase_price_field="retail_price")
    context = dict(tax_comparison_mode="with_vat")
    for recipient in (None, uuid4()):
        tariff = source_tariffs(offer, {**context, "organization_guid": recipient})
        assert tariff[0].amount == Decimal("502") and tariff[2] == "retail"
    # Изменение меньшего по кеглю вторичного значения не влияет на исходную строку.
    assert sample(CARD.replace(">517<", ">701<")) == data


def price(key, amount, attrs=""):
    return (
        f'<span data-test="product-{key}-price" {attrs}>'
        f'<span class="price-r__text">{amount}</span> ₽</span>'
    )


def synthetic(prices, unit="штуку", params="", avail="available"):
    return (
        '<div data-item-code="000123">'
        '<a data-test="product-link" href="/product/000123/">'
        '<span data-test="product-title">Лист 3 м</span></a>'
        f'<div data-test="remains" data-availability="{avail}"></div>'
        f'<div data-test="product-description">{params}</div>'
        f'<div data-test="price-type-text">Цена за {unit}</div>'
        f"<div>{prices}</div></div>"
    )


@pytest.mark.parametrize(
    "old",
    [
        "<s>{}</s>",
        "<del>{}</del>",
        '<div style="text-decoration: line-through">{}</div>',
        '<div data-line-through="true">{}</div>',
        '<div data-line-through-only-digits="true">{}</div>',
        '<div data-ppc-struck="true">{}</div>',
    ],
)
def test_action_price_not_old_amount_or_saving(old):
    promo = price("gold", "1 125")
    strike = old.format(price("retail", "1 202"))
    saving = '<div data-test="product-benefit"><span class="price-r__text">77</span> ₽</div>'
    for prices in (promo + strike + saving, saving + strike + promo):
        assert parsed(synthetic(prices))["retail"] == "1125.00"


@pytest.mark.parametrize(
    ("main", "minor"),
    [("350", "370"), ("490", "410")],
)
def test_prominence_is_independent_of_amount_or_order(main, minor):
    big = price("gold", main, 'data-ppc-font-size="24" data-ppc-weight="700"')
    small = price("retail", minor, 'data-ppc-font-size="16"')
    for prices in (big + small, small + big):
        assert parsed(synthetic(prices))["retail"] == main + ".00"


@pytest.mark.parametrize("amount", ["440", "2 440", "314", "2 240", "694"])
def test_single_displayed_amount_uses_public_terms(amount):
    active = price("gold", amount)
    assert parsed(synthetic(active))["retail"] == amount.replace(" ", "") + ".00"
    hidden = price("retail", "900", 'data-ppc-hidden="true"')
    assert parsed(synthetic(active + hidden))["retail"] == amount.replace(" ", "") + ".00"


@pytest.mark.parametrize(
    "caption",
    [
        "Только по карте",
        "С картой «Петрович»",
        "Для владельцев карты",
        "Для держателей клубной карты",
        "При покупке от 10 шт.",
    ],
)
def test_conditional_is_not_public(caption):
    personal = f"<div>{caption}{price('gold', '105')}</div>"
    retail = price("retail", "121")
    assert parsed(synthetic(personal + retail))["retail"] == "121.00"
    for prices in (personal, '<p data-test="product-no-price">По запросу</p>'):
        data = sample(synthetic(prices))
        values = data["values"]
        assert values["is_available_in_source"] and values["price_flags"] == {
            "retail_price": "missing"
        }
        assert values["listed_price"] is None and values["retail_price"] is None
        with pytest.raises(PriceUnavailable):
            source_tariffs(values, dict(tax_comparison_mode="with_vat"))
    unavailable = sample(synthetic("", avail="unavailable"))
    assert not unavailable["values"]["is_available_in_source"]


def test_price_labels_and_discounts_do_not_leak_into_rows():
    offer = price("gold", "290", 'data-ppc-font-size="22"')
    regular = price("retail", "350", 'data-ppc-font-size="18"')
    label = "<div>Цена по промокоду TEST123</div>"
    url = "/product/000123/"
    html_with_promo = synthetic(label + offer + regular).replace(url, url + "?ref=TEST123#item")
    assert sample(html_with_promo) == sample(synthetic(regular))
    hidden = label.replace("<div>", "<div hidden>")
    assert parsed(synthetic(hidden + offer + regular))["retail"] == "290.00"
    benefit = '<div data-test="product-benefit"><span class="price-r__text">60</span> ₽</div>'
    assert parsed(synthetic(offer.replace(" ₽", benefit + " ₽")))["retail"] == "290.00"


def test_bad_price_or_markers_fail_instead_of_overwriting():
    for damaged in (
        CARD.replace("price-r__text", "unknown"),
        CARD.replace(">603758<", ">12<"),
        CARD.replace("product-title", "x"),
        CARD.replace(">502<", ">517 87<"),
        synthetic(price("gold", "450") + price("retail", "470")),
        synthetic(price("retail", "470", 'data-ppc-hidden="true"')),
        synthetic(""),
    ):
        with pytest.raises(SourceFormatError):
            parsed(damaged)


def test_units_and_packaging():
    prices = price("gold", "600")
    params = "<span>Количество в упаковке:</span> 10 шт.<br>"
    packaged = sample(synthetic(prices, "упаковку", params))
    values = packaged["values"]
    assert (values["price_quantity"], values["price_unit"], values["pack_quantity"]) == (
        "1",
        "упак.",
        "10",
    )
    offer = {**values, "source_terms": packaged["raw"]["source_terms"]}
    units = order_units(dict(quantity="12", unit="шт."), offer)
    assert units.quantity == 2 and units.actual == 20
    explicit = parsed(synthetic(prices, "100 метров"))
    assert explicit["price_quantity"] == "100" and explicit["unit"] == "м"
    for unknown in ("", "условная единица", "0 шт."):
        row = sample(synthetic(prices, unknown))
        assert row["raw"]["source_terms"]["unconfirmed_price_unit"]
        with pytest.raises(PriceUnavailable):
            order_units(dict(quantity=1, unit="шт."), row["values"])


def test_inactive_unit_does_not_influence_price():
    active = '<div data-test="product-units-1" data-tab-active="true">кв. м</div>'
    other = '<div data-test="product-units-2" data-tab-active="false">упаковку</div>'
    prices = (
        '<div data-test="product-units-1-content" data-tab-active="true">'
        + price("main", "100")
        + '</div><div data-test="product-units-2-content" data-tab-active="false">'
        + price("main", "970", 'data-ppc-font-size="38"')
        + "</div>"
    )
    product = parsed(synthetic(active + other + prices, unit=""))
    assert product["unit"] == "м²" and product["retail"] == "100.00"
    ambiguous = active + other.replace("false", "true")
    unclear = sample(synthetic(ambiguous + prices, unit=""))
    assert unclear["raw"]["source_terms"]["unconfirmed_price_unit"]
    assert unclear["values"]["price_unit"] is None


def test_product_url_and_raw_values():
    params = (
        "<span>Артикул производителя:</span> 000-012<br>"
        "<span>Бренд:</span> Сталь<br>"
        "<span>Параметр поставщика:</span> <span>2,5</span> мм<br>"
        "<span>Параметр поставщика:</span> 3 мм<br>"
    )
    product = synthetic(price("retail", "53"), params=params)
    for prefix in ("/", "", p.MOSCOW):
        row = sample(product.replace("/product/", prefix + "product/"))
        assert row["values"]["info_url"] == p.MOSCOW + "product/000123/"
        assert row["values"]["mpn"] == "000-012" and row["values"]["brand"] == "Сталь"
        assert [v["raw"] for v in row["raw"]["param"][-2:]] == [
            "Параметр поставщика: 2,5 мм",
            "Параметр поставщика: 3 мм",
        ]
    for invalid in (
        "http://moscow.petrovich.ru/product/000123/",
        "https://spb.petrovich.ru/product/000123/",
        "https://moscow.petrovich.ru@localhost/product/000123/",
        "/product/123/",
        "/catalog/../product/000123/",
    ):
        with pytest.raises(SourceFormatError):
            parsed(product.replace("/product/000123/", invalid))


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
        active = dict(p.profile({}), refresh_interval_hours=168)
        got = next_check(active, start + timedelta(seconds=offset), "Europe/Moscow")
        assert got == start + timedelta(days=7 if offset >= 0 else 0)


def test_boundaries():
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
    parent = p.Category("1", "Сталь", p.MOSCOW + "catalog/1/", ("Сталь",), True)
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


def test_duplicate_keeps_observation_time_and_price_basis():
    first = dict(parsed(), category="1", category_url=CAT.url, page=1, observed_at="1")
    newer = dict(
        first,
        retail="519.00",
        category="2",
        observed_at="2",
        category_url=p.MOSCOW + "catalog/2/",
    )
    result = p.consolidate([first, newer])
    assert result == p.consolidate([newer, first])
    assert result["retail"] == "519.00" and result["observed_at"] == "2"
    entries = result["price_conflicts"]["retail"]
    assert [e["amount"] for e in entries] == ["502.00", "519.00"]
    assert [e["observed_at"] for e in entries] == ["1", "2"]
    assert entries[-1]["url"] == newer["category_url"]
    assert result["categories"] == ["1", "2"]
    assert "price_conflicts" not in p.consolidate([first, first])
    assert p.consolidate([first, dict(newer, retail=None)])["retail"] is None
    by_metre = dict(newer, retail=first["retail"], unit="м", unit_label="За метр")
    basis = p.consolidate([first, by_metre])
    assert [e["unit"] for e in basis["price_conflicts"]["retail"]] == ["шт.", "м"]
    assert basis["unit"] == "м" and basis["unit_label"] == "За метр"


def test_duplicates_include_data_from_each_complete_category():
    prices = price("main", "76")
    distinct = "<span>Особенность:</span> Нержавеющая сталь<br>"
    shared = "<span>Форма:</span> Плоская<br>"
    first = dict(
        parsed(synthetic(prices, params=distinct + shared)),
        category="1",
        category_url=p.MOSCOW + "catalog/1/",
        page=3,
        observed_at="1",
    )
    second = dict(
        parsed(synthetic(prices, params=shared, avail="unknown")),
        category="2",
        category_url=p.MOSCOW + "catalog/2/",
        page=1,
        observed_at="2",
    )
    result = p.consolidate([second, first])
    assert "price_conflicts" not in result
    assert len(result["locations"]) == 2 and result["availability"] is None
    assert [v["name"] for v in result["param"]] == ["Форма", "Особенность"]
