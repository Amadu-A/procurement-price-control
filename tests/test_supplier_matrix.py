# tests/test_supplier_matrix.py
"""Контроль источника фактов для предложений и координат матриц."""

from collections import Counter
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.application.specification_pricing import SpecificationPricing, offers_for_rows
from app.domain.specification_prices import choose_price
from app.infrastructure.sources.energy import EnergyParser
from app.infrastructure.sources.price_formats import tabular_price
from app.infrastructure.sources.rosma import RosmaParser
from app.infrastructure.sources.rosma_marking import device
from app.infrastructure.sources.temper import TemperParser, inch
from app.infrastructure.sources.teplosila import TeplosilaParser
from app.infrastructure.sources.teplosila import settings as settings_ranges
from app.infrastructure.sources.upp import UppParser, marking


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [None, "220"])
async def test_supplier_article_options_are_checked_per_offer(second):
    voltage = {"name": "Напряжение питания", "value": "24", "unit": "В"}
    row = dict(
        row_id=1, article="Z-515", brand="", name="Затвор 24 В", note="", quantity="1", unit="шт"
    )

    async def articles(codes):
        return {"z-515": ["p"]}

    async def cards(ids, structured):
        assert structured
        return {
            "p": dict(
                name="Затвор Z-515",
                mpn="Z-515",
                common=[voltage],
                names=[],
                articles=[],
                provenance={
                    "supplement_names": [voltage["name"]],
                    "sources": [
                        {"signature": ["a"]},
                        {
                            "signature": ["b"],
                            "excluded": [voltage["name"]],
                            "additional": [dict(voltage, value=second)] if second else [],
                        },
                    ],
                },
                offer_facts=[dict(name="Затвор Z-515", id=id) for id in ("a", "b")],
            )
        }

    matches = await SpecificationPricing.exact(
        SimpleNamespace(catalog=SimpleNamespace(articles=articles, cards=cards)), [row]
    )
    prices = {
        "p": [
            dict(
                supplier_id=k,
                supplier_name=k,
                offer_id=k,
                offer_version_id=k,
                price_date=date(2026, 1, 1),
                price_with_vat=Decimal(n),
                currency="RUB",
                unit="шт",
                price_unit="шт",
                price_quantity=Decimal(1),
                vat_mode="included",
                price_status="numeric",
            )
            for k, n in [("a", 150), ("b", 50)]
        ]
    }
    candidates = offers_for_rows(matches, prices)["1"]
    selected = choose_price(
        row,
        candidates,
        {},
        dict(date=date(2026, 2, 1), comparison_currency="RUB", tax_comparison_mode="estimate"),
    )
    assert selected["offer_id"] == "a" and selected["match_status"] == "exact"
    if second:
        assert len(candidates) == 1
    else:
        assert candidates[1]["technical_match"]["match_status"] == "preliminary"


def original(settings, cls, filename):
    path = Path("examples") / filename
    if not path.exists():
        pytest.skip("Нужна исходная коммерческая книга в examples")
    config = {"original_filename": filename}

    def progress(*args):
        pass

    with (
        nullcontext((path, "pdf"))
        if cls is UppParser
        else tabular_price(path, settings, config, progress)
    ) as (table, _):
        result = cls(settings).parse_configured(table, config, progress)
    assert len({(r["sheet"], r["row"]) for r in result.rows}) == len(result.rows)
    assert all(r["values"]["currency"] == "RUB" and r["raw"]["param"] for r in result.rows)
    return result


def param(row):
    return {f["name"]: f["value"] for f in row["raw"]["param"]}


def test_teplosila_original(settings):
    doc = original(settings, TeplosilaParser, "price_teplosila_18.06.2026.xls")
    s = doc.counts
    assert (doc.price_date, s["sheets"], s["source_rows"]) == (date(2026, 6, 18), 15, 406)
    assert (s["standalone_cells"], s["assembly_cells"], s["price_cells"]) == (467, 612, 1079)
    assert (s["bare"], s["assembled"], s["tsl_models"], s["repeat_rows"]) == (252, 2563, 35, 17)
    assert s["on_request"] == 4 and s["special_orders"] == 15 and len(s["headers_only"]) == 2
    assert all(
        r["values"]["retail_price"] and r["values"]["discount_included"] is False for r in doc.rows
    )
    regs = [r for r in doc.rows if r["sheet"].startswith("RDT")]
    assert {param(r)["Серия"] for r in regs} == {"RDT", "RDT-PH", "RDT-H"}
    assert "RDT-B" in regs[0]["raw"]["header"] and regs[0]["raw"]["note"] == "*"
    stamps = {r["values"]["mpn"]: r for r in regs}
    assert param(stamps["RDT-0.1-15-0,25"])["Минимальное давление настройки"] == "0.008"
    assert stamps["RDT-1.1-15-0,4"]["values"]["retail_price"] == "76203.00"
    cells = {(r["sheet"], r["raw"]["price_cell"]): r for r in doc.rows}
    for sheet, col, price in (
        ("RDT PN16", "E", 113392),
        ("RDT PN25", "D", 84291),
        ("RDT PN25", "E", 115904),
        ("TRV(T) PN16", "D", 18290),
        ("TRV(T) PN16", "E", 77181),
        ("TRV(T) PN16", "F", 76569),
        ("TRV(T) PN25", "E", 83918),
        ("TRV-3", "G", 87655),
        ("TRV-C", "E", 147292),
    ):
        assert Decimal(cells[sheet, col + "20"]["values"]["retail_price"]) == price
    assert cells["TTR_датчики", "D101"]["values"]["mpn"] is None
    assert "(007)" in cells["TTR_датчики", "D42"]["values"]["name"]
    assert not any(r["values"].get("mpn") for r in doc.rows if r["sheet"].startswith("ESB"))


def test_energy_original(settings):
    doc = original(settings, EnergyParser, "price_energotochmash_02.07.26.xlsx")
    s = doc.counts
    assert doc.price_date == date(2026, 3, 2) and s["filename_date"] == "2026-07-02"
    assert (s["sheets"], s["hidden_rows"], s["price_cells"]) == (15, 396, 1514)
    assert (s["verified"], s["crossed"], s["unconfirmed"]) == (1485, 20, 9)
    assert [s["discount_" + x] for x in ("35", "30", "15")] == [146, 1333, 35]
    assert len({r["source_key"] for r in doc.rows}) == len(doc.rows)
    cells = {(r["sheet"], r["raw"]["price_cell"]): r for r in doc.rows}
    assert ("РК сталь 350С", "H19") not in cells
    assert any(v["sheet"] == "ТРК сталь" and v["cell"] == "L24" for v in s["unpaired_bases"])
    assert cells["УРРД", "I30"]["values"]["price_with_vat"] == "95815.05"
    assert cells["УРРД", "I30"]["raw"]["verification"]["original_expression"].startswith("=J29")
    assert (
        len([r for r in doc.rows if r["sheet"] == "УРРД" and r["raw"]["price_cell"] == "F8"]) == 12
    )
    assert cells["РТПД", "E12"]["raw"]["verification"]["status"] == "crossed"
    disputed = cells["РК-ЗРК с МИМ пар", "M46"]
    assert param(disputed)["Модель позиционера"] == "Hep"
    assert disputed["raw"]["verification"]["expected"] == "191424.27"
    for r in (disputed, cells["РК сталь 350С", "J8"]):
        assert (
            r["values"]["price_with_vat"] is None and r["raw"]["source_terms"]["unconfirmed_price"]
        )
    assert cells["Датчики", "C7"]["values"]["price_with_vat"] == "32328.91"
    assert cells["РК сталь 350С", "G19"]["values"]["price_with_vat"] == "75866.26"


def test_rosma_original(settings):
    doc = original(settings, RosmaParser, "РОСМА_прайс_06.02.26.xls")
    s = doc.counts
    assert (s["headers"], s["priced_headers"], s["groups_1"], s["accessories"]) == (
        1070,
        888,
        43,
        388,
    )
    assert s["with_discount"] == 6033 and not s.get("discount_conflicts")
    by = {r["values"]["sku"]: r for r in doc.rows}
    assert len(by) == len({r["values"]["name"] for r in doc.rows}) == 6187
    a = by["00000000520"]
    assert len(a["raw"]["source_group_path"]) == 4 and a["row"] == 10
    assert a["values"]["category_path"] == a["raw"]["source_group_path"][1:]
    assert (
        a["values"]["name"]
        == "Манометры ТМ серии 10 · ТМ-110Р.00(0-0,1MPa)G1/8.2,5 · РОСМА 00000000520"
    )
    assert a["values"]["retail_price"] == "405.00" and a["raw"]["discounted_gross"] == "284.00"
    assert by["УТ-00059280"]["raw"]["source_discount"] is None
    assert param(by["УТ-00059280"])["Диаметр корпуса"] == "160"
    assert param(by["УТ-00044372"])["Модель"] == "ТМ-520ТЭ"
    assert (
        param(by["00000000539"])["Единица шкалы давления"]
        != param(by["00000000549"])["Единица шкалы давления"]
    )
    assert param(by["00000007198"])["Нижний предел измерения температуры"] == "-30"
    assert param(by["УТ-00050262"])["Выходной сигнал"] == "4-20 мА"
    assert param(by["00000002403"])["Длина погружной части"] == "0.046"
    assert "фланец" in param(by["00000035014"])["Тип изделия"]
    assert all(r["values"]["mpn"] == r["values"]["article"] == code for code, r in by.items())
    assert all(r["raw"]["marking"] in r["values"]["name"] for r in by.values())
    assert all(
        "СТАНДАРТ (для прайс листа)" not in r["values"]["category_path"] for r in by.values()
    )
    assert "Длина погружной части 64 мм" in by["00000002404"]["values"]["name"]
    assert "ТМ-510Т" not in by["УТ-00044372"]["values"]["name"]


def test_temper_original(settings):
    doc = original(settings, TemperParser, "Темпер_Прайс_Латунь_06.10.2026.xlsx")
    rows = {r["values"]["article"]: r for r in doc.rows}
    assert len(rows) == doc.counts["verified"] == 69
    assert [x["lines"] for x in doc.counts["sheet_counts"].values()] == [37, 26, 6]
    assert sum("Конструктивное исполнение" in param(r) for r in doc.rows) == 7
    assert Counter(param(r).get("Размер ячейки") for r in doc.rows) == {
        None: 63,
        "500": 3,
        "800": 3,
    }
    assert sum("Строительная длина" in param(r) for r in doc.rows) == 2
    v = rows["8815ВВБ1240"]["values"]
    assert (
        v["retail_price"] == "322.00"
        and v["pack_quantity"] == "30"
        and not v.get("minimum_order_quantity")
    )
    assert rows["8815ВВБ1240"]["raw"]["discounted_gross"] == "178.00"
    assert rows["F2250ВВ225"]["raw"]["discount_cell"] == "ВОДА!O4"
    assert param(rows["8815ВВФ1240М20"])["Резьба манометра"] == "M20×1,5"
    assert "Резьба манометра" not in param(rows["8815ВВФ1240М"])
    assert param(rows["8815ВАБ1240"])["Наличие американки"] == "да"
    assert {param(rows[x])["Серия"] for x in ("8815ВВБ1240", "8315ВВБ1240")} == {"88", "83"}


def test_upp_original(settings):
    doc = original(settings, UppParser, "Прайс вент блоки с 4.05.26 УПП.pdf")
    s = doc.counts
    assert (s["pages"], s["blocks"], s["kits"], s["accessories"], s["unique_items"]) == (
        1,
        25,
        5,
        4,
        34,
    )
    assert [r["row"] for r in doc.rows] == [*range(1, 26), *range(1, 10)]
    assert all(
        r["values"]["price_without_vat"] and r["values"]["vat_rate"] is None for r in doc.rows
    )
    assert len(doc.issues) == 1 and "NPN" in doc.rows[9]["values"]["name"]
    assert "Тип резьбы" not in param(doc.rows[9])
    assert param(doc.rows[22])["Резьба дренажного присоединения"] == "М20×1,5"
    assert param(doc.rows[30])["Обозначение"] == "08 574 214-51"
    assert [r["values"]["price_without_vat"] for r in doc.rows[-4:]] == [
        "70.00",
        "250.00",
        "400.00",
        "920.00",
    ]


def test_order_codes_without_workbooks():
    assert inch("1.1/4”") == '1 1/4"'
    assert inch("1.1/2”") == '1 1/2"'
    assert len(settings_ranges("1.1/ 0,016…0,18 1.2/ 0,024…0,30")) == 2
    assert marking("БКН3-111-10-1/2NPT")[0]["Количество вентилей"] == "3"
    assert marking("БКН3-11-12-1/2NPN")[1]
    assert marking("БК2 (09Г2С)")[0]["Марка стали"] == "09Г2С"
    assert marking("КМЧ М20 (ниппель Н10+гайка 20Х13)")[0]["Материал гайки"] == "20Х13"
    assert marking("КМЧ М20 (ниппель ст.20+гайка цинк)")[0]["Обозначение гайки"] == "гайка цинк"
    facts = device("ТМВ-510Р.00(-1-0кгс/см²)M20x1,5.0,6", [])
    assert facts["Нижний предел измерения давления"] == ("-0.0980665", "МПа")
    assert facts["Класс точности"] == "0,6" and facts["Резьба присоединения"] == "M20×1,5"
    assert device("ТМТБ-31Р.1(0-120°С)(0-0,25MPa)G1/2.2,5", [])["Резьба присоединения"] == "G1/2"
