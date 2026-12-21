# tests/test_fiztech_parts.py
"""Регрессии по геометрии, ценам и совместимости комплектующих ФИЗТЕХ."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pdfplumber
import pytest

from app.infrastructure.sources.fiztech import equipment, spares


def _grid(second="СтН"):
    return SimpleNamespace(
        bbox=(0, 0, 50, 40),
        rows=[
            SimpleNamespace(
                cells=[(0, 0, 10, 20), (10, 0, 20, 20), (20, 0, 40, 10), (40, 0, 50, 20)]
            ),
            SimpleNamespace(cells=[(20, 10, 30, 20), (30, 10, 40, 20)]),
            SimpleNamespace(
                cells=[
                    (0, 20, 10, 30),
                    (10, 20, 20, 40),
                    (20, 20, 30, 40),
                    (30, 20, 40, 30),
                    (40, 20, 50, 30),
                ]
            ),
            SimpleNamespace(cells=[(0, 30, 10, 40), (30, 30, 40, 40), (40, 30, 50, 40)]),
        ],
        extract=lambda: [
            ["модель", "максимальное давление", "цена без НДС", "ваша цена"],
            ["Ст", second],
            ["Оф100в-1", "Ст - 40 МПа\nСтН - 60 МПа", "730", "-", "10"],
            ["Оф100в-2", "950", "11"],
        ],
    )


def test_merged_price_is_scoped_by_geometry():
    counts = Counter()
    rows = [equipment._item(c, "Импорт", []) for c in equipment._matrix(_grid(), counts)]
    assert counts == {"numeric": 2, "dashes": 1}
    assert [r["price"] for r in rows] == ["730", "730", "950"]
    assert rows[0]["bbox"] == rows[1]["bbox"]
    assert rows[0]["identity"] != rows[1]["identity"]
    assert rows[-1]["features"]["Максимальное давление"] == "60 МПа"


def test_invalid_or_lost_column_aborts():
    with pytest.raises(ValueError, match="повтор"):
        list(equipment._matrix(_grid("Ст"), Counter()))
    table = _grid()
    table.rows[2].cells[3] = None
    with pytest.raises(ValueError, match="границы|неполная"):
        list(equipment._matrix(table, Counter()))


def test_separate_material_restrictions():
    raw = "под приварку (Ст)\nвнеш. G1/2 - внутр. G1/2 (Ст, СтН)"
    assert "приварку" in equipment._conditional(raw, "Ст")
    assert equipment._conditional(raw, "СтН") == "внеш. G1/2 - внутр. G1/2"


def test_part_model_and_device_scope():
    def part(title, detail):
        cell = equipment.Cell(
            (0, 0, 10, 10),
            "цена без НДС",
            detail,
            {"Наименование комплектующих": detail},
            (),
            "7",
            "7",
        )
        return spares._part(title, cell)

    pin = "Упор L5 для d.40,50,63"
    assert part("МП2-Уф d.40", pin)["identity"] == part("МП2-Уф d.63", pin)["identity"]
    row = part("МП2-Уф d.50, d.63 РШ; ОШ", "МП2-Уф d.50 Узел стрелки")
    assert row["features"]["Диаметр совместимого прибора, мм"] == "50"
    conflict = part("МП3-Уф IP54 РШ", "МП3-Уф IP40 Обечайка")
    assert conflict["review"] and "IP54" in conflict["warning"] and "IP40" in conflict["warning"]


def test_anomaly_within_same_series_only():
    rows = [
        dict(
            price=v,
            raw_price=v,
            model="СР",
            features={"Материал": material, "Монтажная длина, м": length},
        )
        for material, values in [("СтН", ["10", "15", "20"]), ("МС", ["1000", "2", "1800"])]
        for length, v in enumerate(values, 1)
    ]
    spares._outliers(rows)
    assert [r["raw_price"] for r in rows if r.get("review")] == ["2"]


def test_clamp_identification_requires_full_legend():
    name = "Струбцина для снятия стрелки №4, №5 (СтН)"
    cell = equipment.Cell((0, 0, 1, 1), "цена без НДС", name, {"Название": name}, (), "150", "150")
    lines = [
        dict(
            top=10,
            text=f"Струбцина для снятия стрелки №{n} (СтН) — для стрелки диаметром {n + 2} мм",
        )
        for n in (4, 5)
    ]
    with pytest.raises(ValueError, match="диаметров"):
        spares._accessory("ПРИСПОСОБЛЕНИЕ ДЛЯ СНЯТИЯ СТРЕЛКИ", cell, lines[:1])
    rows = spares._accessory("ПРИСПОСОБЛЕНИЕ ДЛЯ СНЯТИЯ СТРЕЛКИ", cell, lines)
    assert [r["features"]["Диаметр стрелки, мм"] for r in rows] == ["6", "7"]


def _original(parser, digest):
    path = Path(".tmp/temp/fiztech") / (parser.__name__.split(".")[-1] + ".pdf")
    if not path.is_file() or sha256(path.read_bytes()).hexdigest() != digest:
        pytest.skip("Отсутствует контрольная редакция PDF поставщика")
    rows = []
    audit = Counter()
    with pdfplumber.open(path) as pdf:
        for page in pdf.pages:
            rows.extend(parser.parse(page))
            audit.update({k: v for k, v in page.fiztech_audit.items() if isinstance(v, int)})
    return rows, audit


def test_equipment_reference_pdf():
    rows, audit = _original(
        equipment, "8afce1f5396f528ec8547c88a585c79153bed4381d7fddbac513186eb3312706"
    )
    assert audit == Counter(tables=18, numeric=100, missing=2, dashes=8, requests=3)
    assert len(rows) == len({r["name"] for r in rows}) == 142
    assert {r["features"]["DN"]: r["price"] for r in rows if "(в сборе)" in r["name"]} == {
        "DN25": "4950",
        "DN32": "5100",
        "DN40": "5700",
        "DN50": "6000",
        "DN1": "4800",
        "DN3/2": "5200",
        "DN2": "6000",
        "DN5/2": "8300",
    }
    bends = [r for r in rows if r["model"].startswith("Оф") and "Импорт" in r["name"]]
    assert [r["price"] for r in bends if r["model"] == "Оф100в-1"] == ["815", "1550"]
    assert [r["price"] for r in bends if r["model"] == "Оф100в-4"] == ["815"]
    assert not any(
        "приварку" in r["features"]["Варианты присоединения"]
        for r in bends
        if r["features"]["Материал"] == "СтН"
    )
    directions = {
        (r["features"]["Резьба 1"], r["features"]["Резьба 2"])
        for r in rows
        if "Резьба 1" in r["features"]
    }
    assert len(directions) == 15
    assert ("внеш. G1/2", "внеш. М20*1,5") in directions
    assert sum(r["model"] == "БП" for r in rows) == 18


def test_spares_reference_pdf():
    rows, audit = _original(
        spares, "dadd89654addbe61ec22dd3922a9ddd99cd030a11d2f731b6af5ee0f4639e7f0"
    )
    assert audit == Counter(tables=45, numeric=403, dashes=5, requests=1)
    assert len(rows) == 406
    assert [r["price"] for r in rows[:5]] == ["260", "140", "120", "60", "6"]
    assert rows[4]["name"] == "МП2-Уф d.40 Узел стрелки"
    pins = [r for r in rows if r["name"] == "Упор L5 для d.40,50,63"]
    assert all(r["identity"] == pins[0]["identity"] for r in pins)
    assert Counter(r["price"] for r in pins) == {"7": 10, "330": 1}
    hoses = {
        (r["features"]["Материал"], r["features"]["Монтажная длина, м"]): r
        for r in rows
        if r["model"] == "СР"
    }
    assert hoses["МС", "L1"]["price"] == "2800"
    assert hoses["СтН", "L1"]["price"] == "3300"
    assert hoses["МС", "L2"]["raw_price"] == "4,00" and hoses["МС", "L2"]["review"]
    assert hoses["СтН", "L2"]["price"] == "4900" and not hoses["СтН", "L2"].get("review")
    assert any(r["model"].startswith("СР УВ") and r["price"] is None for r in rows)
    clamps = [r for r in rows if r["name"].startswith("Струбцина")]
    assert [r["features"]["Диаметр стрелки, мм"] for r in clamps] == ["2", "3", "4"]
    assert {r["price"] for r in clamps} == {"1500"}
