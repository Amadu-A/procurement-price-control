# tests/test_ridan_special.py
"""Синтетические проверки прайсов Ридан без коммерческих документов и сети."""

from pathlib import Path

import pytest
from openpyxl import Workbook

from app.infrastructure.sources.ridan.special import parse
from app.infrastructure.sources.ridan.special_commercial import _formula
from app.infrastructure.sources.ridan.special_cottage import _attributes
from app.infrastructure.sources.ridan.special_drives import _details, _overload
from app.infrastructure.sources.ridan.special_heat import floor_row
from app.infrastructure.sources.ridan.special_ic import ic_row, layout
from app.infrastructure.sources.ridan.special_pdf import _grid


def test_pl01r_actual_merge_boundaries(tmp_path: Path):
    path = tmp_path / "book.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Гайки"])
    sheet.append(
        [
            "Тип",
            "Кодовый номер",
            "Входной патрубок",
            None,
            "Выходной патрубок",
            None,
            "Цена, у.е. за 1 шт",
        ]
    )
    sheet.append([None, None, "Тип", "Размер, дюйм", "Тип", "Размер, дюйм", "Без НДС", "С НДС 22%"])
    for i, formula in enumerate(("=ROUND(G4*1.22,2)", "=G5*1.2", "=G6*1.22", "=A1+2"), 4):
        sheet.append(
            [
                "Гайка",
                f"000X{i}R",
                "Врезка" if i == 4 else None,
                "1/4",
                "Выход",
                "3/4",
                10.23,
                formula,
            ]
        )
    for ref in ("A1:H1", "A2:A3", "B2:B3", "C2:D2", "E2:F2", "G2:H2", "C4:C5"):
        sheet.merge_cells(ref)
    sheet["H6"] = 12.4806
    book.save(path)
    lines = parse("commercial", path)["rows"]
    assert len(lines) == 4
    a, b, c, d = lines
    assert a["gross"] == "12.48" and a["unit"] == "шт"
    assert a["raw"]["gross_cached"] is None and a["raw"]["recalculated"]
    assert b["status"] == "conflict" and b["gross"] == "12.276"
    assert c["status"] == "numeric" and not c["raw"]["formula"]
    assert d["status"] == "missing" and d["gross"] is None
    labels = {p["name"]: p for p in b["params"]}
    assert labels["Входной патрубок / Тип"]["source"].endswith("!C4")
    assert labels["Выходной патрубок / Тип"]["value"] == "Выход"
    assert not any(p["value"] == "Врезка" for p in c["params"])


@pytest.mark.parametrize(
    "expression", ("=H1*1.2", "=G3*1.2", "=[file]G4*1.2", "=SUM(G4)", "=ROUND(G4*1.2,999)")
)
def test_unknown_formula_is_not_executed(expression):
    assert _formula(expression, "G4", "42.12") is None


@pytest.mark.parametrize("symbol", ("x", "х", "×"))
def test_rf_order_of_axes(symbol):
    assert [
        p["value"] for p in _details("В×Ш×Г, мм", symbol.join(("430,5", "95", "130")), "D4")
    ] == ["430.5", "95", "130"]


def test_rf_review_and_pump_modes():
    args = [
        {"name": "Номинальный выходной ток", "value": "10"},
        {"name": "Ток перегрузки", "value": "15"},
        {"name": "Перегрузочная способность", "value": "120%"},
    ]
    raw = {}
    _overload(args, raw)
    assert raw["review"] and args[-1]["value"] == "120%" and not args[-1]["comparable"]
    powers = _details("Мощность Р1, Вт", "30/45/60", "A2")
    assert len({p["name"] for p in powers}) == 3 and [p["value"] for p in powers] == [
        "30",
        "45",
        "60",
    ]


def test_cottage_name_is_not_a_cross_reference():
    model, params = _attributes("A-123 привод, 24V, NC норм. закрытый, соединение М30х1,5", "C6")
    assert model == "A-123"
    assert {p["value"] for p in params} == {"24", "NC норм. закрытый", "М30х1,5"}


def test_ic_voltage_belongs_to_single_order_column():
    matrix = [
        [
            "Присоединение",
            "Код для заказа с катушкой",
            "Код для заказа с катушкой",
            "Цена, у.е. без НДС",
        ],
        ["Присоединение", "230 В, 50 Гц", "24 В пост. ток", "Цена, у.е. без НДС"],
        ["G ½", "042A001R", "042A002R", "83,37"],
    ]
    block = layout(matrix, False)
    rows = [
        ic_row(matrix[-1], block, col, 1, 3, {}, False, "Клапан", [], None)[0]
        for col in block["codes"]
    ]
    assert [r["net"] for r in rows] == ["83.37", "83.37"]
    assert [r["params"][0]["value"] for r in rows] == ["230 В, 50 Гц", "24 В пост. ток"]


def test_kit_component_and_price_geometry():
    rows = [
        ["Артикул", "Состав комплекта", "Наименование", "Цена руб с НДС"],
        ["000A01R", "001B01R – 1 шт.", "Блок", "1 010,25"],
        ["000A02R", "001B04R – 2 шт.", "Блок", None],
        ["000A03R", "001B08R – 1 шт.", "Блок", ""],
    ]
    boxes = [[(j, i, j + 1, i + 1) for j in range(4)] for i in range(4)]
    boxes[1][3] = (3, 1, 4, 3)
    boxes[2][3] = None
    grid = _grid(rows, boxes)
    assert grid[2][3] == "1 010,25" and grid[3][3] == ""
    row, links = ic_row(grid[2], layout(grid, True), 0, 1, 3, {}, True, "Комплекты", [], None)
    assert row["rub"] == "1010.25" and row["code"] == "000A02R"
    assert links[0]["to_code"] == "001B04R" and links[0]["quantity"] == 2


def test_cable_length_and_power_are_not_a_tariff():
    group = "КАБЕЛИ НАГРЕВАТЕЛЬНЫЕ"
    row = floor_row(["021B0110R", "Кабель отрезной 300 м 12 Вт/м 230 В", "1 430"], group, 4, 2, {})
    assert row["rub"] == "1430" and row["raw"]["unknown_basis"] and row["unit"] is None
    assert {p["unit"] for p in row["params"]} == {"м", "Вт/м", "В", None}
    special = floor_row(["спец. код", "Шкаф управления КСО", "по запросу"], "ШКАФЫ", 4, 10, {})
    assert special["code"] is None and special["rub"] is None and special["status"] == "on_request"
