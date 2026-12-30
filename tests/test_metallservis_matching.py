# tests/test_metallservis_matching.py
"""Исполнения одной строки прайса и повторная проверка перед расчётом."""

from datetime import date
from decimal import Decimal

import pytest

from app.domain.specification_inputs import prepare
from app.domain.specification_prices import choose_price
from app.domain.specification_variants import shortlist
from app.domain.structured_matching import evaluate
from app.infrastructure.database.imports import price_record
from app.infrastructure.sources.metallservis.edition import _collect

CTX = dict(date=date(2026, 12, 30), tax_comparison_mode="estimate", comparison_currency="RUB")


def items(series, group, primary, second, header, unit):
    row = dict(
        primary=primary,
        secondary=second,
        tokens=second.split(";"),
        group=group,
        header=header,
        unit=unit,
        display=f"{group} {primary}",
        price="1250",
        address="A7",
        price_address="D7",
        block="A6",
        group_address="A5",
        side="left",
        page=1,
        sheet="Лист",
        continued=[],
    )
    info = dict(
        key=series,
        catalog=series,
        filename="sample.xls",
        url="https://test.local/price.zip",
        book_time="2026-12-28T10:00:00+03:00",
    )
    return _collect({"rows": [row]}, info, None, 100)


def run(name, unit, products):
    cards = {}
    offers = {}
    for product in products:
        detail = product["source_details"]
        terms = detail["metallservis"]
        k = terms["variant"]
        source = dict(name=detail["name"], id=k, metallservis=detail)
        cards[k] = dict(name=detail["name"], common=[], provenance={}, offer_facts=[source])
        offers[k] = dict(
            price_record(product["values"], "price_list"),
            source_terms=terms,
            source_details=detail,
            supplier_id="s",
            supplier_name="МС",
            offer_id=k,
            offer_version_id="v",
            price_date=CTX["date"],
        )
    row = dict(name=name, unit=unit, quantity=2, article="", note="", brand="")
    feature = prepare(row, [])
    result, report = evaluate(row, feature, [(k, 1) for k in cards], cards)
    options = shortlist(dict(feature, candidates=report))
    return result, options, row, offers


@pytest.mark.parametrize(
    ("name", "unit", "book", "key", "total"),
    [
        (
            "Лист Г/К Ст3 4 мм",
            "т",
            ("listovojprokat", "СТАЛЬ ЛИСТОВАЯ Г/К", "Ст3", "2;4;14", ["Марка", "толщина"], "т"),
            "4",
            "2500",
        ),
        (
            "Труба ВГП Ду15 стенка 2 мм",
            "теор.т",
            (
                "truby",
                "ТРУБЫ ВОДОГАЗОПРОВ.",
                "ДУ 15 черн",
                "2,8;2",
                ["Диаметр", "стенка"],
                "теор.т",
            ),
            "2",
            "2500",
        ),
        (
            "Труба профильная 30x20x1,2 мм",
            "т",
            (
                "truby",
                "ТРУБЫ ЭЛЕКТРОСВАРНЫЕ ПРЯМОУГ",
                "30x20",
                "1,5;1.2",
                ["Размер", "стенка"],
                "т",
            ),
            "1.2",
            "2500",
        ),
        (
            "Труба 6×0,8 Ст10",
            "т",
            ("truby", "ТРУБЫ Х/Д", "6 Ст10", "0,8;0,9", ["Размер, марка", "стенка"], "т"),
            "0,8",
            "2500",
        ),
        (
            "Анкер забивной 10×40 мм",
            "шт",
            (
                "krepezh",
                "Анкерная техника",
                "Анкер забивной 10",
                "30;40",
                ["Наим.,Диаметр", "длина"],
                "тыс.шт",
            ),
            "40",
            "2.5",
        ),
        (
            "Анкер забивной 10×40 мм",
            "тыс. шт.",
            (
                "krepezh",
                "Анкерная техника",
                "Анкер забивной 10",
                "30;40",
                ["Наим.,Диаметр", "длина"],
                "тыс.шт",
            ),
            "40",
            "2500",
        ),
        (
            "Круг Ст3 диаметр 12 мм",
            "т",
            ("kachestvst", "СТАЛЬ СОРТ КОНСТР КРУГ", "Ст3", "10;12", ["Марка", "диаметр"], "т"),
            "12",
            "2500",
        ),
    ],
)
def test_one_exact_variant(name, unit, book, key, total):
    result, options, row, offers = run(name, unit, items(*book))
    assert result[0] == key and [pid for pid, _ in options] == [key]
    assert Decimal(choose_price(row, [offers[key]], {}, CTX)["total"]) == Decimal(total)
    for k, offer in offers.items():
        if k != key:
            assert (
                choose_price(row, [dict(offer, technical_match={"manual_only": True})], {}, CTX)
                is None
            )


@pytest.mark.parametrize(
    "name", ["Труба Ду15", "Труба 15×2 мм", "Труба ДУ15 стенка 8 мм", "Труба Ду20 стенка 2 мм"]
)
def test_nominal_is_not_outer_and_missing_wall_is_not_exact(name):
    tube = items("truby", "ТРУБЫ ВОДОГАЗОПРОВ.", "ДУ 15 черн", "2", ["Диаметр", "стенка"], "теор.т")
    result, options, row, offers = run(name, "теор.т", tube)
    assert result is None and not choose_price(row, list(offers.values()), {}, CTX)
    if name == "Труба Ду15":
        assert options and options[0][1]["requires_confirmation"]
