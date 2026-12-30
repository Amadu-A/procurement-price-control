# tests/test_cnp_spares.py
"""ЗИП CNP. Проверки границ, точности и идентичности на синтетических книгах."""

import json
from datetime import date

import pytest
from openpyxl import Workbook

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.cnp.spares import parse

DAY = date(2026, 11, 1)
USD = "Розница USD 01.11.2026"
HEADER = ["М1", "Номер по схеме", "Материал", USD, "Количество в насосе", "Наименование", "Код 1С"]
MOTOR = [
    "Рекомендуемый перечень ЗИП",
    "Мощность двигателя (для 2-х полюсных)",
    "Расположение подшипника",
    "Розника USD 01.11.2026",
    "Количество в двигателе",
    "Наименование",
    "Код 1С",
]
SDS = ["SDS", "Насос", "Описание", "Материал", USD, "Наименование", "Код 1С"]


def _read(path, xlsx, matrix):
    path.write_bytes(xlsx(matrix))
    report = {}
    rows = list(parse(path, DAY, report))
    json.dumps([rows, report])
    return rows, report


def test_repeated_headers_retail_and_bearings(tmp_path, xlsx):
    rows, report = _read(
        tmp_path / "parts.xlsx",
        xlsx,
        [
            ["Преамбула"],
            HEADER,
            [None, "1a", "Steel", 8.39025, 4, "Вал"],
            [None, "2", "NBR", "185,33 $", "в составе комплекта", "Кольцо"],
            [None, "3", "Copper", "по запросу", 1, "Втулка"],
            [None, "4", "Plastic", 0, 1, "Крышка"],
            [None, "5", "Metal", None, 2, "Винт"],
            MOTOR,
            ["Материалы:", "1KW", "DE", 3.125, 1, "Подшипник 6204", "С-95-1203"],
            ["A — графит", "1KW", "NDE*", 3.125, 2, "Подшипник 6204", "С-95-1203"],
            ["* Посадка в натяг"],
        ],
    )
    stats = report["totals"]
    assert stats["headers"] == 2 and stats["misspelled_retail"] == 1
    assert stats["number_positive"] == 3 and stats["text_usd_positive"] == 1
    assert stats["on_request"] == stats["zero"] == 1
    assert report["sheets"][0]["section_start_and_type"] == [[2, "diagram"], [8, "bearings"]]
    assert [r["values"]["listed_price"] for r in rows] == [
        "8.39025",
        "185.33",
        None,
        None,
        None,
        "3.125",
    ]
    assert [r["values"]["price_flags"]["listed_price"] for r in rows[2:5]] == [
        "on_request",
        "missing",
        "missing",
    ]
    assert [r["raw"]["source_terms"]["price_kind"] for r in rows[3:5]] == ["zero", "missing"]
    for row in rows:
        record = row["values"]
        assert record["retail_price"] == record["listed_price"]
        assert record["currency"] == "USD" and record["vat_mode"] == "unknown"
        assert not any(
            record.get(k)
            for k in (
                "mpn",
                "article",
                "unit",
                "price_quantity",
                "pack_quantity",
                "available_quantity",
            )
        )
    bearing = rows[-1]
    assert bearing["values"]["name"] == "Подшипник 6204, DE/NDE*"
    raw = bearing["raw"]
    assert raw["supplier_code"] == "С-95-1203"
    assert [i["cell"] for i in raw["references"]] == ["D9", "D10"]
    assert "Посадка в натяг" in raw["source_terms"]["conditions"][0]
    params = {f["name"]: f["value"] for f in raw["param"]}
    assert "Мощность" not in params and "1KW" in params["Применимость"]
    assert "графит" not in str(params)
    assert report["codes_distinct"] == 1 and stats["code_rows"] == 2


def test_sds_merges_price_scope_and_description(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(SDS)
    sheet.append([None, "SDS MF3.5", "Кольца", "NBR", 22.42485, "Кольца для SDS 3.5"])
    sheet.append([None, None, "Двойное уплотнение", "SS304", 12, None])
    sheet.merge_cells("B2:B3")
    sheet.append([None, None, None, None, None, "Позиции не обозначенные в прайсе - по запросу"])
    sheet.append([None, "SDS 611", "Торцевое уплотнение", "NBR", 45, "Уплотнение для SDS 411"])
    path = tmp_path / "spare.xlsx"
    book.save(path)
    book.close()
    report = {}
    first, second = parse(path, DAY, report)
    assert first["values"]["retail_price"] == "22.42485"
    assert first["raw"]["references"][0]["cell"] == "E2"
    assert "SDS MF3.5" in second["values"]["name"]
    assert second["raw"]["references"][0]["merged"] == {"B": "B2"}
    assert [ref["row"] for ref in report["excluded"]] == [4, 5]


def test_empty_name_uses_own_execution_or_stays_in_report(tmp_path, xlsx):
    rows, report = _read(
        tmp_path / "parts.xlsx",
        xlsx,
        [
            HEADER,
            [None, "34", "C", 20, 1, "Торцевое уплотнение X1 до 70С"],
            [None, "34", "R", 25, 1, None, None, "исполнение до 120С"],
            [None, "34", "G", 32, 1, "Торцевое уплотнение X2 для гликоля"],
            [None, "34", "A", 35, 1],
            [
                None,
                "6",
                "EPDM",
                13.66,
                1,
                None,
                None,
                "для гликоля. Уплотнительное кольцо №6 для насоса",
            ],
            [None, "3, 5", "NBR", 43, "1 комплект"],
        ],
    )
    assert report["totals"]["number_positive_empty_F"] == 4
    title = rows[1]["values"]["name"]
    assert "120С" in title and "70С" not in title and "X1" not in title and "X2" not in title
    assert rows[1]["raw"]["references"][0]["support_rows"] == [2, 4]
    assert rows[3]["values"]["name"].startswith("Уплотнительное кольцо №6")
    assert rows[4]["values"]["name"].startswith("Комплект, NBR")
    assert [r["cell"] for r in report["excluded"]] == ["D5"]


def test_stable_repeats_and_price_conflicts(tmp_path, xlsx):
    path = tmp_path / "parts.xlsx"
    a = [None, "3", "NBR", 10, 2, "Кольцо для М1, М2"]
    b = [None, "3", "EPDM", "20 USD", 2, "Кольцо для М1, М2"]
    second = ["М2", *HEADER[1:]]
    before, _ = _read(path, xlsx, [HEADER, a, b, second, a])
    a[3] = 11
    after, _ = _read(path, xlsx, [second, a, HEADER, b, a])
    assert len(before) == len(after) == 2
    assert {r["source_key"] for r in before} == {r["source_key"] for r in after}
    assert len(after[0]["raw"]["references"]) == 2
    different = [*a[:3], 12, *a[4:]]
    parts, report = _read(path, xlsx, [HEADER, a, b, second, different])
    assert len(parts) == 3 and len(report["conflicts"]) == 1
    assert len({r["values"]["name"] for r in parts}) == 3
    parts, report = _read(path, xlsx, [HEADER, a, different, b])
    assert len(parts) == 1 and len(report["excluded"]) == 2


@pytest.mark.parametrize("price", ["=2+2", "3 EUR", "-3 $", "#DIV/0!"])
def test_unconfirmed_amount_fails_whole_book(tmp_path, xlsx, price):
    with pytest.raises(SourceFormatError):
        _read(tmp_path / "bad.xlsx", xlsx, [HEADER, [None, "1", "SS", price, 1, "Вал"]])


def test_refuse_new_layout_date_mismatch_empty_block_and_corrupt_file(tmp_path, xlsx):
    path = tmp_path / "bad.xlsx"
    part = [None, "1", "SS", 4, 1, "Вал"]
    for header in (
        [*HEADER[:3], "Розница USD 02.11.2026", *HEADER[4:]],
        ["M", "Номер", *HEADER[2:]],
    ):
        with pytest.raises(SourceFormatError):
            _read(path, xlsx, [HEADER, part, header, part])
    with pytest.raises(SourceFormatError, match="опустел"):
        _read(path, xlsx, [HEADER, part, MOTOR])
    path.write_bytes(b"<html/>")
    with pytest.raises(SourceFormatError):
        list(parse(path, DAY, {}))
