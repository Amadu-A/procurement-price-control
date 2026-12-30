# tests/test_ridan_special_archive.py
"""Сверка с отдельными файлами при наличии исходного архива Ридан вне Git."""

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from app.infrastructure.sources.ridan.special import parse

ROOT = Path("examples/ridan")
CONTROL = ROOT / "controls"


def _read(name: str):
    return json.loads((CONTROL / name).read_text(encoding="utf-8"))


def _check_drive(z: dict, r: dict):
    fields = {
        "input_V": "Входное напряжение",
        "output_V": "Выходное напряжение",
        "kW": "Мощность",
        "rated_A": "Номинальный выходной ток",
        "overload_A": "Ток перегрузки",
        "height_mm": "Высота",
        "width_mm": "Ширина",
        "depth_mm": "Глубина",
        "brake": "Тормозной ключ",
        "choke": "Дроссель",
    }
    params = {p["name"]: p["value"] for p in r["params"]}
    assert (
        r["name"] == z["name"] and r["model"] == z["model"] and r["discount"] == z["discount_group"]
    )
    assert {k: params.get(v) for k, v in fields.items()} == {k: z[k] for k in fields}
    assert bool(r["raw"].get("review")) == z["review_overload"]


def _check_examples(n: int, rows: list[dict], data: dict):
    by_code = {r["code"]: r for r in rows}
    if n == 2:
        assert by_code["088U0822R"]["status"] == "blocked"
        assert by_code["088U0822R"]["raw"]["cells"]["F"]["error"] == "#VALUE!"
        assert _read("cottage_links.json") == [
            {
                "row": v["row"],
                "old": v["from_code"],
                "new": v["to_code"],
                "type": v["kind"],
                "note": v["comment"],
            }
            for v in data["links"]
        ]
    if n == 4:
        assert {r["variant"] for r in rows if r["code"] == "015P2252"} == {
            "RV 32-510/2",
            "RV 40-180/2",
        }
    if n == 6:
        assert len(data["report"]["footers"]) == 23 and data["report"]["rounded"] == 37
        assert [(r["sheet"], r["row"]) for r in rows if r["status"] == "conflict"] == [
            ("DSF_DAS", i) for i in range(19, 27)
        ]
        assert "Гайка" in by_code["011L1167R"]["name"]
        assert (
            by_code["009G0101R"]["currency"] == "EUR"
            and not by_code["009G0101R"]["raw"]["rate_condition"]
        )
        assert (by_code["061F6170R"]["unit"], by_code["061F6170R"]["pack"]) == ("шт", "10")
        refrigerants = [p for p in by_code["025Z5035R"]["params"] if p["unit"] == "кВт"]
        assert len(refrigerants) == 5 and len({p["value"] for p in refrigerants}) > 1
    if n == 15:
        assert (
            "с поверкой" in by_code["060G7141RP"]["name"]
            and "без поверки" in by_code["060G7141R"]["name"]
        )
        assert "Только для" in by_code["084Z7267R"]["raw"]["footnote"]
        assert (
            "EV220WR" in by_code["042K0010R"]["name"] and "EV252WR" in by_code["042K5010R"]["name"]
        )
        assert not any(p["name"] == "Питание катушки" for p in by_code["032U9006R"]["params"])
    if n == 16:
        assert len(data["links"]) == 83 and data["date"] is None
        assert {r["rub"] for r in rows if r["page"] == 5} == {"8959.56"}
    if n == 17:
        assert data["rows"][-1]["status"] == "on_request" and data["rows"][-1]["code"] is None
        assert by_code["21RT0812R"]["unit"] is None and by_code["21RT0812R"]["raw"]["unknown_basis"]


@pytest.mark.skipif(
    not (CONTROL / "manifest.json").is_file(), reason="Вне Git — нет локального архива Ридан"
)
@pytest.mark.parametrize("n", (2, 4, 5, 6, 15, 16, 17))
def test_checked_special_documents(n: int):
    doc = next(v for v in _read("manifest.json")["files"] if v["n"] == n)
    path = next(ROOT.glob(doc["url"].split("/")[-1][:7] + "*"), None)
    if not path or sha256(path.read_bytes()).hexdigest() != doc["sha256"]:
        pytest.skip("Отсутствует контрольная редакция")
    data = parse(doc["key"], path)
    rows = [r for r in data["rows"] if r["code"]]
    assert len(rows) == doc["rows"] and len({r["code"] for r in rows}) == doc["unique_codes"]
    for row, z in zip(rows, _read(doc["control"]), strict=True):
        assert row["code"] == z["code"]
        raw = row["raw"]
        for key in ("net", "gross", "gross_RUB"):
            value = row.get("rub" if key == "gross_RUB" else key)
            if key in z and z[key] is not None:
                assert abs(Decimal(value) - Decimal(z[key])) < Decimal("0.00000001")
            elif key in z:
                assert value is None
        if n >= 15:
            assert row["page"] == z["page"] and abs(raw["y"] - z["y"]) < 0.1
        else:
            assert (row["sheet"], row["row"]) == (z["sheet"], z["row"])
        if n in (4, 5):
            assert raw["availability_code"] == z["status"]
        if n == 5:
            _check_drive(z, row)
        if n == 6:
            for field in (
                "header_row",
                "code_column",
                "net_column",
                "gross_column",
                "formula",
                "number_format",
                "price_header",
                "cells",
                "net_cached",
                "gross_cached",
            ):
                assert raw[field] == z[field]
    _check_examples(n, rows, data)
