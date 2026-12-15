# tests/test_vzlet_ter.py
"""Синтетические геометрии ТЭР, технические исполнения и подбор по предложению."""

from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.domain.catalog_characteristics import compose
from app.domain.product_identity import Evidence, group_products
from app.domain.specification_article_matching import exact_match
from app.domain.specification_evidence import validate_row
from app.domain.specification_prices import PriceUnavailable, source_tariffs
from app.domain.structured_matching import evaluate
from app.domain.vzlet_ter import configuration
from app.infrastructure.sources.vzlet_ter import VzletTerParser

LINE = "А/IP67/единое/1,6 МПа/ТА/ФЛ-ГОСТ (В)/ФЛ-НЖ/ЗК-НЖ/0°/90°/стандарт 6-12 мм/HART/0,35%/"


def meter_book(rows, wide=False):
    book = Workbook()
    sheet = book.active
    sheet["A1"] = "Прайс-лист на 5 мая 2026 г."
    sheet["A3"] = "Ценовая группа"
    if not wide:
        sheet["D1"] = "11200 рублей за HART"
        sheet.append(list(range(1, 8)))
    code, name, nom, prop, image, price, currency = "AENOPQR" if wide else "ABCDEFG"
    sheet[price + "3"] = "Продажная (ВЗЛЕТ)"
    sheet[price + "4"] = "руб."
    sheet[price + "5"] = "Не включает НДС"
    sheet[price + "6"] = "Цена"
    sheet[currency + "6"] = "Валюта"
    for col, h in zip(
        (code, name, nom, prop, image),
        ("Код", "Наименование для печати", "Номенклатура", "Характеристика", "Изображение"),
        strict=True,
    ):
        sheet[col + "4"] = h
    if not wide:
        for i in range(1, 8):
            sheet.cell(7, i, i)
    for n, (dn, line, amount) in enumerate(rows, 8):
        if wide:
            sheet.merge_cells(f"A{n}:D{n}")
            sheet.merge_cells(f"E{n}:M{n}")
        sheet[code + str(n)] = f"BASE-{dn}"
        sheet[name + str(n)] = f"Расходомер ВЗЛЕТ ТЭР Ду {dn} мм"
        sheet[nom + str(n)] = f"ТЭР Ду  {dn}"
        sheet[prop + str(n)] = line
        sheet[price + str(n)] = amount
        sheet[currency + str(n)] = "руб."
        sheet.row_dimensions[n].hidden = n % 2 == 0
    sheet.auto_filter.ref = f"A7:{currency}{n}"
    out = BytesIO()
    book.save(out)
    book.close()
    return out.getvalue()


@pytest.mark.parametrize("wide", [True, False])
def test_geometry_and_base_prices(tmp_path, settings, wide):
    path = tmp_path / "test.xlsx"
    path.write_bytes(
        meter_book(
            [
                (350, LINE, 90000),
                (350, LINE, 90000),
                (350, LINE + "МП5", 90000),
                (350, LINE.replace("ЗК-НЖ/", ""), 500),
                (400, LINE, 70000),
                (500, LINE, 110000),
            ],
            wide,
        )
    )
    result = VzletTerParser(settings).parse_configured(
        path, dict(original_filename="test.xlsx"), lambda *_: None
    )
    assert result.price_date == date(2026, 5, 5)
    assert result.counts["hidden_rows"] == 3 and result.counts["unique_items"] == 5
    assert result.counts["unconfirmed_prices"] == 1
    a, b, c, d, e, f = result.rows
    assert [a["primary"], b["primary"]] == [True, False]
    assert len({x["source_key"] for x in (a, c, d)}) == 3
    assert a["raw"]["printed_name"] == c["raw"]["printed_name"]
    assert a["raw"]["filename"] == "test.xlsx" and a["raw"]["source_configuration"] == LINE
    assert (e["raw"]["dn"], f["raw"]["dn"]) == ("400", "500")
    assert a["values"]["article"] == "BASE-350" and not a["values"].get("mpn")
    assert a["values"]["currency"] == "RUB" and a["values"]["vat_mode"] == "excluded"
    assert not a["values"].get("vat_rate") and Decimal(a["values"]["price_without_vat"]) == 90000
    assert Decimal(d["values"]["price_without_vat"]) == 500
    with pytest.raises(PriceUnavailable, match="подтверждения"):
        source_tariffs(d["raw"], {})
    assert (
        "требуется подтверждение" in d["raw"]["source_terms"]["price_labels"]["price_without_vat"]
    )
    path.write_bytes(meter_book([(350, LINE, 90000), (350, LINE, 111111)]))
    with pytest.raises(SourceFormatError, match="разные цены"):
        VzletTerParser(settings).parse_configured(path, {}, lambda *_: None)


@pytest.mark.parametrize(
    "pair,lo,hi",
    [
        ("0,35/0,85", "0.35", "0.85"),
        ("0,2/0,7", "0.2", "0.7"),
        ("0,5/1", "0.5", "1"),
        ("1/1,5", "1", "1.5"),
    ],
)
def test_components_and_nested_separators(pair, lo, hi):
    s = configuration(
        "ТЭР Ду 42",
        "ТЭР Ду 42",
        "И(ФТ)/Halar/ИМИТ/Ех/IP67/раздел./4 Мпа/хаст.С-276/ФЛ-ГОСТ (Е (01))/ФЛ-03Х17Н14М3/ЗК-ОТБ (AISI 316L)/270°/0°/НЖ гермоввод для БР кабеля (6-12/9-17 мм)HART/30 м/"
        + pair
        + " % имит/Рев/ИГС",
    )
    assert not s.unknown and not s.conflicts
    for name, value in {
        "Внешнее покрытие": "Halar",
        "Материал футеровки": "Фторопласт",
        "Материал электрода": "Хастеллой C-276",
        "Марка материала фланца": "03Х17Н14М3",
        "Тип фланца": "01",
        "Исполнение уплотнительной поверхности": "Е",
        "Тип колец": "Отбойные",
        "Марка материала кольца": "AISI 316L",
        "Материал кабельного ввода": "Нержавеющая сталь",
        "Вид кабеля": "Бронированный",
        "Поворот вычислительного блока": "270",
        "Поворот индикатора": "0",
        "Взрывозащищенный": "Да",
        "Условный проход": "42",
        "Рабочее давление": "4",
        "Min диаметр кабеля": "6",
        "Max диаметр кабеля": "12",
        "Диапазон наружного диаметра кабеля": "9–17",
        "Длина кабеля": "30",
        "Интерфейс": "HART",
        "Возможность имитационной поверки": "Да",
        "Погрешность при проливной поверке": lo,
        "Погрешность при имитационной поверке": hi,
        "Сертификация": "ИНТЕРГАЗСЕРТ",
        "Реверсивное измерение потока": "Да",
    }.items():
        assert s.get(name) == value
    assert s.facts["Рабочее давление"]["unit"] == "МПа"


def test_options_context_and_spelling():
    def parse(line):
        return configuration("ТЭР Ду 50", "", line)

    text = "И/IP68/единое/1 МПа/хаст.C-4/ФЛ-ГОСТ (В (11)/ЗК-ОТБ AISI316L/0°/0°/Разъём/20 м/ПАСС/0,35%/МП 5"
    s = parse(text)
    assert s.get("Импульсный выход") == "Пассивный"
    assert s.get("Конструктивное исполнение") == "Единое" and s.get("Длина кабеля") == "20"
    assert s.get("Тип фланца") == "11" and s.get("Тип колец") == "Отбойные"
    assert (
        s.signature()
        == parse(
            text.replace("МП 5", "МП5")
            .replace("МПа", "Мпа")
            .replace("хаст.C-4", "хаст. С-4")
            .replace("AISI316L", "AISI 316 L")
            .replace("(В (11)", "(B) тип 11")
        ).signature()
    )
    assert s.signature() != parse(text.replace("ПАСС", "АКТ")).signature()
    assert s.signature() != parse(text + "Z").signature()
    v = parse(
        "О/IP67/раздел./2,5 МПа/НЖА/0°/0°/НК под бронированный кабель 6-12 (9-17 внешний) Ex10 м/[12]HART/0,35%/NEW"
    )
    assert v.unknown == ["НЖА", "[12]", "NEW"]
    assert v.get("Взрывозащита кабельного ввода") == "Да" and not v.get("Взрывозащищенный")
    assert v.get("Длина кабеля") == "10" and v.get("Интерфейс") == "HART"
    assert not v.get("Материал электрода")
    assert parse("[12]0,2%").get("Погрешность измерения") == "0.2"
    assert parse("НЖ под БР кабель (6-12/9-17 мм)0,35%").get("Погрешность измерения") == "0.35"
    assert parse("НК под Металлорукав 25 ммHART").get("Диаметр металлорукава") == "25"
    assert (
        parse("НЖ под Металлорукав 20 мм (кабель 6-14 мм) СВВКм-20HART").get(
            "Модель кабельного ввода"
        )
        == "СВВКм-20"
    )
    assert (
        configuration("ТЭР Ду 50", "ВЗЛЕТ ТЭР Ду 50 IP67 /0,5 %", "О/IP67/0,5%/").get(
            "Погрешность при проливной поверке"
        )
        == ""
    )


def test_evidence_and_pricing():
    cards = {}
    evidence = {}
    for i, line in enumerate(
        (LINE, LINE.replace("HART/", ""), LINE.replace("ТА", "ТИ"), LINE + "МП5", LINE)
    ):
        pid = str(i)
        spec = configuration("ТЭР Ду 100", "Ду 100", line)
        s = spec.signature()
        result = compose(
            [
                dict(
                    raw=dict(param=list(spec.facts.values())),
                    offer_id=pid,
                    source_id=i,
                    origin="xlsx",
                )
            ],
            {},
        )
        data = dict(name="Расходомер ТЭР", brand="ВЗЛЕТ", article="A123", configuration_key=s)
        evidence[pid] = Evidence.from_values(data, i)
        cards[pid] = dict(
            **data,
            common=result["characteristics"],
            provenance=result["characteristic_provenance"],
            offer_facts=[dict(id=pid, **data)],
        )
    groups = group_products(evidence)
    assert len(groups.members) == 4 and any(set(m) == {"0", "4"} for m in groups.members)
    assert not exact_match(dict(name="ТЭР Ду100", article="A123", brand=""), {"a123": ["0"]}, cards)

    def assess(name):
        row = dict(name="ВЗЛЕТ ТЭР Ду100 " + name, note="", brand="", article="")
        verified, _ = validate_row(row, [])
        return evaluate(row, {"verified": verified}, [(k, None) for k in cards], cards)

    query = "1,6 МПа, танталовые электроды, HART"
    choice, report = assess(query)
    assert choice and report[0]["offers"][0]["match_status"] == "preliminary"
    assert not report[1]["offers"][0]["accepted"] and not report[2]["offers"][0]["accepted"]
    for extra in (
        "IP68",
        "раздельное",
        "имитационная поверка",
        "Ex",
        "кабель 10 м",
        "2,5 МПа",
        "0,2%",
    ):
        assert not assess(query + " " + extra)[0]
    assert not assess("")[0]
    choice, report = assess(LINE + "МП5")
    assert choice and choice[0] == "3" and report[3]["offers"][0]["match_status"] == "exact"
