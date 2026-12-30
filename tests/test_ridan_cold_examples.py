# tests/test_ridan_cold_examples.py
"""Сверка с редакцией архива на 28 декабря 2026 года при наличии локальных исходников."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from app.infrastructure.sources.ridan.cold import parse

ROOT = Path("examples/ridan")
CONTROL = ROOT / "controls"


def _number(value):
    return None if value is None else Decimal(str(value))


def _workbook_rows(rows: list[dict], expected: list[dict], number: int) -> None:
    by = {(r["sheet"], r["row"], r["raw"]["code_column"]): r for r in rows}
    assert len(by) == len(rows)
    for check in expected:
        col = check.get("col", "A" if number in (7, 12) else "B")
        row = by[check["sheet"], check["row"], col]
        raw = row["raw"]
        assert row["code"] == check["code"] and raw["cols"] == check["cols"]
        for field in ("hidden_row", "hidden_sheet"):
            if field in check:
                assert raw[field] == check[field]
        for field in ("net", "gross"):
            key = ("pack_" if number == 12 else "") + field
            value = row[key]
            if field == "gross" and check[key] == "0":
                assert row["hidden"] and value is None and raw["prices"][1]["value"] == "0"
            elif check[key] is not None:
                assert abs(_number(check[key]) - _number(value)) < Decimal("0.00000001")
            else:
                assert value is None
        if number == 12:
            assert _number(row["net"]) == _number(check["piece_net"]) and row["gross"] is None
            assert row["pack"] == check["min_order"] and row["availability"] == check["status"]
            for field in ("min_stock", "min_order", "stock_program"):
                assert row[field] == check[field]
        elif not raw["hidden_sheet"]:
            assert raw.get("stock") == check["status"]


@pytest.mark.parametrize("number", range(7, 15))
def test_full_reference(number: int):
    manifest = CONTROL / "manifest.json"
    if not manifest.exists():
        pytest.skip("Локальный архив не входит в Git")
    source = json.loads(manifest.read_text("utf8"))["files"][number - 1]
    path = ROOT / source["url"].split("/")[-1]
    ref = CONTROL / source["control"]
    if (
        not path.exists()
        or not ref.exists()
        or hashlib.sha256(path.read_bytes()).hexdigest() != source["sha256"]
    ):
        pytest.skip("Отсутствует соответствующая редакция Ридан")
    result = parse(source["key"], path)
    json.dumps(result, ensure_ascii=False)
    report = result["report"]
    expected = json.loads(ref.read_text("utf8"))
    rows = result["rows"]
    if number in (13, 14):
        actual = Counter(
            (y["sheet"], y["row"], x["from_code"], x["to_code"])
            for x in result["links"]
            for y in x["occurrences"]
        )
        assert actual == Counter((x["sheet"], x["row"], x["danfoss"], x["ridan"]) for x in expected)
        if number == 13:
            assert report["links"]["pairs"] == 773 and report["links"]["multiple"] == 148
            assert {x["to_code"] for x in result["links"] if x["from_code"] == "023Z0012"} == {
                "023Z5008R",
                "023B7028R",
            }
        else:
            assert len(result["links"]) == 568 and report["links"]["pairs"] == 547
            assert any(x["to_code"] == "148С2125R" for x in result["links"])
        return
    assert len(rows) == len(expected) and report["codes"] == source["unique_codes"]
    if number in (8, 9):

        def price(row):
            return row["page"], row["code"], Decimal(row["net"]), Decimal(row["gross"])

        assert Counter(map(price, rows)) == Counter(map(price, expected))
        for expected_row, row in zip(expected, rows, strict=True):
            # На стр. 18 и 20 контроль привязан к линии кода, не к правой цене.
            raw = row["raw"]
            assert row["code"] == expected_row["code"]
            assert raw["top"] < expected_row["y"] < raw["bottom"]
            assert min(abs(expected_row["y"] - y) for y in (raw["y"], raw["code_y"]) if y) < 0.6
    else:
        _workbook_rows(rows, expected, number)
    by_code = {r["code"]: r for r in rows}
    if number == 8:
        assert (
            by_code["141R8602"]["name"]
            == "Спиральный компрессор Ридан RCM09E4LB7CA, под пайку, промышленная упаковка 12 шт., 141R8602"
        )
        assert {x["model"] for x in rows if x.get("ambiguous_code")} == {
            "RCH18N4LC5CA",
            "RCH22N4LC5CA",
        }
        assert "141R3507" not in by_code
    if number == 9:
        assert by_code["171R1670"]["model"] == "R5G13E4K"
        assert any(
            p["value"] == "42,3 / 27,0" and "LP/HP" in p["name"]
            for p in by_code["171R1670"]["params"]
        )
        assert by_code["171R2225"]["model"] == "R2C5E4B"
    if number == 10:
        assert report["reference"]["codes"] == 522 and len(report["reference"]["unused"]) == 7
        assert set(report["reference"]["repeats"]) == {"149C2015R", "149C2020R"}
        assert by_code["149C2020R"]["raw"]["disputed_columns"]
        assert "2412+183R" in by_code and by_code["018F6801R"]["net"] == "35"
        assert len(by_code["148B3770R"]["raw"]["components"]) == 3
        assert len(by_code["027V3225R"]["raw"]["components"]) == 5
    if number == 11:
        assert report["hidden"] == {"sheets": 3, "positive": 75, "no_price": 45}
        assert by_code["111B0303R"]["gross"] is None
        assert sum(x["code"] == "211H2210R" for x in rows) == 4
        assert all(
            r["status"] == "conflict" for r in rows if r["sheet"] == "RD-113W" and not r["hidden"]
        )
        assert any(
            x["from_code"] == "021H8344R" and x["to_code"] == "210B0504R1" for x in result["links"]
        )
