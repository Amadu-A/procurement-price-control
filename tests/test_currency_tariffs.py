# tests/test_currency_tariffs.py
"""Регрессии по валюте конкретного тарифа и запуску на сохранённом бюллетене."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.domain import currency
from app.domain.pricing import estimate
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database import currencies as fx
from app.infrastructure.database.catalog import Catalog, CurrentPrices, price_options
from app.infrastructure.sources import cbr_rates as cbr
from tests.test_cbr_rates import CTX, DAY, URL, XML, snap
from tests.test_pump_books import electropompa_book, parse
from tests.test_specification_pricing import offer, price_rule, query

G = "price_with_vat"
F = "retail_price"


def client(**kw):
    return offer(
        **{
            "price_with_vat": D("2029.26"),
            "retail_price": D("69.43"),
            "currency": "USD",
            "source_terms": dict(
                unconfirmed_client_prices=True,
                currency_by_field={G: "USD", F: "EUR"},
                price_labels={G: "Акция для клиента с НДС", F: "Розничная цена"},
                vat_by_field={G: "included", F: "unknown"},
            ),
            "price_status": "numeric",
            "price_date": DAY,
            "product_unit": "шт.",
            **kw,
        }
    )


def test_error_in_one_cell_keeps_other_price(settings, tmp_path):
    book = electropompa_book()
    sheet = book.active
    sheet["F11"] = 0
    sheet["G12"].number_format = "0.00 [$€-1] [$$-C09]"
    sheet["F13"] = "=1/0"
    sheet["G13"] = 42
    sheet["G13"].number_format = "0.00 [$€-1]"
    doc = parse(settings, tmp_path, book, "electropompa")
    records = {r["row"]: r["raw"]["source_terms"]["currency_by_field"] for r in doc.rows}
    assert records[11] == {G: "USD"}
    assert records[12] == {F: "EUR"}
    assert records[13] == {G: "EUR"}


def test_cell_currency_and_client_restrictions():
    original = client()
    row = currency.evaluate(original, DAY, snap(eur="100"))
    g, f = price_options(row)
    assert (g["amount"], f["amount"]) == (D("182633.40"), D("6943.00"))
    assert g["currency"] == f["currency"] == "RUB"
    assert "Акция" in g["label"] and "Розничная" in f["label"]
    assert g["valuation"]["vat_mode"] == "included" and f["valuation"]["vat_mode"] == "unknown"
    assert "НДС не указан" in f["note"] and "USD" in g["note"] and "EUR" in f["note"]
    assert original[G] == D("2029.26") and original["source_terms"]["currency_by_field"][F] == "EUR"
    assert currency.evaluate(row, DAY, snap("99")) == row
    with pytest.raises(PriceUnavailable, match="для клиента"):
        price_offer(query("Насос"), row, [], CTX)
    assert estimate(D(1), "шт.", row, CTX, [])["goods_comparison"] is None
    other = offer(
        price_with_vat=D("200000"),
        retail_price=None,
        price_without_vat=None,
        listed_price=None,
        supplier_article=None,
        price_status="numeric",
    )
    assert Catalog.display_price({}, [dict(other, **row), other])["price_from"] is None


@pytest.mark.parametrize(("usd", "eur", "key"), [(None, "100", F), ("90", None, G)])
def test_missing_rate_does_not_change_other_tariff(usd, eur, key):
    projected = currency.evaluate(client(), DAY, snap(usd, eur))
    first, second = price_options(projected)
    assert first["currency"] == "RUB" and first["field"] == key
    assert second["currency"] == ("USD" if key == F else "EUR")
    assert second["amount"] == client()[second["field"]] and "Нет подтверждённого" in second["note"]


def test_new_supplier_per_field_and_fallback():
    raw = offer(
        price_with_vat=D("8000"),
        retail_price=D(40),
        currency="USD",
        source_terms=dict(
            currency_by_field={G: "RUB", F: "JPY", "Доплата": "USD"},
            additional_prices={"Доплата": "1.75"},
        ),
        price_status="numeric",
    )
    one = currency.evaluate(raw, DAY, snap())
    assert [(x["amount"], x["currency"]) for x in price_options(one)] == [
        (8000, "RUB"),
        (D("157.50"), "RUB"),
        (40, "JPY"),
    ]
    priced = price_offer(query("Запчасть"), one, [], CTX)
    assert priced["purchase_price"] == "8000.00" and "valuation" not in priced
    table = snap()
    table["rates"]["JPY"] = dict(unit="0.57", nominal=100, raw="57", effective=str(DAY))
    two = currency.evaluate(raw, DAY, table)
    assert two[G] == 8000 and two[F] == D("22.80")
    discounted = price_offer(query("Запчасть"), two, [price_rule()], CTX)
    assert discounted["purchase_price"] == "20.52" and discounted["valuation"]["currency"] == "JPY"
    assert discounted["source_field"] == F and not discounted["order_allowed"]
    contract = price_offer(
        query("Запчасть"),
        two,
        [price_rule(discount_type="fixed_price", currency="RUB", discount_value=D("16"))],
        CTX,
    )
    assert contract["purchase_price"] == "16.00" and "valuation" not in contract
    with pytest.raises(PriceUnavailable, match="дату"):
        price_offer(query("Запчасть"), two, [], dict(CTX, date=DAY + timedelta(days=1)))


def test_no_implicit_tax_or_unit():
    raw = offer(
        retail_price=None,
        price_without_vat=D("100"),
        listed_price=D("100"),
        vat_mode="excluded",
        currency="USD",
        price_status="numeric",
        parser_profile="efi_special",
        source_terms=dict(payment_note="1 у.е. равен 1 USD по курсу ЦБ на день оплаты"),
    )
    row = currency.evaluate(raw, DAY, snap())
    [item] = price_options(row)
    assert item["amount"] == 9000 and "без НДС" in item["note"] and "день оплаты" in item["note"]
    check = price_offer(query("Клапан"), row, [], CTX)
    assert (
        check["vat_basis"] == "without_vat"
        and check["vat_rate"] is None
        and not check["order_allowed"]
    )
    assert check["valuation"]["field"] == "price_without_vat"
    assert "payment_rate" in check["estimation_reasons"]
    with pytest.raises(PriceUnavailable):
        price_offer(query("Клапан"), row, [], dict(CTX, tax_comparison_mode="with_vat"))
    with pytest.raises(PriceUnavailable):
        price_offer(query("Клапан"), dict(row, price_unit=None, price_quantity=None), [], CTX)


def test_no_second_conversion_or_assumed_currency():
    personal = offer(
        currency="RUB",
        price_with_vat=D("839.04"),
        retail_price=None,
        price_status="numeric",
        source_terms=dict(
            original_price="19", original_currency="EUR", exchange_rate="92", discount_percent="52"
        ),
    )
    assert currency.evaluate(personal, DAY, snap()) is personal
    assert price_offer(query("Насос"), personal, [], CTX)["purchase_price"] == "839.04"
    assumed = dict(personal, source_terms=dict(currency_assumption="Нет валюты в счёте"))
    assert not currency.evaluate(assumed, DAY, snap())["currency"]
    with pytest.raises(PriceUnavailable):
        price_offer(query("Деталь"), assumed, [], CTX)
    unknown = dict(
        personal, currency=None, source_terms=dict(source_currency="у.е.", unconfirmed_price=True)
    )
    [entry] = price_options(currency.evaluate(unknown, DAY, snap()))
    assert not entry["currency"] and "условной единицы" in entry["note"]


def test_read_all_and_quarantine_broken_code():
    extra = b"<Valute><CharCode>JPY</CharCode><Nominal>100</Nominal><Value>57,10</Value></Valute>"
    invalid = extra.replace(b"JPY", b"CNY")
    xml = XML.replace(b"</ValCurs>", extra + invalid * 2 + b"</ValCurs>")
    data = cbr.parse(xml, DAY, URL)
    assert set(data.quotes) == {"USD", "EUR", "JPY"} and data.quotes["JPY"].unit == D("0.5710")


async def test_cached_day_for_whole_batch(monkeypatch):
    calls = []

    async def once(conn, day):
        calls.append(day)
        return snap()

    monkeypatch.setattr(fx, "rate_for", once)
    batch = CurrentPrices(None)
    batch.day = DAY
    await batch.current(offer())
    assert not calls
    for _ in range(75):
        assert (await batch.current(client()))[G] == D("182633.40")
    assert calls == [DAY]
