# tests/test_ridan_thermal_archive.py
"""Сверка с контрольными файлами владельца только при наличии соответствующего архива."""

import json
from collections import Counter
from decimal import Decimal
from hashlib import file_digest
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import pytest

from app.infrastructure.sources.ridan.thermal import parse


def _read(path: Path) -> list | dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


@pytest.fixture(scope="module")
def edition():
    root = Path("examples/ridan")
    manifest = next(root.glob("**/controls/manifest.json"), None)
    if not manifest:
        pytest.skip("Не задан локальный комплект RP.HE")
    controls = manifest.parent
    files = {f["key"]: f for f in _read(manifest)["files"]}
    pdf = next(controls.parent.glob("2065316*.pdf"), None)
    zip_path = next(controls.parent.glob("2065317*.zip"), None)
    if not pdf or not zip_path:
        pytest.skip("Не найдена старая редакция RP.HE для контроля")
    for path, key in ((pdf, "thermal_pdf"), (zip_path, "thermal_zip")):
        with path.open("rb") as stream:
            assert file_digest(stream, "sha256").hexdigest() == files[key]["sha256"]
    with pymupdf.open(pdf) as doc:
        assert doc.get_toc() == _read(controls / "RPHE_toc.json")
    with ZipFile(zip_path) as z:
        books = {k: z.read(k) for k in z.namelist() if k.endswith(".xlsx")}
    result = parse(pdf, books)
    assert result["date"] == "2026-09-14"
    assert json.dumps(result, ensure_ascii=False)
    return result, controls, files["thermal_zip"]["members"]


def test_all_prices_commercial_statuses_and_origins(edition):
    result, controls, members = edition
    rows, rep = result["rows"], result["report"]
    assert len(rows) == 2730 and rep["unique_codes"] == 2653 and rep["code_multiset_equal"]
    assert len(rep["pdf"]["pages"]) == 107
    assert {p["page"]: p["overlays"] for p in rep["pdf"]["pages"] if p["overlays"]} == {
        65: 40,
        66: 30,
    }
    assert rep["pdf"]["availability"] == {"1": 1219, "2": 89, "3": 1083, "unknown": 304}
    assert [b["pairs"] for b in rep["books"]] == [40, 120, 528, 79, 973, 66, 36, 147, 599, 107]
    assert sum(b["inferred"] for b in rep["books"]) == 109
    assert {b["file"]: (b["sha256"], [t["sheet"] for t in b["sheets"]]) for b in rep["books"]} == {
        m["path"]: (m["sha256"], m["sheets"]) for m in members
    }
    assert all(t["count"] > 0 for b in rep["books"] for s in b["sheets"] for t in s["tables"])

    def base(r):
        return r["code"], Decimal(r["net"]), Decimal(r["gross"]), r["status"]

    def pdf_key(r):
        return r["page"], r["y"], *base(r)

    def book_key(r):
        return r["sheet"], r["row"], r["cols"], bool(r.get("status_inferred_column")), *base(r)

    numeric = [r["raw"] for r in rows if r["code"]]
    assert Counter(pdf_key(r["pdf"]) for r in numeric) == Counter(
        map(pdf_key, _read(controls / "RPHE_prices_2695.json"))
    )
    assert Counter(book_key(r["excel"]) for r in numeric) == Counter(
        map(book_key, _read(controls / "03_thermal_zip.json"))
    )
    assert all(r["pdf"]["code"] == r["excel"]["code"] for r in numeric)
    assert {x["code"]: set(x["differences"]) for x in rep["differences"]} == {
        x["code"]: set(x["differences"]) for x in _read(controls / "RPHE_differences.json")
    }
    assert sum(r["availability"] == "наличие требует уточнения" for r in rows) == 9
    assert {r["code"] for r in rows if r["status"] == "conflict"} == {
        f"082X852{i}R" for i in range(9)
    }
    assert len([r for r in rows if r["code"] == "088H223300R"]) == 6
    assert all(not d["conflict"] for d in rep["duplicates"])


def test_request_models(edition):
    result, controls, _ = edition
    request = [r for r in result["rows"] if not r["code"]]
    assert len(request) == len({r["variant"] for r in request}) == 35
    assert all(r["status"] == "on_request" and not r["net"] and not r["gross"] for r in request)
    assert all(len(r["params"]) == 3 for r in request)
    expected = _read(controls / "RPHE_on_request.json")
    assert [{k: r["raw"]["pdf"][k] for k in expected[0]} for r in request] == expected


def test_visual_control_examples(edition):
    result, _, _ = edition
    items = {r["code"]: r for r in result["rows"]}
    first = items["013G9001R"]
    assert first["name"] == (
        "Термостатические элементы для установки на клапаны Ридан TR-N c присоединительной "
        "резьбой М30×1,5, 013G9001R, TR 9001 Ultra, С жидкостным встроенным температурным "
        "датчиком, Диапазон настройки температуры, °С 6–28"
    )
    assert first["model"] == "TR 9001 Ultra"
    assert first["raw"]["path"] == [
        "Радиаторные терморегуляторы и запорные радиаторные клапаны",
        "Термостатические элементы радиаторных терморегуляторов",
    ]
    assert (first["page"], first["raw"]["pdf"]["printed_page"]) == (8, 6)
    assert "15–28" in items["013G9015R"]["name"]
    assert "Ultra" not in items["013G8001R"]["name"]
    assert "выносным" in items["013G9006R"]["name"]
    assert "кожуха" in items["013G9501R"]["name"]
    assert items["003L8152R3"]["row"] == 7 and "1,2 м" in items["003L8152R3"]["name"]
    assert "1 м" in items["003L8152R"]["name"]
    assert items["015P4235"]["raw"]["pdf"]["printed"] == ["2 365,63", "2 886,07"]
    assert items["088U0785R"]["raw"]["pdf"]["printed"] == ["26", "31,72"]
    assert items["004B2025R"]["params"][0]["value"] == "10"
    assert items["004B2025R"]["model"] == "XB-26R"
    assert "XB 06L-1" not in items["004B2025R"]["name"]
    assert "6 бар" in items["065Z0428R"]["name"] and "130 °С" not in items["065Z0428R"]["name"]
    assert "10 бар" in items["065Z0439R"]["name"] and "110 °С" not in items["065Z0439R"]["name"]
    facts = {p["name"]: p["value"] for p in items["065B3050R"]["params"]}
    assert facts["Материал"] == "чугун" and facts["Максимальная температура"] == "150"
    materials = {p["name"]: p["value"] for p in items["082X6100RL"]["params"]}
    assert materials["Материал корпуса"] == "высокопрочный чугун"
    assert materials["Материал седла"] == "нержавеющая сталь"
    assert items["065H0019R"]["model"] is None
    assert items["082H0210R"]["model"] is None
    assert "для AMZ" in items["082H0210R"]["name"]
    kit = items["333U0180R"]
    assert (kit["status"], kit["net"], kit["gross"], kit["cell"]) == (
        "numeric",
        "63.86",
        "77.91",
        "J276:K276",
    )
    assert kit["raw"]["pdf"]["gross"] == "3.00"
    assert {
        (link["to_code"], link["quantity"])
        for link in result["links"]
        if link["from_code"] == "333U0180R"
    } == {("084Z0180R", 1), ("084Z7267R", 1)}
