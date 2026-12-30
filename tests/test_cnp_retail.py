# tests/test_cnp_retail.py
"""Синтетическая геометрия прайса и контроль исходной публикации при её наличии."""

import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.cnp.retail import _parse_sheet, parse
from app.infrastructure.sources.cnp.retail_documents import Sheet, _title, key

ROOT = Path(".tmp/reports/cnp-3012")
CONTROL = Path("examples/cnp_checks")


@pytest.mark.skipif(
    not (ROOT / "nov.pdf").exists() or not (CONTROL / "CNP_CDM_2026-11-01.json").exists(),
    reason="Нет локальной сверки CNP",
)
def test_first_release_against_reference():
    expected = json.loads((CONTROL / "CNP_CDM_2026-11-01.json").read_text(encoding="utf-8"))
    pdf = ROOT / "nov.pdf"
    with pdf.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == expected["sha256"]
    report = {}
    records = list(parse(pdf, ROOT / "nov.xlsx", date(2026, 11, 1), report))

    assert len(records) == len({r["source_key"] for r in records})
    assert len(records) == len({(r["sheet"], r["row"]) for r in records})
    sections = json.loads((CONTROL / "CNP_sections_2026-11-01.json").read_text(encoding="utf-8"))
    for s in sections["sections"]:
        actual = report["sections"][s["bookmark"]]
        assert (s["start"], s["end"]) == (actual["start"], actual["end"])
        if s["title_on_page_1"]:
            assert actual["title"] == s["title_on_page_1"]
    by_code = {r["values"]["article"]: r for r in records if r["sheet"].startswith("CDM · ")}
    assert len(by_code) == 748
    assert sum(x["raw"]["source_terms"]["page"] == 3 for x in by_code.values()) == 92
    assert report["pages"]["3"]["models"] == 46
    assert Counter(r["values"]["price_flags"]["listed_price"] for r in by_code.values()) == {
        "numeric": 498,
        "on_request": 250,
    }
    for ref in expected["rows"]:
        row = by_code[ref["article"]]
        raw = row["raw"]
        assert row["values"]["name"] == ref["name"]
        assert raw["source_terms"]["page"] == ref["page"]
        assert bool(raw["source_terms"]["stock_program_mark"]) == ref["stock_program_mark"]
        assert row["values"]["listed_price"] == (
            str(ref["retail_usd"]) if ref["retail_usd"] else None
        )
        params = {v["name"]: (v["value"], v["unit"]) for v in raw["param"]}
        for fact in ref["attributes"] + expected["common_attributes"]:
            assert params[fact["name"]] == (fact["value"], fact["unit"])
        assert "Максимальная мощность" not in params
        assert raw["source_terms"]["limits"]["Максимальная мощность"] == "до 200 кВт"
    assert all("в комплекте:" not in r["values"]["name"] for r in records)
    assert any(
        "15%" in t and "25%" in t
        for r in records
        for t in r["raw"]["source_terms"]["conditions"]
        if r["sheet"].startswith("SDS · ")
    )
    assert any(q.get("by_size") for q in report["options"])
    assert not any("YE3-80M1-4-V1" in r["values"]["name"] for r in records)

    def facts(code):
        row = next(r for r in records if r["values"]["article"] == code)
        return {p["name"]: p["value"] for p in row["raw"]["param"]}

    assert "коленом под фланец" in facts("40WQ10-7-0.55EF(II)+ELB40WQ")["Исполнение"]
    assert facts("40WQ10-7-0.55EF(II)+ELB40WQ")["Номинальный напор"] == "7"
    assert "Частота вращения" not in facts("NISO50-32-160/0.55SWHZ")
    assert facts("NISO50-32-160/0.55SWFZ")["Материал проточной части"].endswith("SS304")
    assert facts("NM100-160/15SWH")["Мощность"] == "15"
    assert facts("PBS4CDM1-2C16LS")["Количество насосов"] == "4"
    assert facts("PFFS2CDM10-1DS16S")["Количество насосов"] == "2"
    assert facts("PDX-D01-N05")["Количество насосов"] == "1"
    assert facts("CDM1-2FDWPC")["Количество фаз"] == "1"
    assert "Мощность" not in facts("SP-8MSHRC")
    assert any(
        "35%" in t
        for r in records
        if r["sheet"].startswith("QY · ")
        for t in r["raw"]["source_terms"]["conditions"]
    )


def _sample():
    rows = {
        1: {1: "Мощность: до 50 кВт;"},
        2: {1: "Модель", 2: "Разборный", 5: "Моноблок", 8: "Мощность (кВт)"},
        3: {2: "Артикул", 3: "USD", 4: "Склад", 5: "Артикул", 6: "USD", 7: "Склад"},
        4: {1: "T-01", 2: "T-01A", 3: "104.8", 4: "v", 5: "T-01B", 6: "106", 8: "0.15"},
        5: {1: "T-02", 2: "T-02A", 3: "по запросу", 5: "T-02B", 6: "по запросу", 8: "0.37"},
        6: {1: "T-03", 2: "T-03A", 5: "T-03B", 8: "0.75"},
    }
    sheet = Sheet("T", rows, {(3, 1): (2, 1), (3, 8): (2, 8), (6, 3): (5, 3), (6, 6): (5, 6)})
    table = [
        [(2, v if v != "104.8" else "105", [i, 1, i + 1, 2]) for i, v in row.items()]
        for row in rows.values()
    ]
    report = dict(
        sections={"T": {"title": "T насосы", "start": 2}},
        pages={"2": dict(variants=0, models=0, differences=0)},
        differences=[],
    )
    return sheet, table, report


def test_parallel_prices_preserve_precise_raw_and_stop_at_merged_cell():
    first, second, *requested = _parse_sheet(*_sample())
    assert first["values"]["listed_price"] == "105"
    assert first["raw"]["quote"]["xlsx"] == "104.8"
    assert first["raw"]["source_terms"]["stock_program_mark"] == "v"
    assert second["raw"]["source_terms"]["stock_program_mark"] == ""
    assert first["values"]["article"] != second["values"]["article"]
    assert first["source_key"] != second["source_key"]
    assert (
        first["values"]["name"]
        == "T насосы, Разборный, Модель T-01, Артикул T-01A, Мощность (кВт) 0.15"
    )
    assert len(requested) == 4
    assert all(r["values"]["listed_price"] is None for r in requested)
    assert all(r["values"]["price_flags"]["listed_price"] == "on_request" for r in requested)
    sheet, table, report = _sample()
    sheet.rows[4][3] = "215"
    table[3][2] = (2, "215", [])
    assert next(_parse_sheet(sheet, table, report))["source_key"] == first["source_key"]


@pytest.mark.parametrize(("col", "value"), [(0, "T-99"), (1, "T-01A-R"), (2, "1999"), (6, "0.45")])
def test_conflicting_model_article_price_power_fail_before_output(col, value):
    sheet, table, report = _sample()
    table[3][col] = (2, value, [])
    with pytest.raises(SourceFormatError):
        next(_parse_sheet(sheet, table, report))


def test_unrecognized_section_or_truncated_pdf_has_no_partial_result(tmp_path):
    sheet, table, report = _sample()
    with pytest.raises(SourceFormatError):
        next(_parse_sheet(sheet, table[:4], report))
    with pytest.raises(SourceFormatError):
        _title("NISO нерж.", {key("NISO"): {"title": "NISO"}}, "NISO")
    with pytest.raises(SourceFormatError):
        next(parse(tmp_path / "broken.pdf", None, date.today(), {}))


def test_context_changed_in_one_format_cannot_change_active_publication():
    sheet, table, report = _sample()
    table[1][1] = (2, "Моноблок", [])
    with pytest.raises(SourceFormatError, match="контекст"):
        list(_parse_sheet(sheet, table, report))


def test_same_article_different_model_requires_review():
    sheet, table, report = _sample()
    sheet.rows[6][2] = "T-02A"
    table[5][1] = (2, "T-02A", [])
    with pytest.raises(SourceFormatError, match="Конфликт вариантов"):
        list(_parse_sheet(sheet, table, report))
