# tests/test_rashwork.py
"""Контрольные книги ручных профилей РАШВОРК без исходных коммерческих документов."""

from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.domain.catalog_characteristics import compose
from app.domain.specification_article_matching import exact_match
from app.domain.specification_evidence import validate_row
from app.domain.specification_prices import source_tariffs
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.database.rashwork_offers import verify_item
from app.infrastructure.sources.rashwork import CATALOG, COMPARISON, RashworkParser
from app.infrastructure.sources.rashwork_facts import technical


def sample(main, *, rate=13, retail=100, formula=None, tag="200-050-16"):
    book = Workbook()
    s = book.active
    s.title = "Лист_1" if main else "Лист1"
    name = f"Затвор дисковый поворотный РАШВОРК {tag}, DN050, PN16, М/Ф, рукоятка"
    if main:
        s["B1"], s["B2"] = "Прайс контрольного получателя", "Цены на 18.08.2026"
        header = [
            "Код",
            "Артикул",
            "Наименование",
            "Розница без НДС (CNY)",
            "Розница с НДС (CNY)",
            "Скидка",
            "Итого цена БЕЗ НДС (CNY)",
            "Итого цена с НДС (CNY)",
            None,
            "Курс Руб/CNY",
            rate,
        ]
        for j, v in enumerate(header, 1):
            s.cell(4, j, v)
        for i, label, level in ((5, "Затворы", 0), (6, "Исполнение Ф/Ф", 1)):
            s.merge_cells(start_row=i, end_row=i, start_column=2, end_column=3)
            s.cell(i, 2, label)
            s.row_dimensions[i].outlineLevel = level
            s.cell(i, 14, f"=J{i}/1.22")
        for j, v in enumerate(
            [
                "00000241",
                tag,
                name,
                100,
                122,
                35,
                65,
                79.3,
                None,
                formula or "=H7*$K$4",
                None,
                rate,
                "=(E7*L7)/1.22",
                "=J7/1.22",
            ],
            1,
        ):
            s.cell(7, j, v)
    else:
        s.append(
            [
                None,
                None,
                "Артикул",
                "Наименование",
                "Диаметр",
                "Номинальное давление, МПа",
                "Температурный диапазон",
                "Розница без НДС",
                "Скидка",
                "Цена со скидкой",
            ]
        )
        s.append(
            [
                None,
                None,
                tag,
                name,
                50,
                1.6,
                "-15…+110°C",
                retail,
                0.2755,
                formula or "=H2-(H2*I2)",
                "=SUM(1,1)",
            ]
        )
    result = BytesIO()
    book.save(result)
    return result.getvalue()


@pytest.mark.parametrize("main", [False, True])
def test_verified_formulas_and_document_terms(tmp_path, settings, main):
    path = tmp_path / "пример.xlsx"
    path.write_bytes(sample(main))
    cfg = {"parser": CATALOG if main else COMPARISON}
    read = RashworkParser(settings)
    parsed = read.parse_configured(path, cfg, lambda *_: None)
    row = parsed.rows[0]
    assert parsed.price_date == (date(2026, 8, 18) if main else None)
    assert row["source_key"] == ("00000241" if main else "РАШВОРК:200-050-16")
    assert row["values"]["discount_included"] is True
    if main:
        assert row["values"]["price_with_vat"] == "1030.90"
        assert row["values"]["price_without_vat"] == "845.00"
        assert row["values"]["category_path"] == ["Затворы", "Исполнение Ф/Ф"]
        assert row["raw"]["source_terms"]["rub_per_cny"] == "13"
    else:
        assert row["values"]["listed_price"] == "72.45"
        assert "K" not in row["raw"]["source_cells"]
    path.write_bytes(sample(main, formula="=SUM(1,2)"))
    with pytest.raises(SourceFormatError, match="формула"):
        read.parse_configured(path, cfg, lambda *_: None)


def test_pressure_conflict_and_seal_temperature():
    params, issues, _ = technical(
        "Кран пробковый PN25, уплотнение - EPDM",
        [],
        None,
        None,
        15,
        1.6,
        "EPDM: -15…+95°C\nVITON: -15…+130°C",
    )
    assert {p["value"] for p in params if p["name"] == "Номинальное давление"} == {"25", "16"}
    assert [p["value"] for p in params if p["name"] == "Температурный диапазон"] == ["-15…+95"]
    assert issues[0]["field"] == "Номинальное давление"


def compact(rows, rate=12.3456, day="02.09.2026"):
    """Частичные формулы, вложенные группы и независимые исходные суммы CNY."""
    book = Workbook()
    s = book.active
    s.title = "Лист_1"
    s["B1"], s["B2"] = "Прайс тестового заказчика", "Цены на " + day
    for j, value in enumerate(
        (
            "Код",
            "Артикул",
            "Наименование",
            "Розница без НДС (CNY)",
            "Розница с НДС (CNY)",
            "Скидка",
            "Итого цена БЕЗ НДС (CNY)",
            "Итого цена с НДС (CNY)",
            None,
            "Цена Руб/CNY",
            rate,
        ),
        1,
    ):
        s.cell(4, j, value)
    for n, item in enumerate(rows, 5):
        if len(item) == 2:
            title, level = item
            s.merge_cells(start_row=n, end_row=n, start_column=2, end_column=3)
            s.cell(n, 2, title)
            s.cell(n, 10, f"=H{n}*$K$4")
            s.row_dimensions[n].outlineLevel = level
            continue
        code, tag, name, calc = item
        s.append([code, tag, name, 100, 122, 34.86, 65.14, 79.47, None, calc])
        s.row_dimensions[n].hidden = True
        s.row_dimensions[n].outlineLevel = 3
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def test_compact_partial_formulas_and_optional_article(tmp_path, settings):
    rows = [
        ("Арматура", 0),
        ("Краны PN63 — Максимальное рабочее давление 40 бар!", 1),
        (
            "00091000",
            "7200-020-63",
            "Кран шаровой РАШВОРК DN020 PN63, шар - AISI316, СВ/СВ",
            "=H7*$K$4",
        ),
        ("Клапаны", 0),
        (
            "00091001",
            None,
            "Клапан обратный подъемный RD60F Ду200 Ру40 сталь GS-C25 Тmax-350oC",
            None,
        ),
        ("00091002", None, "Вентиль запорный DN90 PN16, клапан - AISI420", None),
    ]
    path = tmp_path / "расчёт.xlsx"

    def parse():
        path.write_bytes(compact(rows))
        return RashworkParser(settings).parse_configured(path, {"parser": CATALOG}, lambda *_: None)

    result = parse()
    assert result.price_date == date(2026, 9, 2)
    assert result.counts["categories"] == result.counts["hidden_rows"] == 3
    assert result.counts["rub_formulas"] == 1
    assert [r["source_key"] for r in result.rows] == ["00091000", "00091001", "00091002"]
    for row in result.rows:
        values = row["values"]
        terms = row["raw"]["source_terms"]
        assert terms["discount_percent"] == "34.86" and terms["rub_per_cny"] == "12.3456"
        assert terms["purchase_without_vat"] == "65.14" and terms["purchase_with_vat"] == "79.47"
        assert Decimal(values["vat_rate"]) == 22 and "D/E" in terms["vat_rate_source"]
        assert terms["retail_without_vat_rub"] == "1234.56"
        assert values["retail_price"] == "1506.16"
        assert values["price_with_vat"] == "981.10" and values["price_without_vat"] == "804.19"
    a, b, c = result.rows
    assert not b["values"]["article"] and not c["values"]["mpn"]
    assert b["values"]["model"] == "RD60F" and b["values"]["category_path"] == ["Клапаны"]
    assert not b["values"]["brand"] and not c["values"].get("model")
    assert {p["name"]: p["value"] for p in b["raw"]["param"]}[
        "Max температура рабочей среды"
    ] == "350"
    assert "Максимальное рабочее давление" not in {p["name"] for p in b["raw"]["param"]}
    attrs = compose([dict(raw=a["raw"], offer_id=1, source_id=1, origin="xlsx")], {})
    facts = {p["name"]: p["value"] for p in attrs["characteristics"]}
    assert facts["Номинальное давление"] == "63" and facts["Максимальное рабочее давление"] == "40"
    assert facts["Материал шара"] == "AISI316" and "сварку" in facts["Тип присоединения"]
    card = {"name": a["values"]["name"], "common": attrs["characteristics"]}
    request = dict(
        name="Кран шаровой DN20 PN63 рабочее давление 40 бар", brand="", article="7200-020-63"
    )
    hits = {request["article"]: ["id"]}
    assert exact_match(request, hits, {"id": card}) == "id"
    request["name"] = request["name"].replace("40 бар", "63 бар")
    assert exact_match(request, hits, {"id": card}) is None
    rows[2] = (*rows[2][:3], "=H8*$K$4")
    with pytest.raises(SourceFormatError, match="формула"):
        parse()
    rows[2] = (*rows[2][:3], 0)
    with pytest.raises(SourceFormatError, match="расходится"):
        parse()


def test_compact_assembly_and_disputed_price(tmp_path, settings):
    path = tmp_path / "проверка.xlsx"
    path.write_bytes(
        compact(
            [
                ("Задвижки с приводом ГЗ (220В)", 0),
                (
                    "00074002",
                    "115-080-16",
                    "Задвижка РАШВОРК DN080 PN16, с эл. приводом ГЗ-А.40/12 (230В)",
                    None,
                ),
                ("Задвижки с AUMA", 0),
                (
                    "00074003",
                    "104-250-10",
                    "Задвижка с обрезиненным клином РАШВОРК DN200 PN10 (фланцы PN16), с электроприводом AUMA SA12.3, 380В (без указателя положения)",
                    None,
                ),
            ]
        )
    )
    parsed = RashworkParser(settings).parse_configured(path, {"parser": CATALOG}, lambda *_: None)
    first, other = parsed.rows
    assert first["raw"]["diagnostics"] == [
        dict(field="Напряжение питания", group="220", name="230")
    ]
    assert first["values"]["brand"] == "РАШВОРК"
    assert parsed.counts["unconfirmed_prices"] == 1
    facts = {p["name"]: p["value"] for p in other["raw"]["param"]}
    assert facts["Условный проход"] == "200" and facts["Номинальное давление фланцев"] == "16"
    assert facts["Номинальное давление"] == "10" and facts["Производитель привода"] == "AUMA"
    assert facts["Модель привода"] == "SA12.3" and facts["Индикатор положения"] == "Нет"
    for mode in ("estimate", "without_vat", "with_vat"):
        with pytest.raises(PriceUnavailable):
            source_tariffs(other["raw"], {"tax_comparison_mode": mode})
    with pytest.raises(SourceFormatError, match="изменилось исполнение"):
        verify_item(first["raw"]["param"], other)
    req, _ = validate_row(dict(name="Задвижка DN200 PN10 (фланцы PN16)"), [])
    assert [(f["name"], f["value"]) for f in req if "давление" in f["name"]] == [
        ("Номинальное давление фланцев", "16"),
        ("Номинальное давление", "10"),
    ]


@pytest.mark.parametrize(
    ("name", "group", "model", "expected"),
    [
        (
            "Привод пневматический 12Нм DA двойного действия ISO5211 - F03/F04",
            "Приводы",
            "930-DA-0012-11/11",
            {
                "Тип действия": "DA — двойного действия",
                "Размер монтажного квадрата": "11×11",
                "Монтажное присоединение ISO 5211": "F03/F04",
            },
        ),
        (
            "Привод пневматический 16Нм SR одностороннего действия ISO5211 - F05",
            "С возвратной пружиной уточнить НО/НЗ",
            "930-SR-0016-11/11",
            {"Тип действия": "SR — одностороннего действия с возвратной пружиной"},
        ),
        (
            "Привод электрический РАШВОРК 24В 80Нм IP67 12сек",
            "Приводы",
            "906-024-080",
            {
                "Время срабатывания": "12",
                "Степень защиты IP": "IP67",
                "Крутящий момент": "80",
                "Напряжение питания": "24",
            },
        ),
        (
            "Фильтр сетчатый DN25, сетка - AISI304, ячейка - 1,5 мм",
            "С магнитной вставкой",
            "601-025-16/1",
            {"Размер ячейки": "1.5", "Магнитная вставка": "Да", "Материал сетки": "AISI304"},
        ),
        (
            "Магнитная вставка для фильтра РАШВОРК DN025",
            "Фильтры",
            "МВ 25",
            {"Тип изделия": "Магнитная вставка"},
        ),
        (
            "Затвор дисковый РАШВОРК DN150 PN10/16, диск - CF8M+PTFE(PFA), уплотнение EPDM",
            "2-х эксцентриковый, EN558-1 series 14",
            "218-2-0150-10/16",
            {
                "Варианты PN": "10/16",
                "Количество эксцентриситетов": "2",
                "Материал диска": "CF8M+PTFE(PFA)",
                "Материал уплотнения": "EPDM",
            },
        ),
    ],
)
def test_valve_and_actuator_fields(name, group, model, expected):
    params, _, _ = technical(name, [group], model, "РАШВОРК")
    actual = {p["name"]: p["value"] for p in params}
    assert expected.items() <= actual.items()
    assert "Нормальное положение" not in actual
