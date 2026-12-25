# tests/test_gazovik_payment.py
"""Границы полос, устойчивость идентичности и единая рублёвая оценка."""

from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.domain.currency import evaluate
from app.domain.gazovik import title
from app.domain.pricing import estimate
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database.source_conflicts import incoming_row
from app.infrastructure.database.supplier_sheet import verify_gas
from app.infrastructure.sources.gazovik import GazovikParser
from tests.test_specification_pricing import offer, priced, query

HEADER = "Регуляторы давления газа комбинированные RG/2MB производства MADAS"
PAYMENT = "Цены указаны в евро с НДС. Оплата в рублях по курсу ЦБ на момент оплаты."
DAY = date(2026, 12, 13)
RATE = dict(day=DAY.isoformat(), effective="2026-12-11", eur="90.00")
CONTEXT = dict(date=DAY, comparison_currency="RUB", tax_comparison_mode="estimate")


def book(offset=0):
    w = Workbook()
    sh = w.active
    sh.title = "MADAS_3"
    sh.append(["Точную цену уточняйте, указаны в евро!"])
    for _ in range(offset):
        sh.append([])
    sh.append([HEADER])
    sh.merge_cells(start_row=sh.max_row, end_row=sh.max_row, start_column=1, end_column=10)
    for dn, amount in [(65, 3094), (80, 3179)]:
        sh.append([dn, 4400, None, None, None, None, "RB08Z X60", amount])
    sh.append([PAYMENT])
    sh = w.create_sheet("РЕГУЛЯТОРЫ")
    sh.append(["Точную цену уточняйте"])
    sh["A2"] = "Регуляторы давления газа"
    sh["G2"] = "Регуляторы давления газа магистральные"
    sh.append(["РДГБ-6", None, None, None, 55, None, "РДУ-80-01", None, 80, None, 800])
    sh["G4"] = "Регуляторы давления газа комбинированные типа РДК"
    sh.append(["РДГБ-7", None, None, None, 56, None, "РДК-01", None, None, None, 57])
    return w


def content(offset=0):
    f = BytesIO()
    book(offset).save(f)
    return f.getvalue()


def test_lane_identity(tmp_path, settings):
    def run(offset):
        file = tmp_path / "registry.xlsx"
        file.write_bytes(content(offset))
        rows = GazovikParser(settings).parse_configured(file, {}, lambda *_: None).rows
        verify_gas(book(offset), rows)
        return rows

    items = run(0)
    assert [r["source_key"] for r in items] == [r["source_key"] for r in run(4)]
    assert len({r["source_key"] for r in items}) == 6
    for row, dn in zip(items[:2], (65, 80), strict=True):
        assert row["source_details"]["payment_cell"] == "A5"
        assert row["values"]["name"] == f"{HEADER} RB08Z X60 · Фланцевое, DN{dn}"
        assert incoming_row({"id": "s"}, "key", row)[1]["name"] == row["raw"]["name"]
    assert {r["raw"]["source_model"]: r["source_details"]["group_cell"] for r in items[2:]} == {
        "РДГБ-6": "A2",
        "РДГБ-7": "A2",
        "РДУ-80-01": "G2",
        "РДК-01": "G4",
    }


def test_phrase():
    for value in ("A · RG/2MB", "MADAS X00", "Регуляторы давления газа"):
        assert title(HEADER, value) == HEADER + " " + value
        assert title(None, value) == title("Цена с НДС, руб.", value) == value
        assert title(HEADER, title(HEADER, value)) == title(HEADER, value)
    raw = "Узел · " + HEADER.lower().replace(" ", "\n\xa0") + " · 002"
    assert title(HEADER, raw) == raw


def madas(amount=3094, **changes):
    return offer(
        **dict(
            dict(
                currency="EUR",
                retail_price=None,
                price_with_vat=Decimal(amount),
                price_status="numeric",
                listed_price=Decimal(amount),
                product_unit="шт.",
                source_details=dict(
                    profile="gazovik", sheet="MADAS_3", payment_cell="A5", rule="CBR_EUR_PAYMENT"
                ),
                source_terms=dict(supplier_note="Уточнить", payment_note=PAYMENT),
                cbr_rate=RATE,
            ),
            **changes,
        )
    )


def test_shared_estimate():
    result = priced([madas()], date=DAY)
    assert result["total"] == "556920.00" and result["purchase_price"] == "278460.00"
    assert result["is_estimated"] and not result["order_allowed"]
    assert result["valuation"]["effective"] == "2026-12-11"
    assert priced([madas(3179)], date=DAY)["purchase_price"] == "286110.00"
    assert (
        priced([madas(), offer(supplier_id="b", offer_id="other")], date=DAY)["supplier_id"] == "b"
    )
    line = estimate(Decimal(2), "шт.", madas(), CONTEXT, [])
    assert line["goods_comparison"] == Decimal(result["total"]) and line["missing"]
    view = evaluate(madas(), DAY, dict(RATE, eur="100"))
    assert view["price_with_vat"] == 309400 and result["valuation"]["rub"] == "278460.00"
    assert evaluate(madas(currency="RUB"), DAY, RATE)["listed_price"] == 3094
    paid = evaluate(madas(payment_date=DAY, payment_rate=dict(RATE, eur="95")), DAY, RATE)
    assert paid["source_terms"]["valuation"]["payment"]["rub"] == "293930.00"


@pytest.mark.parametrize(
    "rate",
    [None, dict(RATE, day="2026-12-11"), dict(RATE, effective="2026-12-14"), dict(RATE, eur="0")],
)
def test_unavailable_rate(rate):
    data = madas(cbr_rate=rate)
    assert evaluate(data, DAY, rate)["currency"] == "EUR"
    with pytest.raises(PriceUnavailable, match="Нет подтверждённого курса"):
        price_offer(query("Регулятор"), data, [], CONTEXT)
    with pytest.raises(PriceUnavailable, match="Валюта"):
        price_offer(query("Регулятор"), madas(source_details={}), [], CONTEXT)
    line = estimate(Decimal(2), "шт.", data, {**CONTEXT, "rates": {"EUR": {"value": 1}}}, [])
    assert line["goods_comparison"] is None


def test_gas_execution_agreement_requires_same_diameter():
    from app.domain.structured_matching import assess

    wanted = [
        dict(name="Исполнение", value="фланцевый", unit=None),
        dict(name="Условный проход", value="65", unit=None),
    ]

    def test_variant(execution, dn):
        own = [
            dict(name="Исполнение", value=execution, unit=None),
            dict(name="Условный проход", value=dn, unit=None),
        ]
        offer = dict(
            name=f"Регуляторы давления газа X · {execution}, DN{dn}",
            sheet_profile="gazovik",
            row_name=f"X · {execution}, DN{dn}",
        )
        return assess(
            query("Регулятор фланцевый DN65"),
            wanted,
            offer,
            own,
            own,
            set(),
            set(),
            "регулятор",
            False,
            article_match=True,
        )

    assert test_variant("Фланцевое", "65")["accepted"]
    assert not test_variant("Фланцевое", "80")["accepted"]
    assert not test_variant("Резьбовое", "65")["accepted"]
