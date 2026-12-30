# tests/test_newinex.py
"""Схемы NEWINEX, связанные режимы и независимая OEM-цена."""

import json
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.infrastructure.sources.drive_facts import modes
from app.infrastructure.sources.newinex import NewinexParser
from tests.newinex_books import dump, workbook
from tests.supplier_books import facts, original

FILE = "price_Ньюинекс_19112026.xlsx"
STARTER = "УПП SRM-B-XX"
FILTER = "NFI-0450-0,4S 450A"


def test_single_input_current_is_not_invented_for_second_mode():
    params = {}
    data = modes(
        params, {"Номинальный входной ток": ("38,5", "А"), "Мощность двигателя": ("18,5/22", "кВт")}
    )
    assert params["Номинальный входной ток"] == ("38.5", "А")
    assert [r["Мощность двигателя"]["value"] for r in data] == ["18.5", "22"]
    assert all(len(r) == 1 for r in data)


def test_all_newinex_sheets(settings):
    doc = original(NewinexParser, settings, "price_Ньюинекс_2026.xlsx")
    rows = {r["values"]["article"]: r for r in doc.rows}
    assert doc.price_date is None and len(rows) == len(doc.rows) == 225
    assert all(r["raw"]["source_period"] == 2026 for r in doc.rows)
    assert not any(terms(r).get("file_date") for r in doc.rows)
    assert [s["lines"] for s in doc.counts["sheet_counts"].values()] == [
        15,
        10,
        16,
        17,
        32,
        32,
        26,
        15,
        5,
        20,
        23,
        7,
        7,
    ]
    assert all(
        r["values"]["currency"] is None and r["values"]["vat_mode"] == "unknown" for r in doc.rows
    )
    assert all(r["raw"]["source_terms"]["oem_discount_percent"] == "25" for r in doc.rows)
    for code, price, oem in [
        ("SRM-B-15-M", 29891, "22418.25"),
        ("SRM-B-5,5-A", 21121, "15840.75"),
        ("SRM-B-0,75", 12343, "9257.25"),
        ("SRM-B-0,75-K", 9384, "7038.00"),
    ]:
        r = rows[code]
        assert (
            Decimal(r["values"]["listed_price"]) == price
            and r["raw"]["source_terms"]["oem_price"] == oem
        )
        assert facts(r)["Встроенный байпас"] == "да"
    for code, power in [("SRM-B-115-M", "110"), ("SRM-B-18,5", "18")]:
        assert facts(rows[code])["Мощность двигателя"] == power and rows[code]["raw"]["issue"]
    assert {
        (facts(r)["Количество фаз"], facts(r)["Входное напряжение"])
        for r in doc.rows
        if r["sheet"].endswith("-KM")
    } == {("1", "220"), ("3", "380")}
    for r in [rows[a] for a in ("DST-1.5-KS-IP65", "DST-2.2-KS-IP65", "DST-4-KS-IP65")]:
        assert facts(r)["Степень защиты"] == "IP65" and r["raw"]["anchors"]["H"] == "H6"
    assert [[v["value"] for v in m.values()] for m in rows["DST-1,5-K"]["raw"]["modes"]] == [
        ["5", "3.8", "1.5"],
        ["5.8", "5.1", "2.2"],
    ]
    for code, value in [("ACL-0020-0M70-0,4SL", "0.7"), ("OCL-0020-0M35-0,4SL", "0.35")]:
        r = rows[code]
        assert facts(r)["Индуктивность"] == value and "Мощность двигателя" not in facts(r)
        assert r["raw"]["unverified_power"]["value"] == 7.5
    assert "Сопротивление" not in facts(rows["RXLG-60"])
    assert facts(rows["RXLG-200-320R-H- 200 Вт 320 Ом"])["Сопротивление"] == "320"
    assert facts(rows["CP-SRM-B-XX-K"])["Тип изделия"] == "Панель управления"


def terms(row):
    return row["raw"]["source_terms"]


@pytest.fixture
def parse(settings, tmp_path):
    def run(book, filename=FILE, currency="RUB"):
        path = tmp_path / "upload.xlsx"
        path.write_bytes(dump(book))
        options = dict(original_filename=filename, commercial={"currency": currency})
        doc = NewinexParser(settings).parse_configured(path, options, lambda *_: None)
        assert doc.price_date is None
        rows = {r["values"]["article"]: r for r in doc.rows}
        assert len(rows) == len(doc.rows)
        return rows

    return run


def test_synthetic_starters_and_codes(parse):
    rows = parse(workbook())
    assert len(rows) == 34 and len({r["sheet"] for r in rows.values()}) == 13
    assert all(r["source_key"] == "newinex-" + fingerprint([code]) for code, r in rows.items())
    for r in rows.values():
        assert r["values"]["model"] == r["values"]["mpn"]
        assert terms(r)["mpn_origin"] == "model"
        assert terms(r)["file_date"] == "2026-11-19"
        assert terms(r)["newinex"] and terms(r)["oem_confirmed"] is False
        assert r["values"]["currency"] == "RUB" and r["values"]["vat_mode"] == "unknown"
    small = rows["SRM-B-0,75"]
    assert small["values"]["name"] == (
        "УПП SRM-B со встроенным байпасом SRM-B-0,75, 0,75 кВт, 175х95х92 Пластик, 1 кг"
    )
    assert facts(small)["Масса"] == "1000" and facts(small)["Материал корпуса"] == "Пластик"
    assert small["raw"]["columns"]["C"] == " 175х95х92 Пластик"
    assert terms(small)["oem_cell"] == "F5"
    assert terms(small)["oem_source_value"] == "9257.25"
    assert terms(small)["oem_price"] == "9257.25"
    assert rows["SRM-B-15-M"]["values"]["name"] == (
        "УПП SRM-B-M со встроенным байпасом SRM-B-15-M, 15 кВт, 185х210х348х325, монтаж 140х305, 5,5 кг"
    )
    assert facts(rows["SRM-B-15-M"])["Монтажные размеры"] == "140×305"
    assert rows["SRM-B-15-M"]["raw"]["assumed_units"] == {"C5": "мм", "D5": "мм"}
    assert rows["SRM-B-5,5-A"]["raw"]["assumed_units"] == {"C5": "мм", "D5": "кг"}
    assert facts(rows["SRM-B-5,5-A"])["Материал корпуса"] == "алюминий"
    assert "210,5х390х215" in rows["SRM-B-7,5-K"]["values"]["name"]
    for code, power in (("SRM-B-115-M", "110"), ("SRM-B-18,5", "18")):
        assert facts(rows[code])["Мощность двигателя"] == power
        assert rows[code]["raw"]["issue"]
    panel = rows["CP-DST-ХХ-К"]
    assert panel["values"]["name"] == "Панели управления CP-DST-ХХ-К"
    assert panel["values"]["model"] == "CP-DST-ХХ-К"
    assert not ({"Мощность двигателя", "Размеры", "Масса"} & facts(panel).keys())
    assert terms(panel)["retail_only"] is True


def test_converter_modes_are_bound_and_anchors_are_real_merges(parse):
    rows = parse(workbook())
    sealed = rows["DST-1.5-KS-IP65"]
    assert sealed["values"]["name"] == (
        "Преобразователи частоты DST-KS-IP65 DST-1.5-KS-IP65, 3 фазы 380 В, "
        "вх. ток 5/5,8 А, вых. ток 3,8/5,1 А, 1,5/2,2 кВт, 272х110х150 мм, 2 кг"
    )
    assert sealed["values"]["retail_price"] == "24107.59" and terms(sealed)["retail_only"]
    assert terms(sealed)["oem_price"] == "18080.69"
    assert Decimal(terms(sealed)["oem_source_value"]) == Decimal("18080.69445")
    assert [[v["value"] for v in m.values()] for m in rows["DST-1,5-K"]["raw"]["modes"]] == [
        ["5", "3.8", "1.5"],
        ["5.8", "5.1", "2.2"],
    ]
    assert rows["DST-4-KS-IP65"]["raw"]["anchors"]["H"] == "H6"
    assert rows["DST-4-KS-IP65"]["raw"]["param_sources"]["Масса"] == "H6"
    assert facts(rows["DST-4-KS-IP65"])["Масса"] == "2000"
    assert facts(rows["DST-4-KS"])["Серия"] == "DST-KS"
    first, other = rows["DST-0,75-KM-1"], rows["DST-18-KM"]
    assert "1 фаза 220 В" in first["values"]["name"]
    assert "3 фазы 380 В" in other["values"]["name"]
    assert (first["raw"]["supply_cell"], other["raw"]["supply_cell"]) == ("A5", "A7")
    assert facts(other)["Номинальный входной ток"] == "38.5"
    assert "Масса" not in facts(other) and "кг" not in other["values"]["name"]
    assert len(other["raw"]["modes"]) == 2
    assert all("Номинальный входной ток" not in m for m in other["raw"]["modes"])


def test_filter_current_and_unverified_power(parse):
    rows = parse(workbook())
    low, high = rows["NFI-0420-0,4S 420A"], rows[FILTER]
    assert rows["NFI-0005-0,4S 5 A"]["values"]["model"] == "NFI-0005-0,4S"
    assert high["values"]["model"] == "NFI-0450-0,4S"
    assert high["source_key"] != low["source_key"]
    assert facts(low)["Номинальный ток"] == "420"
    assert facts(high)["Номинальный ток"] == "450"
    assert terms(high)["stock_status"] == "под заказ"
    assert terms(high)["current_conflict"]["confirmed"]
    assert terms(high)["current_conflict"]["url"].endswith("450a.html")
    assert high["raw"]["columns"]["C"] == 420 and high["raw"]["columns"]["A"] == FILTER
    assert high["raw"]["param_sources"]["Номинальный ток"] == "A8"
    assert high["raw"]["unverified_power"]["label"] == "Мощность двигателя, Вт"
    assert high["raw"]["unverified_power"]["cell"] == "D8"
    assert "Мощность двигателя" not in facts(high)
    assert "220" not in high["values"]["name"]
    assert not high["values"].get("available_quantity")


def test_new_conflict_does_not_inherit_the_verified_resolution(parse):
    book = workbook()
    book["ЭМС фильтры"]["C8"] = 415
    changed = parse(book)[FILTER]
    assert "Номинальный ток" not in facts(changed)
    assert not terms(changed)["current_conflict"]["confirmed"]
    assert changed["raw"]["columns"]["C"] == 415


def test_unconfirmed_designation_and_conflicting_power(parse):
    book = workbook()
    extra = "NFI-0005-0,4S 5 A нестандарт"
    book["ЭМС фильтры"]["A6"] = extra
    book["Резисторы"]["C7"] = 450
    rows = parse(book)
    assert rows[extra]["values"]["mpn"] == extra
    assert "Номинальный ток" not in facts(rows[extra])
    resistor = rows["RXLG-500-75R-H-J 500 Вт 75 Ом"]
    assert resistor["raw"]["columns"]["C"] == 450 and terms(resistor)["warnings"]
    assert "Мощность резистора" not in facts(resistor)
    assert facts(resistor)["Сопротивление"] == "75"


def test_accessories_keep_execution_and_unit(parse):
    rows = parse(workbook())
    small = rows["RXLG-60"]
    assert facts(small)["Мощность резистора"] == "60"
    assert "Сопротивление" not in facts(small)
    assert (
        small["values"]["name"]
        == "Тормозной резистор RXLG (алюминий) RXLG-60, 60 Вт, 110х37х19 мм, 0,1 кг"
    )
    assert rows["RXLG-200-320R-H- 200 Вт 320 Ом"]["values"]["mpn"] == "RXLG-200-320R-H-"
    for ohm in (75, 90):
        resistor = rows[f"RXLG-500-{ohm}R-H-J 500 Вт {ohm} Ом"]
        assert facts(resistor)["Сопротивление"] == str(ohm)
        assert resistor["values"]["name"].count("500 Вт") == 1
    empty = rows["RXLG-1200-35R-H-М 1200 Вт 35 Ом"]
    assert not {"Размеры", "Масса"} & facts(empty).keys()
    assert empty["values"]["name"].endswith("1200 Вт 35 Ом")
    for code, induction in (
        ("ACL-0020-0M70-0,4SL", "0.7"),
        ("OCL-0020-0M35-0,4SL", "0.35"),
        ("OCL-0080-087U-0,4SL", "0.087"),
        ("OCL-0090-078U-0,4SL", "0.078"),
    ):
        row = rows[code]
        assert facts(row)["Индуктивность"] == induction
        assert "Мощность преобразователя частоты" not in facts(row)
        assert row["raw"]["unverified_power"]["cell"] == f"C{row['row']}"
        assert row["raw"]["unverified_power"]["label"] == "Мощность ПЧ, Вт"


def test_independent_prices_and_missing_amounts(parse):
    book = workbook()
    page = book[STARTER]
    page["F5"] = 125.785
    row = parse(book)["SRM-B-0,75"]
    assert terms(row)["oem_price"] == "125.79"
    assert Decimal(row["values"]["listed_price"]) == 12343
    page["E5"] = 520.499
    row = parse(book)["SRM-B-0,75"]
    assert terms(row)["oem_price"] == "125.79"
    assert row["values"]["listed_price"] == "520.50"
    page["F5"] = None
    page["E6"] = None
    rows = parse(book)
    assert not terms(rows["SRM-B-0,75"]).get("oem_price")
    assert rows["SRM-B-0,75"]["values"]["listed_price"] == "520.50"
    assert terms(rows["SRM-B-18,5"])["oem_price"]
    assert not rows["SRM-B-18,5"]["values"].get("listed_price")
    page.unmerge_cells("F3:F4")
    page.delete_cols(6)
    row = parse(book)["SRM-B-37"]
    assert not terms(row).get("oem_price")
    assert Decimal(row["values"]["listed_price"]) == 9000


def test_order_and_filename_do_not_define_identity(parse):
    book = workbook()
    old = parse(book, "price_Ньюинекс_2026.xlsx", None)
    assert all(r["values"]["currency"] is None for r in old.values())
    assert all(r["raw"]["source_period"] == 2026 for r in old.values())
    assert not any(terms(r).get("file_date") for r in old.values())
    book.move_sheet(STARTER, offset=3)
    page = book[STARTER]
    for a, b in zip(page[5], page[6], strict=True):
        a.value, b.value = b.value, a.value
    new = parse(book, "новый_29022028.xlsx")
    assert new["SRM-B-0,75"]["row"] == 6
    assert terms(new["SRM-B-0,75"])["file_date"] == "2028-02-29"
    assert {k: v["source_key"] for k, v in old.items()} == {
        k: v["source_key"] for k, v in new.items()
    }
    with pytest.raises(SourceFormatError):
        parse(book, "новый_29022027.xlsx")


def test_series_link_is_not_a_product_link(parse):
    book = workbook()
    url = "https://newinex.example/series/srm/"
    book[STARTER]["H5"].hyperlink = url
    rows = parse(book)
    for code in ("SRM-B-0,75", "SRM-B-37"):
        row = rows[code]
        assert row["raw"]["series_links"] == {"H5": url}
        assert url not in row["values"].values()
    assert not rows["DST-4-K"]["raw"]["series_links"]


@pytest.mark.parametrize(
    ("series", "cell", "content"),
    [
        ("KM", "A7", None),
        ("KM", "A7", "1 ФАЗА 220В"),
        ("KM", "A8", "код заказной"),
        ("KS-IP65", "I3", "Закупка"),
    ],
)
def test_bad_converter_headers_fail_closed(parse, series, cell, content):
    book = workbook()
    book["ПЧ DST-XX-" + series][cell] = content
    with pytest.raises(SourceFormatError):
        parse(book)


@pytest.mark.parametrize("defect", ["missing", "foreign", "duplicate", "oem", "base", "current"])
def test_corrupt_book_cannot_publish_partial_prices(parse, defect):
    book = workbook()
    if defect == "missing":
        book.remove(book["Входные дроссели"])
    elif defect == "foreign":
        book["УПП SRM-B-XX-K"].title = "УПП SRM-B-XX-Z"
    elif defect == "duplicate":
        book[STARTER]["A6"] = "SRM-B-0,75"
    elif defect == "current":
        book["ПЧ DST-XX-K"]["C3"] = "Номинальный входной ток"
    else:
        book[STARTER]["F5" if defect == "oem" else "E5"] = "повреждено"
    with pytest.raises(SourceFormatError):
        parse(book)


def test_newinex_dated_original(settings):
    doc = original(NewinexParser, settings, FILE, "RUB")
    assert sha256((Path("examples") / FILE).read_bytes()).hexdigest() == (
        "ec461b2b405a1cb8987d1e536d4b78cc4fa4a9b74a8821ba8f1f9351fb7b6188"
    )
    rows = {r["source_key"]: r for r in doc.rows}
    assert doc.price_date is None and len(rows) == len(doc.rows) == 225
    assert sum(len(r["raw"].get("modes", ())) == 2 for r in doc.rows) == 95
    assert sum("unverified_power" in r["raw"] for r in doc.rows) == 34
    assert sum(r["values"]["model"] == r["values"]["article"] for r in doc.rows) == 194
    assert Counter(terms(r).get("stock_status") for r in doc.rows) == {
        None: 182,
        "на складе": 17,
        "под заказ": 26,
    }
    assert Counter(terms(r)["price_kind"] for r in doc.rows) == {"Прайс": 194, "РРЦ": 31}
    control = Path("examples/Newinex_Codex/controls/expected.json")
    if not control.is_file():
        pytest.skip("Контрольная выгрузка NEWINEX не предоставлена")
    expected = json.loads(control.read_text("utf8"))
    assert set(rows) == {e["source_key"] for e in expected}
    for e in expected:
        row = rows[e["source_key"]]
        raw, values, conditions = row["raw"], row["values"], terms(row)
        assert (row["sheet"], row["row"]) == (e["sheet"], e["row"])
        for key in ("article", "mpn", "model", "name"):
            assert values[key] == e[key]
        assert (values["currency"], values["vat_mode"]) == ("RUB", "unknown")
        assert (values["price_quantity"], values["price_unit"]) == ("1", "шт.")
        assert conditions["currency_source"] == "profile"
        retail = e["price_kind"] == "РРЦ"
        assert conditions["price_kind"] == e["price_kind"]
        assert bool(conditions.get("retail_only")) == retail
        assert values["retail_price" if retail else "listed_price"] == e["base"]
        assert conditions["file_date"] == "2026-11-19"
        assert conditions["file_date_source"] == "filename"
        assert conditions["oem_confirmed"] is False and conditions["oem_currency"] == "RUB"
        assert conditions["oem_price"] == e["oem"]
        assert conditions.get("stock_status") == e["stock_status"]
        assert (raw["price_cell"], conditions["oem_cell"]) == (e["price_cell"], e["oem_cell"])
        assert ("unverified_power" in raw) == ("power_unit_check" in e["checks"])
        assert ("current_conflict" in raw) == ("current_conflict" in e["checks"])
        if e["sheet"].startswith("УПП "):
            assert bool(conditions["warnings"]) == ("power_code_check" in e["checks"])
        if "current_conflict" in e["checks"]:
            assert facts(row)["Номинальный ток"] == "450"
            assert raw["columns"]["C"] == 420
