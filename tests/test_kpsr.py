# tests/test_kpsr.py
"""Синтетическая книга с безопасной имитацией VBA и необязательная проверка оригинала."""

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from app.application.import_profile import import_hashes
from app.application.source_ports import SourceFormatError
from app.domain.specification_prices import source_tariffs
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.kpsr import HEADER, KpsrParser
from app.infrastructure.sources.kpsr_matrix import LAYOUT

CONFIG = dict(
    parser="kpsr_price",
    kpsr_discounts=dict(standard="63", regada="58", basis="Контрольный договор"),
)
STAMP = "КПСР 2.11-15-ХХ-1.1100-СЧ-1,6-1-150-У"
QUERY = "Клапан КПСР 2.11-15-4,0-1.1100-СЧ-1,6-1-150-У1"


def sample(price=110100, number=36, day="14.11.2025"):
    book = Workbook()
    tab = book.active
    tab.title = "Расчёт"
    tab.sheet_state = "hidden"
    tab.append([None, *HEADER])
    tab.append([None, "ТВВ", "КПСР", 100, 15, "1.1100", 2, "СЧ", 1, price, number, STAMP])
    for name, (header, start, discount, _) in LAYOUT.items():
        sheet = book.create_sheet(name)
        sheet["E3" if name == "Под привод" else "D3"] = "с " + day
        sheet[start + str(header - 1)] = "Цена РФ (RUB), без НДС"
        sheet[discount + str(header - 1)] = 0.63
        sheet[start + str(header)] = 15
        sheet["Z29"] = "#REF!"
        sheet["Z30"] = "#N/A"
        sheet["Y40"] = "=1/0"
    out = BytesIO()
    book.save(out)
    book.close()
    with ZipFile(out, "a") as z:
        z.writestr("xl/vbaProject.bin", b"synthetic inert test marker")
    return out.getvalue()


def parse(settings, path, config=CONFIG):
    return KpsrParser(settings).parse_configured(path, config, lambda *_: None)


def properties(row):
    return {f["name"]: f["value"] for f in row["raw"]["param"]}


def test_only_explicit_profile_accepts_macro_book(tmp_path, settings):
    path = tmp_path / "test.xlsm"
    path.write_bytes(data := sample())
    with pytest.raises(SourceFormatError):
        GenericParser(settings).validate_zip(path)
    parsed = parse(settings, path)
    assert parsed.price_date.isoformat() == "2025-11-14" and path.read_bytes() == data
    assert parsed.counts["matrices"]["ref_errors"] == 8
    (first,) = parsed.rows
    assert first["values"]["price_without_vat"] == "46242.00"
    assert first["values"]["discount_included"] is True
    assert first["raw"]["source_terms"]["base_without_vat"] == "110100.00"
    assert not first["values"].get("vat_rate") and not first["values"].get("mpn")
    assert properties(first)["Код привода"] == "1.1100"
    path.write_bytes(sample(120000, 89))
    config = dict(CONFIG, kpsr_discounts=dict(CONFIG["kpsr_discounts"], regada="50"))
    (updated,) = parse(settings, path, config).rows
    assert updated["source_key"] == first["source_key"]
    assert updated["values"]["price_without_vat"] == "60000.00"

    def hashes(c):
        return import_hashes(
            dict(kind="xlsx", adapter="generic", config=c, full_catalog=True), "v1"
        )

    assert hashes(CONFIG)["import_profile_hash"] != hashes(config)["import_profile_hash"]
    assert hashes(CONFIG)["key_profile_hash"] == hashes(config)["key_profile_hash"]
    path.write_bytes(sample("=42+1"))
    with pytest.raises(SourceFormatError):
        parse(settings, path)


def test_kpsr_source_if_available(settings):
    path = Path("examples/РПЛ_price.xlsm")
    if not path.exists():
        pytest.skip("Коммерческая книга хранится вне Git")
    result = parse(settings, path)
    counts = result.counts
    assert counts["sheets"] == 9 and counts["hidden_sheets"] == 3
    assert (
        counts["distinct_numbers"]
        == counts["distinct_combinations"]
        == counts["unique_items"]
        == 1216
    )
    assert counts["product_types"] == {"КПСР": 1056, "КССР": 114, "РА": 46}
    assert counts["standard"] == 685 and counts["regada"] == 519 and counts["unconfirmed"] == 12
    assert counts["distinct_labels"] == 1190 and counts["repeated_labels"] == 18
    assert counts["special_gate"] == 22 and counts["incomplete_labels"] == 10
    assert counts["matrices"]["positive"] == 1410 and len(counts["accessories"]) == 3
    rows = {r["row"]: r for r in result.rows}
    for n, (base, net) in {
        2: (42100, 15577),
        7: (56300, 20831),
        19: (61900, 22903),
        35: (110100, 46242),
        212: (128500, 53970),
        519: (126600, 53172),
        561: (112700, 47334),
        612: (69600, 25752),
        876: (332000, 122840),
        931: (810000, 299700),
    }.items():
        assert rows[n]["values"]["price_without_vat"] == f"{net}.00"
        assert rows[n]["raw"]["source_terms"]["base_without_vat"] == f"{base}.00"
    for r in rows.values():
        f = properties(r)
        assert not r["values"].get("mpn") and "Пропускная способность Kv" not in f
        assert r["values"]["vat_mode"] == "excluded" and not r["values"].get("vat_rate")
        if f["Исходная маркировка"] == "Катрабел":
            assert f["Тип клапана"] == "Смесительный" and "Номинальное давление" not in f
        if f.get("Тип привода") == "Пневматический":
            assert f["Ручной дублёр"].startswith(
                "С " if f["Код привода"].endswith("10") else "Без "
            )
        if f.get("Код привода") in ("1.4142", "1.4146"):
            assert r["values"]["price_without_vat"] is None
            with pytest.raises(PriceUnavailable):
                source_tariffs({"source_terms": r["raw"]["source_terms"]}, {})
    assert properties(rows[35])["Класс герметичности"] == "IV"
    assert properties(rows[212])["Производитель привода"] == "REGADA"
    assert properties(rows[212])["Усилие привода"] == "1100"
    assert properties(rows[192])["Модель привода"] == "ST mini"
    assert properties(rows[612])["Материал корпуса"] == "Серый чугун"
    assert properties(rows[612])["Температурное исполнение"] == "150"
    assert properties(rows[7])["Серия"] != properties(rows[19])["Серия"]
    assert properties(rows[666])["Код запорности"] != properties(rows[907])["Код запорности"]
