# tests/test_valtec_reference.py
"""Независимая сверка всего локального эталона VALTEC по точным координатам."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter

import pytest
from openpyxl import load_workbook

from app.infrastructure.sources.generic import GenericParser
from app.presentation.schemas import SourceConfig

BOOK = Path("examples/Valtec_price.xlsx")
PROFILE = Path("tests/fixtures/valtec_profile.json")
EXPECTED_SHA = "5a25dbc8381cc80e09e911d21c2174590bc48ae346be05e525c75cb7e09c8924"


def golden_rows() -> tuple[list[dict], dict]:
    """Локальный оракул использует известные адреса, а не распознавание полей."""
    workbook = load_workbook(BOOK, data_only=False, keep_links=False)
    try:
        sheet = workbook["Лист_1"]
        assert (sheet.max_row, sheet.max_column, len(sheet.merged_cells.ranges)) == (
            3630,
            18,
            10704,
        )
        rows = []
        groups = Counter()
        active = {}
        for n in range(5, sheet.max_row + 1):
            code, article, name, unit, brand, retail, wholesale = [
                sheet[f"{letter}{n}"].value for letter in "AEHOPQR"
            ]
            if article is None:
                assert code and name and all(v is None for v in (unit, brand, retail, wholesale))
                indent = sheet[f"H{n}"].alignment.indent
                level = int(indent / 2) + 1
                assert indent == (level - 1) * 2
                active = {depth: pair for depth, pair in active.items() if depth < level}
                active[level] = (name.strip(), code)
                groups[level] += 1
            else:
                parents = [active[level] for level in range(1, max(active) + 1)]
                rows.append(
                    {
                        "sheet_name": sheet.title,
                        "row_number": n,
                        "item_code": code,
                        "article": article,
                        "name": name.strip(),
                        "brand": brand,
                        "unit": unit,
                        "retail_price": format(Decimal(str(retail)).normalize(), "f"),
                        "wholesale_price": format(Decimal(str(wholesale)).normalize(), "f"),
                        "category_path": [pair[0] for pair in parents],
                        "category_codes": [pair[1] for pair in parents],
                    }
                )
        return rows, dict(groups)
    finally:
        workbook.close()


@pytest.mark.skipif(not BOOK.is_file(), reason="Локальный коммерческий XLSX VALTEC отсутствует")
def test_real_valtec_matches_independent_golden_matrix(settings):
    sha = hashlib.sha256(BOOK.read_bytes()).hexdigest()
    assert sha == EXPECTED_SHA, (
        "Изменилась книга VALTEC. Сверьте структуру и обновите независимый эталон."
    )
    expected, levels = golden_rows()
    assert len(expected) == 3446 and levels == {1: 18, 2: 37, 3: 120, 4: 3, 5: 2}
    assert sum(row["brand"] is None for row in expected) == 402
    assert Counter(row["unit"] for row in expected) == {
        "шт": 3199,
        "пог. м": 204,
        "компл": 25,
        "рул": 13,
        "упак": 4,
        "м2": 1,
    }
    assert len({row["article"] for row in expected}) == len(expected)
    BOOK.with_name("Valtec_expected.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    config = SourceConfig.model_validate_json(PROFILE.read_text(encoding="utf-8")).model_dump(
        mode="json", exclude_none=True
    )
    started = perf_counter()
    actual = GenericParser(settings).parse_configured(BOOK, config, lambda *_: None)
    elapsed = perf_counter() - started
    indexed = {row["source_key"]: row for row in actual.rows}
    expected_ids = {row["item_code"] for row in expected}
    missing = expected_ids - indexed.keys()
    extra = indexed.keys() - expected_ids
    differences, mismatches = Counter(), []
    normalize_unit = {
        "шт": "шт.",
        "пог. м": "пог. м",
        "компл": "компл.",
        "рул": "рул.",
        "упак": "упак.",
        "м2": "м²",
    }
    for row in expected:
        code = row["item_code"]
        if code not in indexed:
            continue
        parsed = indexed[code]
        comparison = {
            **parsed["raw"],
            "sheet_name": parsed["sheet"],
            "row_number": parsed["row"],
            "category_path": parsed["values"]["category_path"],
            "category_codes": parsed["group_codes"],
        }
        for field, value in row.items():
            found = comparison[field]
            equal = Decimal(found) == Decimal(value) if field.endswith("_price") else value == found
            if not equal:
                differences[field] += 1
                mismatches.append({"code": code, "row": row["row_number"], "field": field})
        for field, correct in (
            ("normalized_unit", parsed["values"]["unit"] == normalize_unit[row["unit"]]),
            (
                "selected_price",
                Decimal(parsed["values"]["price_with_vat"]) == Decimal(row["wholesale_price"]),
            ),
        ):
            if not correct:
                differences[field] += 1
                mismatches.append({"code": code, "row": row["row_number"], "field": field})
    report = {
        "sha256": sha,
        "expected_items": len(expected),
        "actual_items": len(actual.rows),
        "missing_items": len(missing),
        "extra_items": len(extra),
        "duplicate_items": len(actual.rows) - len(indexed),
        "field_mismatches": sum(differences.values()),
        "category_mismatches": sum(differences[k] for k in ("category_path", "category_codes")),
        "price_mismatches": sum(
            differences[k] for k in ("retail_price", "wholesale_price", "selected_price")
        ),
        "differences_by_field": dict(differences),
        "mismatches": mismatches,
        "missing_codes": sorted(missing),
        "extra_codes": sorted(extra),
        "price_date": actual.price_date.isoformat(),
        "parser_seconds": round(elapsed, 3),
        "counts": actual.counts,
    }
    directory = Path(".tmp/reports")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "valtec_comparison.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    assert not any(
        report[key]
        for key in (
            "missing_items",
            "extra_items",
            "duplicate_items",
            "field_mismatches",
            "category_mismatches",
            "price_mismatches",
        )
    )
    assert report["price_date"] == "2026-10-19"
    assert actual.counts["retail_prices"] == actual.counts["wholesale_prices"] == 3446
    assert actual.counts["categories"] == 180 and actual.counts["categorized_rows"] == 3446
    assert actual.counts["max_category_depth"] == 5
    assert indexed["AAM051004"]["group_codes"] == ["A00000000", "AA0000001", "AA0000003"]
    assert indexed["TVT1505OX"]["group_codes"] == [
        "ASC000000",
        "ASCT00000",
        "ASCTV0000",
        "ASCTVP000",
        "ASCTVT000",
    ]
