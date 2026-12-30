# tests/test_metallservis_books.py
"""Проверка чтения двух половин BIFF и сверка сырых строк до группировки тарифов."""

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import xlrd

from app.infrastructure.sources.metallservis.books import _parse, parse_book

_ROOT = Path("examples/Metallservis_Codex")


class _Sheet:
    name = "Лист1"
    ncols = 9
    nrows = 18

    def __init__(self):
        self.rows = [[""] * self.ncols for _ in range(self.nrows)]
        self.horizontal_page_breaks = [(10, 0, 255)]
        self.merged_cells = [(4, 5, 0, 4), (7, 8, 0, 4), (11, 12, 0, 4), (7, 9, 8, 9)]
        self.rows[2][5] = "Прайс-лист   от   18.06.2026  07:04"
        self.rows[3][0] = "Пробный прайс"
        self.rows[4][0] = "Прокат"
        self.rows[5][:4] = ["Марка", "размер", "ЕД. изм.", "цена"]
        self.rows[6][:4] = ["кл А3  А400;500", "; 2,5; 2,5 ;3", "т", "12\u00a0345,67"]
        # Группа с левой стороны, шапка и начало товарных строк с правой.
        self.rows[7][0] = "Круг"
        self.rows[5][5:] = ["", "диаметр", "ЕД.изм", "Цена"]
        self.rows[6][5:] = ["", "80", "т", 2123.45]
        self.rows[7][5:] = ["АД1", "10 ; 12", "т", "33.33"]
        self.rows[11][0] = "Круг (продолжение)"
        self.rows[12][:4] = ["", "диаметр", "Ед.изм", "Цена"]
        self.rows[13][1] = "14 ; 16"
        self.rows[14][:4] = ["Сплав", "10", "т", 0.0]
        self.rows[12][5:] = ["Комплект", "", "уп", ""]

    def row_values(self, r, start=0):
        return self.rows[r][start:]

    def cell_value(self, r, c):
        return self.rows[r][c]

    def row_slice(self, r, start, end):
        return [
            xlrd.sheet.Cell(xlrd.XL_CELL_NUMBER if isinstance(v, float) else xlrd.XL_CELL_TEXT, v)
            for v in self.rows[r][start:end]
        ]


def test_print_order_and_raw_values():
    sheet = _Sheet()
    parsed = _parse(sheet)
    assert parsed["stamp"] == "2026-06-18T07:04:00+03:00"
    assert parsed["stamp_raw"] == sheet.rows[2][5]
    assert (parsed["groups"], parsed["headers"]) == (2, 3)
    left, right, continued, zero, missing = parsed["rows"]
    assert left["tokens"] == ["2,5", "2,5", "3"]
    assert left["display"] == "Прокат кл А3 А400;500"
    assert left["raw"]["row"] == sheet.rows[6][:4]
    assert left["price"] == "12345.67"
    assert (right["address"], right["price_address"], right["block"], right["group_address"]) == (
        "F7",
        "I7",
        "F6",
        "A8",
    )
    assert right["display"] == "Круг" and right["price"] == "2123.45"
    assert continued["page"] == 1 and continued["side"] == "right"
    assert continued["tokens"] == ["10", "12", "14", "16"]
    assert continued["continued"] == [["B14", "14 ; 16"]]
    assert zero["page"] == 2 and zero["price"] == "0"
    assert zero["group"] == "Круг"
    assert missing["display"] == "Круг Комплект"
    assert not missing["tokens"] and missing["price"] is None
    sheet.horizontal_page_breaks = []
    assert _parse(sheet) == parsed


@pytest.mark.parametrize(
    ("r", "c", "value"),
    [
        (11, 0, "Другая группа"),
        (12, 1, "толщина"),
        (12, 3, "Валюта"),
        (12, 2, "Объём"),
        (7, 8, "1 23.45"),
        (6, 3, "55 USD"),
        (6, 4, "Вторая таблица"),
        (2, 5, "Прайс без даты"),
        (3, 0, ""),
    ],
)
def test_broken_structure_or_unexplained_continuation(r, c, value):
    sheet = _Sheet()
    sheet.rows[r][c] = value
    with pytest.raises(ValueError):
        _parse(sheet)


@pytest.mark.parametrize("with_header", [True, False])
def test_title_carried_before_first_price(with_header):
    sheet = _Sheet()
    sheet.merged_cells.append((8, 9, 5, 9))
    sheet.rows[8][5] = "Такелаж"
    sheet.rows[11][0] = "Такелаж (продолжение)"
    sheet.rows[13][:4] = ["Трос", "2", "км", "480"]
    if with_header:
        sheet.rows[9][5:] = sheet.rows[12][:4]
    else:
        sheet.rows[14][:4] = sheet.rows[13][:4]
        sheet.rows[13][:4] = sheet.rows[12][:4]
    rows = _parse(sheet)["rows"]
    assert rows[3]["display"] == "Такелаж Трос"
    assert rows[3]["block"] == ("A13" if with_header else "A14")
    sheet.rows[12][1] = "ширина"
    with pytest.raises(ValueError, match="шапка"):
        _parse(sheet)
    sheet.rows[11][0] = "Другая группа"
    with pytest.raises(ValueError, match="границы"):
        _parse(sheet)


def test_damaged_book_and_read_limits():
    with pytest.raises(ValueError, match="повреждена книга"):
        parse_book("x.xls", bytes.fromhex("D0CF11E0A1B11AE1") + bytes(512))
    with pytest.raises(ValueError, match="OLE"):
        parse_book("x.xls", b"<html>")
    with pytest.raises(ValueError, match="размера"):
        parse_book("x.xls", bytes(11), settings=SimpleNamespace(upload_max_bytes=10))
    with pytest.raises(ValueError, match="ячеек"):
        _parse(_Sheet(), SimpleNamespace(upload_max_cells=100, upload_max_rows=100))


def _archive():
    path = _ROOT / "controls/manifest.json"
    if not path.is_file():
        pytest.skip("Оригиналы и сверка МЕТАЛЛСЕРВИС не входят в репозиторий")
    manifest = json.loads(path.read_text("utf-8-sig"))
    archive = _ROOT / "examples" / manifest["file"]
    assert sha256(archive.read_bytes()).hexdigest() == manifest["sha256"]
    return archive, manifest


def export_archive(destination: Path):
    """Формат verify_fixture.py actual. Промышленные данные читаются только из ZIP."""
    archive, manifest = _archive()
    destination.mkdir(parents=True, exist_ok=True)
    with ZipFile(archive) as source:
        for name in source.namelist():
            book = parse_book(name, source.read(name))
            output = destination / Path(name).with_suffix(".json").name
            output.write_text(json.dumps(book["rows"], ensure_ascii=False, indent=1), "utf8")
    return manifest


def test_raw_export_against_controls(tmp_path):
    actual = tmp_path / "actual"
    manifest = export_archive(actual)
    for entry in manifest["members"]:
        name = Path(entry["file"]).with_suffix(".json").name
        expected = json.loads((_ROOT / "controls" / name).read_text("utf-8-sig"))
        rows = json.loads((actual / name).read_text("utf8"))
        assert len(rows) == entry["price_rows"]
        assert sum(len(row["continued"]) for row in rows) == entry["continued"]
        assert sum(len(row["tokens"]) or 1 for row in rows) == entry["variants"]
        assert sum(Decimal(row["price"]) == 0 for row in rows) == entry["zeros"]
        for row, ref in zip(rows, expected, strict=True):
            assert Decimal(row["price"]) == Decimal(ref["price"])
            assert {k: row[k] for k in ref if k != "price"} == {
                k: v for k, v in ref.items() if k != "price"
            }


def test_book_without_saved_breaks_retains_all_blocks():
    archive, manifest = _archive()
    with ZipFile(archive) as source:
        for entry in manifest["members"]:
            data = source.read(entry["file"])
            book = xlrd.open_workbook(file_contents=data, formatting_info=True)
            sheet = book.sheet_by_index(0)
            sheet.horizontal_page_breaks = []
            result = _parse(sheet)
            assert result["breaks"] == entry["breaks"]
            assert result["headers"] == entry["headers"]
            assert " ".join(result["stamp_raw"].split()) == entry["price_time"]
            assert result == parse_book("новое_имя.xls", data)
