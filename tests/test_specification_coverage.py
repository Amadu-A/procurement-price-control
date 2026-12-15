# tests/test_specification_coverage.py
"""Регрессия расширения выдачи, ценовых ориентиров, пересчёта и повторного Excel."""

from datetime import date
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.domain.specification_evidence import validate_row
from app.domain.specification_quantities import PriceUnavailable, order_units
from app.domain.specification_variants import compare
from app.infrastructure.specification_io import export, inspect_file
from app.presentation.specification_pricing_api import Options
from tests.test_specification_pricing import offer, query
from tests.test_structured_characteristics import assess_one


def parsed(name):
    return {f["name"]: f["value"] for f in validate_row(query(name), [])[0]}


@pytest.mark.parametrize(
    "size", ["М20х80", "M20x80", "М20×80", "М20 х 80", "M20 x 80 мм", "М20*80", "М20-6gх80.88"]
)
def test_metric_size_and_standard(size):
    f = parsed("Болт " + size + " ГОСТ7798—70")
    assert (f["Резьба"], f["Длина"], f["Стандарт"]) == ("М20", "0.08", "ГОСТ 7798-70")
    if "6g" in size:
        assert (f["Поле допуска резьбы"], f["Класс прочности"]) == ("6g", "8.8")


@pytest.mark.parametrize("size", ["3х1,5", "3x1.5", "3×1,5", "3 * 1.5", "3 х 1,50 мм²"])
def test_cable_independent_mark_and_dimensions(size):
    q = query("Провод КВВГнгLS " + size)
    assert parsed(q["name"])["Сечение жилы кабеля"] == "1.5"
    for other in ("ВВГнг-LS 3x1,5", "КВВГнг-LS 4x1,5", "КВВГнг-LS 3x2,5"):
        assert assess_one(q, "Кабель " + other)["pricing_eligibility"] == "excluded"


@pytest.mark.parametrize(
    "words",
    [
        "трехходовой для манометра",
        "трёхходовой под манометр",
        "3-х ходовой для установки манометра",
        "3-ходовой для подключения манометра",
        "3 ходовой для манометра",
    ],
)
def test_valve_purpose_and_pressure_sources(words):
    name = "Кран шаровой " + words + " DN 15 PN 25"
    q = query(name, brand="Aquasfera")
    facts = parsed(name)
    assert facts["Назначение"] == "для манометра" and facts["Число ходов крана"] == "3"
    a = assess_one(
        q,
        "Кран шаровой для манометра Aquasfera 1125-03 Ду15 Ру25",
        [("Номинальное давление", "25", "")],
    )
    assert a["evidence"]["Номинальное давление"] == dict(
        supplier_title=["25"], supplier=["25"], manufacturer=["40"]
    )
    assert a["pricing_eligibility"] == "reference_only" and not a["order_allowed"]
    assert assess_one(q, name.replace("25", "16"))["pricing_eligibility"] == "excluded"
    assert "Номинальное давление" not in parsed("Кран рабочее давление 16 бар")


def test_working_limit_does_not_overwrite_nominal_or_allow_replacement():
    q = query("Кран шаровой для манометра DN15 PN25")
    outcome = assess_one(q, "Кран шаровой для подключения манометра VALTEC VT.807.N.0404 Ду15 Ру25")
    assert outcome["evidence"]["Максимальное рабочее давление"]["manufacturer"] == ["16 бар"]
    assert outcome["evidence"]["Номинальное давление"]["supplier_title"] == ["25"]
    assert not outcome["accepted"] and outcome["pricing_eligibility"] == "excluded"


def test_coating_requires_complete_designation_and_mass_pack_is_not_piece():
    for part, standard in [("Гайка М20-6H.25", "5927-70"), ("Шайба А20.04.20", "11371-78")]:
        assert "Покрытие" not in parsed(part)
        assert parsed(part + " ГОСТ " + standard)["Покрытие"] == "нет"
    assert parsed("Гайка М20-6H.25")["Группа материала крепежа"] == "25"
    params = [
        dict(name="Фасовка", value="25", unit="кг"),
        dict(name="Фасовка", value="446", unit="шт"),
        dict(name="Тип фасовки", value="кг"),
    ]
    with pytest.raises(PriceUnavailable):
        order_units(
            query("Гайка М20"), offer(original_name="Гайка М20 25 кг", catalog_parameters=params)
        )
    with pytest.raises(PriceUnavailable):
        order_units(query("Болт М20"), offer(original_name="Болт М20 5 кг (примерно 21 шт.)"))


def test_piece_pack_requires_agreement_of_label_and_count():
    q = query("Гайка шестигранная М20-6H.25 ГОСТ 5927-70") | dict(quantity="32")
    name = "Гайка М20, 50 шт."
    params = [dict(name="Фасовка", value="50", unit="шт")]
    package = offer(original_name=name, price_unit="уп", catalog_parameters=params)
    units = order_units(q, package)
    assert (units.quantity, units.actual, units.surplus) == (1, 50, 18)
    with pytest.raises(PriceUnavailable):
        order_units(q, package | dict(original_name="Гайка М20, 40 шт."))
    match = assess_one(q, name, [("ГОСТ", "5927-70", ""), ("Материал", "углеродистая сталь", "")])
    assert match["pricing_eligibility"] == "excluded" and "execution" in match["confirmed_roles"]
    assert "13Х11Н2В2МФ" in str(match["reasons"])


def test_source_conflict_does_not_short_circuit_technical_check_or_override_mapper(tmp_path):
    name = "Болт с шестигранной головкой класс точности А М20х80 М20-6gх80.88 ГОСТ 7798-70"
    r = query(name) | {"quantity": "48"}
    item = {
        "index": 0,
        "Caption": name,
        "Quantity": 48,
        "Units": "шт.",
        "onec": {"name": "Болт М10-6gx80.88 ГОСТ 7805-70"},
        "matching": {"status": "manual"},
    }
    goods = "Болт с шестигранной головкой ГОСТ 7798–70 M20 x 80 мм"

    def check(grade):
        return assess_one(r, goods, [("Класс прочности", grade, "")])

    yes, no = check("8.8"), check("5.8")
    assert "strength" in yes["confirmed_roles"] and yes["source_conflicts"] and not yes["accepted"]
    assert (
        "5.8" in str(no["conflicting_characteristics"]) and no["pricing_eligibility"] == "excluded"
    )
    assert "budget" not in Options().model_dump()
    pairs = [("weak", no | dict(id="weak")), ("right", yes | dict(id="right"))]
    offers = {
        k: [
            offer(
                offer_id=k,
                original_name=goods,
                sku="200",
                card_model="0012",
                retail_price=Decimal("2" if k == "weak" else "619"),
            )
        ]
        for k, _ in pairs
    }
    for budget in (False, True):
        price = dict(
            total=None,
            offer_id=None,
            match_status="conflict",
            warnings=[],
            reason="Недостаточно подтверждения",
        )
        ctx = dict(Options(budget=budget).model_dump(), date=date.today())
        assert (
            compare(r, item, price, pairs, offers, [], {}, ctx, "https://catalog.example") == 29712
        )
        assert price["variants"][0]["product_id"] == "right" and not price["order_allowed"]
        assert len(price["mapper_conflicts"]) == 2 and "М10" in str(price["mapper_conflicts"])
        assert item["matching"]["status"] == "manual"
        assert price["total"] == ("29712.00" if budget else None)
        if budget:
            assert price["match_status"] == "conflict" and price["status"] == "reference"
    doc = {"items": [item | dict(pricing=price)]}
    previous = tmp_path / "source.json"
    for i in range(2):
        target = tmp_path / f"run{i}.xlsx"
        export(previous, doc, [2], target)
        previous = target
        source, ids = inspect_file(target, target.name, 10, 2**20)
        assert ids == [2] and source["items"][0]["Quantity"] == 48
        book = load_workbook(target)
        assert book.sheetnames.count("Варианты подбора") == 1 and book.active.max_column == 31
        assert book.active["I2"].comment.text.count("Только для бюджета") == 1
        assert book["Варианты подбора"]["B2"].value == 0
        assert book["Варианты подбора"]["F2"].value is None
        assert book["Варианты подбора"]["U2"].value == "0012"
        assert book["Варианты подбора"]["V2"].value == "200"
        book.close()
