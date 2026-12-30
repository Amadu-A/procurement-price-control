# tests/test_ridan_drawer.py
"""Карточка Ридан отделяет коммерческий выбор от доказательств, архива и состава."""

from urllib.parse import urlsplit

import pytest
from lxml import html
from playwright.sync_api import expect

from app.presentation import web
from tests.test_specification_browser import chromium  # noqa: F401


def _render(*, valuation=None, **options):
    source_url = "https://ridan.ru/files/catalog.zip"
    current = dict(
        name="Комплект с датчиком <тест>",
        code="001А",
        model="TR 1",
        group="Комплекты / Приборы",
        section="Тепловая автоматика",
        url=source_url,
        filename="catalog.zip",
        file="price_01.xlsx",
        price_date="2026-09-14",
        page=24,
        sheet="3.1",
        row=276,
        cell="J276:K276",
        availability="наличие требует уточнения",
        discount="Группа A",
        unit="шт",
        pack="10",
        net="23.005",
        gross="28.07",
        vat_rate="22",
        pack_net="230.05",
        pack_gross="280.7",
        min_order="10",
        min_stock="20",
        stock_program="под заказ",
        original_currency="у.е.",
        pdf_url="https://ridan.ru/files/price.pdf",
        pdf_net="23.01",
        pdf_gross="2.00",
        pdf_availability="поставка по спецзаказу",
        warnings=["Опечатка в PDF"],
        price_kind="numeric",
    )
    old = dict(filename="Архив.pdf", price_date="2026-05-01", rub="1931.765", history=True)
    links = [
        dict(kind="component", from_code="001А", to_code="K-05", quantity=2),
        dict(kind="alternative", from_code="A0", to_code="A1", comment="Уточнить исполнение"),
    ]
    terms = dict(current, ridan=True, tariffs=[current, old], links=links)
    terms.update(options)
    offer = dict(
        id="item",
        sku=terms.get("code"),
        source_kind="xlsx",
        terms_source_terms=terms,
        terms_available_quantity=8,
        terms_vat_rate=None,
        terms_lead_time_days=None,
        terms_pack_quantity=None,
        quote=dict(
            amount=28.07,
            label="Цена по прайсу",
            currency="у.е.",
            secondary=None,
            valuation=valuation,
        ),
        prices=[{}, dict(field="other", amount=11, label="Запасной путь", currency="RUB")],
        product_url=terms["url"],
    )
    return web.templates.get_template("product_drawer.html").render(
        detail=dict(id="id", name="Контрольный товар", attributes={}),
        supplier_groups=[dict(name="Ридан", offers=[offer], history=[offer])],
        articles=[],
        operator=False,
    )


def test_current_valuation_displays_coefficient_and_original_denominations():
    body = _render(
        valuation=dict(
            original="23.005",
            original_currency="у.е.",
            currency="EUR",
            day="2026-12-10",
            effective="2026-12-09",
            rate="98.25",
            coefficient="1.05",
            url=None,
            vat_mode="excluded",
        )
    )
    text = " ".join(html.fromstring(body).text_content().split())
    assert "23,01 у.е. без НДС" in text
    assert "98,25 ₽/EUR от 09.12.2026" in text
    assert "10.12.2026" in text and "1,05" in text


def test_tariff_sources_and_archives_are_disclosures():
    body = _render()
    page = html.fromstring(body)
    assert len(page.xpath("//article")) == 1
    [basis, links] = page.xpath("//section[@data-offer-id]/details")
    assert not page.xpath("//details[@open]")
    text = " ".join(basis.text_content().split())
    assert "Комплект с датчиком &lt;тест&gt;" in body
    for value in (
        "14.09.2026",
        "стр. 24",
        "лист 3.1",
        "J276:K276",
        "price_01.xlsx",
        "Группа A",
        "23,01",
        "230,05",
        "280,70",
        "Курс условной единицы не подтверждён",
        "1 931,77",
        "01.05.2026",
        "Архивная",
        "поставка по спецзаказу",
        "Опечатка в PDF",
    ):
        assert value in text
    assert "23.005" in basis.xpath(".//data/@value")
    link_text = " ".join(links.text_content().split())
    assert "K-05 · 2 шт." in link_text and "A0 → A1" in link_text
    assert "В наличии" not in body and "скидка не подтверждена" in body
    assert "Запасной путь" not in body
    assert all(url.startswith("https://ridan.ru/") for url in page.xpath("//article//a/@href"))
    assert not page.xpath("//article//a[not(@rel='noopener noreferrer')]")


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://ridan.ru.bad.invalid/",
        "http://ridan.ru/",
        "https://ridan.ru@bad.invalid/x",
        "//ridan.ru/",
        "https://ridan.ru/\ntext",
    ],
)
def test_untrusted_evidence_and_footer_urls_are_inert(url):
    body = _render(tariffs=[], url=url, pdf_url=url, warning="<script>test</script>")
    page = html.fromstring(body)
    assert not page.xpath("//article//a|//script")
    assert "&lt;script&gt;" in body and "catalog.zip" in body


@pytest.mark.parametrize(
    ("kind", "label"),
    [
        ("conflict", "Расхождение цен"),
        ("on_request", "Цена по запросу"),
        ("blocked", "Цена не применяется"),
        ("missing", "Цена не указана"),
    ],
)
def test_unavailable_price_does_not_display_fallback_as_quote(kind, label):
    page = html.fromstring(_render(price_kind=kind, tariffs=[]))
    [quote] = page.xpath("//div[@class='catalog-quote']")
    assert label in quote.text_content()
    assert not quote.xpath(".//*[contains(@class,'catalog-amount')]")


def test_documents_open_by_keyboard_without_external_requests(chromium):  # noqa: F811
    body = f'<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/static/style.css">{_render()}'
    calls = []

    def serve(route):
        address = urlsplit(route.request.url)
        if address.hostname == "prices.test" and address.path.startswith("/static/"):
            return route.fulfill(path=web.WEB / address.path.lstrip("/"))
        if address.hostname == "prices.test" and address.path == "/":
            return route.fulfill(body=body, content_type="text/html; charset=utf-8")
        calls.append(route.request.url)
        return route.abort()

    tab = chromium.new_page(viewport={"width": 390, "height": 780})
    try:
        tab.route("**/*", serve)
        tab.goto("http://prices.test/")
        toggle = tab.get_by_text("Прайсы Ридан и условия цены")
        exact = tab.locator('data[value="23.005"]')
        expect(exact).to_be_hidden()
        toggle.press("Enter")
        expect(exact).to_be_visible()
        expect(exact).to_have_text("23,01")
        toggle.press("Space")
        expect(exact).to_be_hidden()
        assert not calls
    finally:
        tab.close()
