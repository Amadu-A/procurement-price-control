# tests/test_pump_books.py
"""Условия поставки и идентификация на синтетических и доступных исходных книгах."""

from collections import Counter
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain.characteristics import dictionary
from app.domain.product_identity import Evidence, group_products
from app.domain.specification_prices import source_tariffs
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.database.catalog import price_options
from app.infrastructure.database.imports import price_record
from app.presentation.schemas import SourceConfig
from tests.test_imp_pumps import calculate


def encode(data):
    buf = BytesIO()
    data.save(buf)
    return buf.getvalue()


def parse(settings, tmp_path, book, parser, **extra):
    path = tmp_path / "test_02.03.2026.xlsx"
    path.write_bytes(encode(book))
    config = SourceConfig(parser=parser, **extra).model_dump(exclude_none=True)
    parsed = Container(settings).import_price.parse(
        path, dict(adapter="generic", kind="xlsx", config=config), lambda *_: None
    )
    for r in parsed.rows:
        for param in r["raw"]["param"]:
            assert not dictionary().fact(**param)[1], param
    return parsed


def facts(row):
    return {f["name"]: f["value"] for f in row["raw"]["param"]}


def groups(rows):
    return group_products(
        {r["source_key"]: Evidence.from_values(r["values"], "series") for r in rows if r["primary"]}
    ).members


def pumpbook():
    book = Workbook()
    main = book.active
    main.title = "Сводная"
    main.append(["Курс, $", 100])
    main.append(["Скидка", 0.25])
    book.create_sheet("Скидки")
    s = book.create_sheet("Насосы")
    s.append(["1 у.е. =", 100])
    s.append(["Оптовая скидка", 0.25])
    s.append(
        [
            "Наименование",
            "Артикул",
            "Описание",
            "Цена ОПТ, USD",
            "Цена розница, USD",
            "Цена розница, руб.",
            "Цена ОПТ (ВАША ЦЕНА), руб.",
            "Сумма, руб., в т.ч. НДС",
            "Мощность, Вт",
            "Напор макс, м",
            "Расход макс, л/мин",
            "Кратность тр. уп., шт.",
            "Длина кабеля, м",
        ]
    )
    s.append(["Группа"])
    s.append(
        [
            "Циркуляционный насос 120мм",
            " TEST/1-М ",
            "230В/50Гц. Макс давление 10 бар. Макс t 90 C",
            "=E5*(1-$B$2)",
            12,
            "=E5*$B$1",
            "=D5*$B$1",
            0,
            "8/5/3",
            "4/3/2",
            "50/35/22",
            8,
            "-",
        ]
    )
    s.row_dimensions[5].hidden = True
    s.append(
        [
            "Насос Qmax-25 м3/ч 1.5м каб",
            "TEST/1",
            "",
            9,
            12,
            1200,
            899,
            0,
            "5-45",
            100,
            500,
            "1 насос=2коробки",
            "б/к",
        ]
    )
    s = book.create_sheet("Автоматика Акваконтроль")
    s.append(["Оптовая скидка", 0.2])
    s.append(
        [
            "Наименование",
            "Артикул",
            "Описание",
            "Цена розница, руб.",
            "Цена ОПТ (ВАША ЦЕНА), руб.",
            "Сумма, руб., в т.ч. НДС",
            "Объем, м3",
        ]
    )
    s.append(["Реле давления", "ABC", "", 80, 64, 0, "#REF!"])
    s = book.create_sheet("Тросы")
    s.append(["Оптовая скидка", 0.2])
    s.append(
        [
            "Наименование",
            "Артикул",
            "Описание",
            "Цена ОПТ, USD",
            "Цена розница, USD",
            "Цена розница, руб.",
            "Цена ОПТ (ВАША ЦЕНА), руб.",
            "Сумма, руб., в т.ч. НДС",
        ]
    )
    s.append(["Трос бухта", "Трос 2мм 100м", "", None, None, 100, 80, 0])
    return book


def test_pumpman_accessory_does_not_inherit_station_type(settings, tmp_path):
    book = pumpbook()
    book["Автоматика Акваконтроль"].append(
        ["Фильтр для насосов и насосных станций", "ФСТ", "", 80, 64, 0]
    )
    doc = parse(settings, tmp_path, book, "pumpman")
    row = next(item for item in doc.rows if item["source_key"] == "ФСТ")
    assert [a["value"] for a in row["raw"]["param"] if a["name"] == "Тип изделия"] == ["Фильтр"]


def test_pumpman_gross_caches_conditions_and_boxes(settings, tmp_path):
    doc = parse(settings, tmp_path, pumpbook(), "pumpman", commercial={"vat_rate": "22"})
    assert doc.counts["computed"] == 3 and doc.counts["volume_errors"] == 1
    assert doc.counts["divergent"] == doc.counts["two_boxes"] == doc.counts["hidden_rows"] == 1
    assert doc.price_date.isoformat() == "2026-03-02"
    pump, boxes, relay, cable = doc.rows
    assert pump["values"]["article"] == "TEST/1-М" and pump["raw"]["hidden"]
    assert pump["values"]["pack_quantity"] == "8" and pump["values"]["retail_price"] == "1200.00"
    assert calculate(pump, "with_vat")["total"] == "900.00"
    assert calculate(pump, "without_vat")["total"] == "737.70"
    assert facts(pump)["Максимальная температура"] == "90"
    assert pump["raw"]["modes"][1]["Мощность"]["value"] == "5"
    assert boxes["values"]["price_with_vat"] == "899.00"
    assert (
        "pack_quantity" not in boxes["values"]
        and boxes["raw"]["source_terms"]["transport_boxes"] == 2
    )
    assert {"flow", "cable"} <= boxes["raw"]["warnings"].keys()
    assert facts(boxes)["Min мощность"] == "5"
    assert relay["values"]["brand"] == "Акваконтроль"
    assert cable["raw"]["source_terms"]["package_conversion"]["quantity"] == "100"
    assert len(groups(doc.rows)) == 4
    bad = pumpbook()
    bad["Насосы"]["G5"] = "=D5*999"
    with pytest.raises(SourceFormatError):
        parse(settings, tmp_path, bad, "pumpman")


def shimbook(price=70):
    book = Workbook()
    s = book.active
    s.append(["Артикул", "Товар", "Прайс-лист RUB"])
    s.append([None, None, "Цена", "Ед. изм."])
    s.append(["Группа"])
    s.append(
        ["TCK/1", "XT1. Циркуляционный насос, Qном=4 м³, Hном=7 м³, Hmax=10 м, 220В", price, "шт"]
    )
    s.append(
        ["ТСК/1", "XT1. Циркуляционный насос, Qном=4 м³/ч, Hном=7 м, Hmax=10 м, 380В", 70, "шт"]
    )
    for model in ["BL2-3", "ALT2-3"]:
        s.append(
            [
                "ТСК/2",
                f"{model}. Вертикальный многоступенчатый центробежный насос из нержавеющей стали, 380/50 В/Гц, Qном=3м³/ч, Hном=20м, DN25, двиг.IE3, 0,37кВт",
                80,
                "шт",
            ]
        )
    s.append(
        [
            None,
            "50WQD1.5QG-F Погружной насос с режущим диском и поплавковым выключателем, вход/выход 1*1 дюйм",
            75,
            "шт",
        ]
    )
    for suffix, medium, limit in (("", "вода", 110), ("/А", "вода или этиленгликоль", 120)):
        s.append(
            [
                "ТСК/3" + suffix,
                f"TB1. Одноступенчатый центробежный насос, {medium}, Траб.среды=0…+{limit}°С",
                90,
                "шт",
            ]
        )
    s.append(
        ["TCK/5", "CA01, Интеллектуальный дожимной насос, 220В, высота всасывания=5 м", 83, "шт"]
    )
    book.create_sheet(" ").append(["Примечания"])
    return book


def test_shimge_codes_medium_and_units(settings, tmp_path):
    doc = parse(settings, tmp_path, shimbook(), "shimge")
    assert doc.counts["reused_codes"] == {"ТСК/2": 2} and doc.price_date is None
    assert len(groups(doc.rows)) == 8
    one, two, bl, alt, no_code, water, glycol, smart = doc.rows
    assert one["values"]["article"] == "TCK/1" and two["values"]["article"] == "ТСК/1"
    assert "Номинальный напор" not in facts(one) and facts(one)["Максимальный напор"] == "10"
    assert facts(one)["Номинальная производительность"] == "4" and len(one["raw"]["warnings"]) == 2
    assert facts(two)["Номинальный напор"] == "7"
    assert facts(bl)["Напряжение питания"] == "380" and facts(bl)["Частота питающей сети"] == "50"
    assert facts(alt)["Серия"] == "ALT" and facts(alt)["Мощность"] == "0.37"
    assert no_code["values"]["article"] is None and facts(no_code)["Модель"] == "50WQD1.5QG-F"
    assert facts(no_code)["С поплавком"] == "Да" and facts(no_code)["Размеры входа/выхода"] == "1×1"
    assert facts(water)["Рабочая среда"] != facts(glycol)["Рабочая среда"]
    assert [s for s in doc.rows if s["raw"]["needs_enrichment"]] == [smart]
    assert facts(smart)["Высота всасывания"] == "5"
    with pytest.raises(PriceUnavailable):
        calculate(one, "without_vat")


def test_kipa_repeats_and_merged_units(settings, tmp_path):
    book = Workbook()
    s = book.active
    s.title = "ЦНК"
    s["C2"] = "Циркуляционные насосы"
    s.append(
        [
            "",
            "Модель",
            "DN",
            "Напряжение питания",
            "Мощность",
            "Максимальная производ-ть",
            "Максимальный\nнапор",
            "Цена",
        ]
    )
    s.merge_cells("D3:D4")
    s.append(["", "", "мм", "", "Вт", "м³/ч", "м", "USD с НДС"])
    for mode in ("1х220В", "3х380В"):
        s.append(
            [
                "",
                "ЦНК2-1" + ("Т" if mode.startswith("3") else ""),
                "DN25",
                mode + " / 50Гц",
                "80/90/100",
                "2/3/4",
                "3/4/5",
                90,
            ]
        )
    s = book.create_sheet("ИНЛ")
    s["C2"] = "Линейные насосы"
    s.append(
        [
            "",
            "Модель",
            "DN",
            "Напряжение питания",
            "Мощность",
            "Номинальная производ-ть",
            "Номинальный напор",
            "Номинальная частота вращения",
            "Цена",
        ]
    )
    s.append(["", "", "мм", "", "кВт", "м³/ч", "м", "об/мин", "USD с НДС"])
    for _ in range(2):
        s.append(["", "ИНЛ2-5/2", "DN40", "380В / 50Гц", 1.1, 10, 5, "2900 об/мин", 178])
    doc = parse(settings, tmp_path, book, "kipa_xlsx")
    p, q, r, dup = doc.rows
    assert doc.counts["unique_items"] == 3 and not dup["primary"] and len(groups(doc.rows)) == 3
    assert facts(p)["Количество фаз"] == "1" and facts(q)["Количество фаз"] == "3"
    assert p["raw"]["modes"][2]["Максимальный расход"]["value"] == "4"
    assert facts(r)["Частота вращения"] == "2900" and "Количество фаз" not in facts(r)
    assert r["raw"]["technical"]["watts"] == "1100"
    assert r["values"]["currency"] == "USD" and not r["values"].get("vat_rate")
    assert SourceConfig(parser="kipa_xlsx").structured_only
    with pytest.raises(PriceUnavailable):
        calculate(r, "with_vat")


def electropompa_book():
    book = Workbook()
    s = book.active
    s.append(["Бренд", "Тип", "Классификафия", "Артикул", "Модель", "РОЗНИЦА", "Акция с НДС"])

    def add(
        brand, model, retail, promo=None, fmt="€", code=None, group=None, kind="Погружной насос"
    ):
        s.append([brand, group, kind, code, model, retail, promo])
        s.cell(s.max_row, 6).number_format = "0.00 [$€-1]"
        s.cell(s.max_row, 7).number_format = "0.00 " + fmt

    add("DRENO", "V1", 10, code=150)
    add("DRENO", "V1", 11, code="150EX")
    add("DRENO", "V EVO 1", 12, code=150)
    for model, prices in (("XX", ("#VALUE!", 33)), ("YY", (90, 91)), ("ZZ", (20, 20))):
        for value in prices:
            add("Panelli", model, value)
    add("MASDAF", "INM 3-10 0,25 kW 1500 d/d", 50, 25, "[$$-C09]")
    add("MASDAF", "INM 3-10 0,37 kW 1500 d/d", 51, 26)
    add("MASDAF", "M-2", "#N/A")
    add("MASDAF", "Kızak Sistemi DN80 [80-90]", 33, group="Coupling set", kind="АТМ")
    add("CONFORTO", "N 10-20 A 230/400-50 HP5.5, 4 kW", None, 66, "₽")
    add("MBH", "A5 - 5,5 квт / 380 VOLTS / 3 PHASE / 50 HZ", None, 58)
    add("MBH", "A2 DUMMY PUMP", None, 50, "", kind=None)
    add("LUBI", "LCR 1/35 0.75 kw 3x400V", None, 98, "[$$-C09]")
    add("PumpIran", "CST 200/3 дв. 2,2 квт 380В (3 HP)", None, 90)
    add("PumpIran", "CST-200/3 2.2 квт 380 V (HP 3)", None, 90)
    s["G33"].number_format = "0.00"
    return book


def test_electropompa_conflicts_formats_and_executions(settings, tmp_path):
    doc = parse(settings, tmp_path, electropompa_book(), "electropompa")
    assert doc.counts["product_rows"] == 19 and doc.counts["unique_items"] == 15
    assert len(groups(doc.rows)) == 15
    records = {r["row"]: r for r in doc.rows}

    def current(n):
        item = records[n]
        return dict(
            price_record(item["values"], "price_list"), source_terms=item["raw"]["source_terms"]
        )

    assert not records[5]["primary"] and current(6)["retail_price"] == 33
    from app.infrastructure.database.source_conflicts import read_incoming

    _, publication = read_incoming({"id": "test"}, doc.rows, {})
    picked = {r["row"] for r in publication if r["primary"]}
    assert 8 in picked and 7 not in picked and current(8)["retail_price"] == 91
    assert doc.counts["duplicates"] == doc.counts["equivalent"] == 1
    assert not current(2)["listed_price"] and current(2)["retail_price"] == 10
    promo, retail = price_options(current(11))
    assert promo["currency"] == "USD" and promo["amount"] == 25
    assert retail["currency"] == "EUR" and "НДС не указан" in retail["note"]
    with pytest.raises(PriceUnavailable):
        source_tariffs(current(11), {})
    assert current(13)["price_status"] == "invalid"
    assert (
        facts(records[14])["Тип изделия"] == "Комплект подключения"
        and facts(records[14])["Условный проход"] == "80"
    )
    assert (
        facts(records[15])["Напряжение питания"] == "230/400" and current(15)["currency"] == "RUB"
    )
    assert facts(records[16])["Количество фаз"] == "3" and facts(records[16])["Модель"] == "A5"
    assert current(17)["price_status"] == "invalid" and "Тип изделия" not in facts(records[17])
    assert (
        facts(records[18])["Напряжение питания"] == "400"
        and facts(records[18])["Количество фаз"] == "3"
    )


@pytest.mark.parametrize(
    ("filename", "profile"),
    [
        ("PUMPMAN_01.07.2026.xlsx", "pumpman"),
        ("price_Shimge.xlsx", "shimge"),
        ("price_КИПА.xlsx", "kipa_xlsx"),
        ("price_electrop_18.02.2026.xlsx", "electropompa"),
    ],
)
def test_original_pump_books(settings, filename, profile):
    """Локальный прогон при наличии согласованных книг. В Git прайсы не попадают."""
    path = Path("examples") / filename
    if not path.is_file():
        pytest.skip("Исходный коммерческий прайс отсутствует")
    parsed = Container(settings).import_price.parse(
        path, dict(adapter="generic", kind="xlsx", config={"parser": profile}), lambda *_: None
    )
    stats = parsed.counts
    rows = list(parsed.rows)
    assert all(not dictionary().fact(**p)[1] for row in rows for p in row["raw"]["param"])
    if profile == "pumpman":
        sheets = stats["product_sheets"]
        assert sorted(s["count"] for s in sheets.values()) == [5, 10, 11, 16, 25, 37, 57, 67, 80]
        assert sorted(s["discount"] for s in sheets.values()) == [
            "25",
            "40",
            "40",
            "43",
            "43",
            "43",
            "43",
            "43",
            "45",
        ]
        assert stats["usd_rows"] == 270 and stats["rub_only"] == 38
        by_code = {r["source_key"]: r for r in rows}
        assert len(by_code) == 308 and by_code["4STM4-6"]["raw"]["hidden"]
        exception = by_code["TPS3-1"]
        assert exception["raw"]["warnings"] and stats["divergent"] == 1
        assert Decimal(exception["values"]["price_with_vat"]) == Decimal(
            str(exception["raw"]["cached"]["H"])
        ).quantize(Decimal(".01"))
        assert by_code["GRS40/10F"]["values"]["retail_price"] and stats["volume_errors"] == 10
    elif profile == "shimge":
        assert stats["product_rows"] == 1992 and len(stats["groups"]) == 10
        assert stats["missing_codes"] == 6 and len(stats["reused_codes"]) == 2
        assert len(groups(rows)) == 1991
        alt = next(r for r in rows if r["values"]["article"] == "ТСК/10300200997/A")
        assert facts(alt)["Серия"] == "ALT" and alt["values"]["category_path"] == ["SGW"]
        assert sum(r["raw"]["needs_enrichment"] for r in rows) < len(rows)
    elif profile == "kipa_xlsx":
        assert stats["series"] == {"ЦНК": 34, "МНВ": 311, "МНВН": 311, "ИНК": 110, "ИНЛ": 224}
        assert stats["unique_items"] == 989 and len(groups(rows)) == 989
        for r in rows:
            p = facts(r)
            series = p["Серия"]
            if series == "ЦНК":
                assert len(r["raw"]["modes"]) == 3 and "Номинальный напор" not in p
            else:
                assert "Номинальная производительность" in p and "Максимальный расход" not in p
                assert "Количество фаз" not in p
                if series.startswith("МНВ"):
                    assert p["Материал проточной части"] == (
                        "чугун" if series == "МНВ" else "нержавеющая сталь"
                    )
                else:
                    assert "Частота вращения" in p
    else:
        assert stats["product_rows"] == 2458 and stats["without_price"] == 45
        assert (
            stats["error_pairs"] == 44
            and stats["duplicates"] == 22
            and stats["price_conflicts"] == 24
        )
        assert [stats[k] for k in ("F_EUR", "G_EUR", "G_USD", "G_RUB", "both")] == [
            1944,
            427,
            104,
            64,
            126,
        ]
        assert len(Counter(r["values"]["brand"] for r in rows)) == 8
        assert sum(r["raw"]["needs_enrichment"] for r in rows) > 0
        assert sum(facts(r).get("Тип изделия") == "Комплект подключения" for r in rows) == 24
