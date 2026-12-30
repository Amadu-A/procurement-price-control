# tests/test_ridan_thermal.py
"""Регрессии по геометрии, слияниям ячеек и коммерческой сверке RP.HE."""

from io import BytesIO

import pymupdf
import pytest
from openpyxl import Workbook

from app.infrastructure.sources.ridan.thermal import (
    _align,
    _components,
    _edition,
    _repeated,
    _tariff,
    _terms,
)
from app.infrastructure.sources.ridan.thermal_books import parse_books
from app.infrastructure.sources.ridan.thermal_facts import description
from app.infrastructure.sources.ridan.thermal_pdf import Grid, Span, _join, _prices, _spans


def _xlsx(sheet: list, merge: tuple[str, ...] = ()) -> bytes:
    book = Workbook()
    ws = book.active
    ws.title = "1.1"
    for row in sheet:
        ws.append(row)
    for region in merge:
        ws.merge_cells(region)
    book.create_sheet("НДС")["A1"] = 1.22
    buf = BytesIO()
    book.save(buf)
    book.close()
    return buf.getvalue()


_NET = "Цена без НДС, у.е."
_GROSS = "Цена с НДС, у.е."


def test_new_header_rebinds_roles_without_filling_missing_status():
    first = ["Кодовый номер", "Тип", "Описание", "Группа скидок", _NET, _GROSS, "Наличие"]
    second = [
        "Описание",
        "Кодовый номер",
        "Группа скидок",
        "Кол-во в упаковке, шт.",
        "Тип",
        _NET,
        _GROSS,
    ]
    payload = _xlsx(
        [
            first,
            ["Новая группа", None, None, None, None, 0],
            ["001-X", "Реле", "Выносное", "R", 2.623, 3.20, 1],
            second,
            ["Новый раздел"],
            ["Датчик", "010-B", "K", 5, "G", 10.125, 12.36, 3],
            [None, "010-С", "K", 5, "C", 11.99, 14.63],
        ],
        ("A6:A7",),
    )
    rows, reports = parse_books({"prices/test.xlsx": payload})
    assert [r["code"] for r in rows] == ["001-X", "010-B", "010-С"]
    assert rows[0]["groups"] == ["Новая группа"]
    assert rows[0]["net"] == "2.623"
    assert rows[1]["cols"] == "FG" and rows[1]["pack"] == "5"
    assert rows[2]["fields"][0][:2] == ("Описание", "Датчик")
    assert [r["status"] for r in rows] == ["1", "3", None]
    assert reports[0]["inferred"] == 1
    assert reports[0]["sheets"][1]["vat_factor"] == "1.22"


def test_merged_request_has_separate_models_and_no_fictitious_code():
    header = [
        "Кодовый номер",
        "Тип",
        "Площадь одной пластины, м2",
        "DN, мм",
        "Группа скидок",
        _NET,
        _GROSS,
    ]
    payload = _xlsx(
        [
            header,
            ["по запросу", "А", 0.5, 50, "ABC", "по запросу", "по запросу"],
            [None, "Б", 0.6, 80],
        ],
        ("A2:A3", "E2:E3", "F2:F3", "G2:G3"),
    )
    rows, _ = parse_books({"prices/test.xlsx": payload})
    assert [r["fields"][0][1] for r in rows] == ["А", "Б"]
    assert all(not r["code"] and r["net"] is None and r["gross"] is None for r in rows)
    assert rows[1]["discount"] == "ABC"


@pytest.mark.parametrize("price", ["=E2*1.22", None, "искажение"])
def test_missing_cached_formulas_and_incomplete_pairs_fail_closed(price):
    header = ["Кодовый номер", "Тип", "Описание", "Группа скидок", _NET, _GROSS]
    with pytest.raises(ValueError):
        parse_books({"test.xlsx": _xlsx([header, ["A01", "Тип", "Описание", "Группа", 10, price]])})


def test_price_pair_reconciliation_requires_verified_contents():
    excel = dict(
        code="AB123",
        net="23.005",
        gross="28.07",
        sheet="12",
        row=8,
        cell="F8:G8",
        fields=[("Состав комплекта", "ABC — 1 шт. XYZ — 2 шт.", "B8")],
        discount="R",
        file="1.xlsx",
        status="3",
    )
    pdf = dict(
        code="AB123",
        net="23.01",
        gross="2.00",
        page=5,
        status="3",
        values=["XYZ — 2 шт. ABC — 1 шт.", "R"],
    )
    warnings = []
    links, same = _components(excel, pdf, warnings)
    assert same and [(link["to_code"], link["quantity"]) for link in links] == [
        ("ABC", 1),
        ("XYZ", 2),
    ]
    assert _tariff(excel, pdf, same, warnings) == "numeric" and "G8" in warnings[0]
    assert _tariff(excel, {**pdf, "gross": "28.07"}, same, []) == "numeric"
    assert _tariff(excel, {**pdf, "gross": "32.07"}, True, []) == "conflict"
    assert _tariff(excel, {**pdf, "status": "1"}, True, []) == "conflict"
    pdf["values"][0] = "XYZ — 1 шт. ABC — 1 шт."
    assert not _components(excel, pdf, [])[1]
    assert _tariff(excel, pdf, False, []) == "conflict"
    assert _tariff(excel, {**pdf, "gross": "28.07"}, False, []) == "conflict"


def test_supply_status_is_not_price_or_stock():
    excel = dict(status="1", pack="10", discount="V")
    pdf = dict(status="3", values=["V"])
    assert "требует уточнения" in _terms(excel, pdf, {"1": "склад"}, [])["availability"]
    assert _terms(excel, {**pdf, "status": None}, {"1": "склад"}, [])["availability"] == "склад"
    assert (
        _terms({**excel, "status": None}, {**pdf, "status": None}, {}, [])["availability"] is None
    )


def test_repeated_code_alignment_uses_context_and_checks_all_occurrences():
    def row(value):
        return dict(
            code="001", values=[value], fields=[("Тип", value, "B5")], discount="A", groups=[]
        )

    a, b = row("Короткий"), row("Длинный")
    assert [p for _, p in _align([b, a], [a, b])] == [a, b]
    with pytest.raises(ValueError):
        list(_align([a], [a, b]))
    with pytest.raises(ValueError):
        _edition("2027-01-05", [dict(file="price_01 2026.11.xlsx")])
    item = dict(
        code="001",
        model="A",
        net="3.987",
        gross="4.87",
        availability=None,
        group="B",
        pack="1",
        discount="R",
        params=[],
        raw=dict(pdf={"y": 1}, warnings=[]),
        original="A",
    )
    assert _repeated([item, {**item, "net": "3.99"}])[0]["rounding_only"]
    assert _repeated([item, {**item, "pack": "2"}])[0]["conflict"] == ["pack"]


@pytest.mark.parametrize(("dn", "pn", "temp"), [("10", "4", "110"), ("200", "6", "140")])
def test_group_pressure_temperature_are_scoped_by_dn(dn, pn, temp):
    pdf = dict(
        path=["Клапаны"],
        page=3,
        group="Клапан; PN = 4 бар (DN10–150), 6 бар (DN200–250), Тмакс. = 110 °С (DN10–150), 140 °С (DN200–250)",
    )
    book = dict(
        sheet="1.2",
        code="Н001",
        header=2,
        groups=[],
        fields=[("Тип", "Регулятор", "B7"), ("DN, мм", dn, "C7")],
    )
    parsed = description(book, pdf, [])
    facts = {p["name"]: p["value"] for p in parsed["params"]}
    assert facts == {
        "Номинальное давление": pn,
        "Максимальная температура": temp,
        "Условный проход": dn,
    }
    assert "DN10–150" not in parsed["name"] and "DN200" not in parsed["name"]


def test_page_rectangles_keep_suffix_remove_only_overlay_and_ignore_non_status_digits():
    class Page:
        @staticmethod
        def get_drawings():
            lines = [pymupdf.Rect(x, 100, x, 140) for x in (100, 158, 445, 474, 516, 558)]
            lines += [pymupdf.Rect(40, y, 570, y) for y in (100, 120, 140)]
            return [{"rect": r} for r in lines]

        @staticmethod
        def get_text(*args, **kwargs):
            def span(text, x, y, font="Regular"):
                return dict(
                    text=text,
                    bbox=(x, y - 8, x + len(text) * 4, y + 2),
                    origin=(x, y),
                    font=font,
                    size=8,
                )

            parts = []
            for y in (114, 134):
                parts.extend(
                    [
                        span("001Z", 110, y, "Sample-Bold"),
                        span("R", 126, y),
                        span("1 201,80", 478, y),
                        span("1 201,80", 478, y),
                        span("1 466,20", 521, y),
                        span("3", 560, y, "MoonPhase" if y == 114 else "Regular"),
                    ]
                )
            return {"blocks": [{"lines": [{"spans": parts}]}]}

    page = Page()
    spans, removed = _spans(page)
    rows = _prices(Grid(page, spans))
    assert removed == 2 and [x["code"] for x in rows] == ["001ZR", "001ZR"]
    assert [x["status"] for x in rows] == ["3", None]
    assert rows[0]["net"] == "1201.80"
    assert _join([Span("дат-", 0, 30, 1, "", 8), Span("чика", 1, 15, 12, "", 8)]) == "датчика"
    assert _join([Span("AB-", 0, 30, 1, "", 8), Span("03", 1, 15, 12, "", 8)]) == "AB-03"
