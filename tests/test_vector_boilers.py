# tests/test_vector_boilers.py
"""Матрица котлов, границы чтения Word и идентичность исполнений КВ."""

import os
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from shutil import which

import pytest

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import dictionary
from app.domain.product_identity import Evidence, group_products
from app.infrastructure.sources import doc_prices
from app.infrastructure.sources.price_formats import file_format
from app.infrastructure.sources.vector_boilers import parse_text, parse_vector

SAMPLE = """Прайс на водогрейные котлы, 2027г.
|Модель котла|Мощность, МВт|Цена с НДС, тыс. руб.||
|||Газ/мазут|С мех. топкой (шнек/автоматика)|Уголь/|Уголь|С мех. топкой (ТШПм)|
|||||Дрова|||
|КВ-1,74|1,74|955,5|740/200|300|310||
Комплект поставки (входит в стоимость котла):
- термометры; манометры.
Дополнительная комплектация:
- насос.
Проектирование от 30 тыс. рублей."""


def original() -> Path:
    path = Path(os.getenv("PPC_TEST_VECTOR_FILE", "examples/price_vector_boilers_2026.doc"))
    if not path.is_file() or not which("antiword"):
        pytest.skip("Для сверки необходимы оригинал DOC ВЕКТОР и antiword")
    return path


def test_dynamic_matrix_and_price_basis(settings):
    def parse(text):
        return parse_text(text, None, settings, lambda *_: None)

    doc = parse(SAMPLE)
    rows = {r["source_key"].split(":")[-1]: r for r in doc.rows}
    assert doc.price_date is None and doc.counts["price_period"] == 2027
    assert doc.counts["empty_cells"] == 1 and len(rows) == 4 and "tshpm" not in rows
    assert rows["gas_oil"]["values"]["listed_price"] == "955500"
    taxed = parse_text(SAMPLE, None, settings, lambda *_: None, vat_rate="10")
    assert all(Decimal(r["values"]["vat_rate"]) == 10 for r in taxed.rows)
    assert all(r["raw"]["source_terms"]["vat_rate_source"] for r in taxed.rows)
    compound = rows["auger_automation"]
    assert compound["raw"]["source_terms"]["components_rub"] == ["740000", "200000"]
    assert compound["values"]["listed_price"] is compound["values"]["price_with_vat"] is None
    changed = parse(
        SAMPLE.replace("1,74", "1.74").replace("310", "299").replace("тыс. руб.", "руб.")
    )
    assert [r["source_key"] for r in doc.rows] == [r["source_key"] for r in changed.rows]
    assert list(changed.rows)[-1]["values"]["listed_price"] == "299"
    for old, new in (
        ("мех. топкой (ТШПм)", "запасной"),
        ("с НДС", "неясно"),
        ("740/200", "4/5/6"),
        ("310", "0"),
        ("МВт", "Гкал/ч"),
        ("||\nКомплект", "|\nКомплект"),
    ):
        with pytest.raises(SourceFormatError):
            parse(SAMPLE.replace(old, new))


def test_variant_identity_requires_confirmation(settings):
    doc = parse_text(SAMPLE, None, settings, lambda *_: None)
    a, b = [r["values"] for r in doc.rows][:2]
    items = [
        a,
        b,
        {**a, "article": a["model"], "manufacturer": "Другой завод"},
        {**a, "article": a["model"], "execution": None},
        {**a, "manufacturer": "ВЕКТОР", "model": "КВ-1,74"},
    ]
    groups = group_products({i: Evidence.from_values(v, i) for i, v in enumerate(items)})
    assert {frozenset(g) for g in groups.members} == {
        frozenset(g) for g in ((0, 4), (1,), (2,), (3,))
    }


def test_word_and_excel_streams(tmp_path):
    excel = Path("tests/fixtures/price.xls")
    disguised = tmp_path / "word.doc"
    disguised.write_bytes(excel.read_bytes())
    assert file_format(disguised) == "xls"
    disguised.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + bytes(512))
    with pytest.raises(SourceFormatError, match="OLE"):
        file_format(disguised)


def test_process_limits_and_missing_reader(monkeypatch, tmp_path):
    path = tmp_path / "input.doc"
    monkeypatch.setattr(doc_prices, "which", lambda _: None)
    with pytest.raises(SourceFormatError, match="требуется.*antiword"):
        doc_prices.extract_text(path, timeout=1, max_bytes=1024)
    monkeypatch.setattr(doc_prices, "which", lambda _: sys.executable)
    for command, message in (
        ("import time; time.sleep(8)", "время"),
        ("print('x'*5000)", "размер"),
        ("raise SystemExit(2)", "не смогла"),
    ):

        def spawn(_args, *, script=command, **kwargs):
            return subprocess.Popen([sys.executable, "-c", script], **kwargs)

        monkeypatch.setattr(doc_prices, "Popen", spawn)
        with pytest.raises(SourceFormatError, match=message):
            doc_prices.extract_text(path, timeout=1, max_bytes=1024)


def test_original_doc_and_all_prices(settings):
    path = original()
    assert file_format(path) == "doc"
    doc = parse_vector(path, {}, lambda *_: None, settings)
    assert doc.price_date is None and doc.counts["price_period"] == 2026
    assert doc.counts["base_models"] == doc.counts["matrix_rows"] == 24
    assert doc.counts["tables"] == 1 and doc.counts["empty_cells"] == 16
    assert doc.counts["variants"] == dict(
        coal=24, coal_wood=24, tshpm=12, auger_automation=20, gas_oil=24
    )
    rows = list(doc.rows)
    assert len({r["source_key"] for r in rows}) == len(rows) == 104
    scalar = [Decimal(r["values"]["price_with_vat"]) for r in rows if r["values"]["price_with_vat"]]
    assert len(scalar) == 84 and min(scalar) > 0 and sum(scalar) == 68796500
    by_variant = {(r["raw"]["source_model"], r["source_key"].split(":")[-1]): r for r in rows}
    controls = {
        ("КВ-0.1", "coal"): 162000,
        ("КВ-0.1", "coal_wood"): 168000,
        ("КВ-0.1", "gas_oil"): 162000,
        ("КВ-0.15", "gas_oil"): 170000,
        ("КВ-0.25", "coal_wood"): 343000,
        ("КВ-0.6", "tshpm"): 985000,
        ("КВ-0.7", "tshpm"): 1040000,
        ("КВ-1.16", "tshpm"): 1100000,
        ("КВ-1,74", "tshpm"): 1245000,
        ("КВ-2.5", "coal"): 955500,
        ("КВ-2.5", "tshpm"): 1845000,
        ("КВ-3.0", "tshpm"): 2335000,
        ("КВ-4.65", "gas_oil"): 1623000,
        ("КВ-6.0", "coal"): 2260000,
        ("КВ-7.56", "coal_wood"): 2633000,
    }
    for key, price in controls.items():
        assert Decimal(by_variant[key]["values"]["listed_price"]) == price
    for model, cell in {
        "КВ-0.2": "657/200",
        "КВ-0.5": "710/200",
        "КВ-0.6": "740/200",
        "КВ-0.7": "805/240",
        "КВ-1.5": "1200/240",
        "КВ-2.0": "1320/290",
        "КВ-4.65": "1825/290",
    }.items():
        terms = by_variant[model, "auger_automation"]["raw"]["source_terms"]
        assert terms["raw_price"] == cell
        assert terms["components_rub"] == [str(int(p) * 1000) for p in cell.split("/")]
    paired = [
        r["raw"]["source_terms"]["components_rub"] for r in rows if not r["values"]["listed_price"]
    ]
    assert Counter(p[1] for p in paired) == {"200000": 7, "240000": 8, "290000": 5}
    for r in rows:
        t = r["raw"]["source_terms"]
        assert t["document_mark"] == "Кочегар" and len(t["base_equipment"]) == 10
        assert len(t["optional_equipment"]) == 5 and len(t["services"]) == 3
        assert r["values"]["vat_mode"] == "included" and r["values"]["price_without_vat"] is None
        assert not r["values"].get("vat_rate") and not r["values"].get("mpn")
        for p in r["raw"]["param"]:
            assert dictionary().fact(**p)[1] is None, p
    settings.upload_max_bytes = 16
    with pytest.raises(SourceFormatError, match="размер"):
        parse_vector(path, {}, lambda *_: None, settings)
