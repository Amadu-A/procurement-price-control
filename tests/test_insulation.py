# tests/test_insulation.py
"""Контроль артикулов, геометрии, ценовых матриц и пересчёта упаковок теплоизоляции."""

import os
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.domain.characteristics import dictionary
from app.domain.product_identity import Evidence, group_products
from app.domain.specification_quantities import PriceUnavailable, order_units
from app.infrastructure.sources.katvul import KatvulParser
from app.infrastructure.sources.kflex import KflexParser


def original(glob):
    for folder in (Path(os.environ.get("PPC_TEST_EFI_GAZ_DIR", "examples")), Path("examples")):
        if file := next(folder.glob(glob), None):
            return file
    pytest.skip("Оригинал прайса не предоставлен")


def parse(cls, path, settings):
    config = {"original_filename": path.name}
    if cls is KflexParser:
        config["commercial"] = {"vat_rate": 22}
    return cls(settings).parse_configured(path, config, lambda *_: None)


def commercial(row, unit, quantity):
    v = row["values"]
    values = {
        **v,
        **{
            k: Decimal(v[k]) if v.get(k) else None
            for k in ("pack_quantity", "price_quantity", "listed_price")
        },
        "source_terms": row["raw"]["source_terms"],
        "catalog_parameters": row["raw"]["param"],
    }
    result = order_units(dict(unit=unit, quantity=quantity), values)
    return (values["listed_price"] * result.price_factor * result.quantity).quantize(
        Decimal("0.01")
    ), result.actual


def facts(row):
    fields = row["raw"]["param"]
    for f in fields:
        assert dictionary().normalized(f["name"], f["value"], f["unit"] or "")[3] is None, f
    return {f["name"]: f["value"] for f in fields}


def test_supplement_does_not_conflict_with_raw_case():
    from app.domain.catalog_characteristics import raw_parameters

    params = [{"name": "Исполнение", "value": "IN CLAD GREY"}]
    assert list(raw_parameters({"param": params, "execution": "IN CLAD Grey"})) == [
        ("Исполнение", "IN CLAD GREY", "")
    ]
    assert len(list(raw_parameters({"param": params, "execution": "IN CLAD Black"}))) == 2


def test_named_cutwool_marking_needs_brand_dimensions_and_series():
    def records(value, product_brand):
        return {
            0: Evidence.from_values(
                {"model": "CUTWOOL CL-Protect М100-18.20.1000", "brand": "CUTWOOL"}, 1
            ),
            1: Evidence.from_values({"mpn": value, "brand": product_brand}, 2),
        }

    assert len(group_products(records("CL-Protect М100-18.20.1000", "CUTWOOL")).members) == 1
    for name, brand in (
        ("CL-Protect Outside М100-18.20.1000", "CUTWOOL"),
        ("CL-Protect М100-18.30.1000", "CUTWOOL"),
        ("CL-Protect М100-18.20.1000", "Другой"),
    ):
        assert len(group_products(records(name, brand)).members) == 2


@pytest.mark.parametrize("filename", ["price_K_FLEX*", "K-FLEX*ROCK.xlsx"])
def test_kflex_real_commercial_units_and_geometry(settings, filename):
    parsed = parse(KflexParser, original(filename), settings)
    rows = {r["source_key"]: r for r in parsed.rows}
    assert len(rows) == len(parsed.rows) == 3955 and str(parsed.price_date) == "2026-01-01"
    rock = [r for r in rows.values() if "K-ROCK" in r["values"]["name"]]
    assert Counter(r["values"]["name"].split()[0] for r in rock) == {
        "Цилиндр": 324,
        "Угол": 195,
        "Тройник": 195,
    }
    for r in rock:
        if r["values"]["name"].startswith("Цилиндр"):
            assert commercial(r, "шт.", 2)[0] == Decimal(r["values"]["listed_price"]) * 2
    assert commercial(rows["R604261080BARPS"], "шт.", 1)[0] == Decimal("11677.64")
    for art, amount in zip(
        ("85PS0001012P1", "85PS0002512P1", "85PS0005012P1"), ("21.6", "8.64", "4.32"), strict=True
    ):
        assert Decimal(rows[art]["raw"]["source_terms"]["source_multiple"]) == Decimal(amount)
    assert sum(k.startswith("0") for k in rows) == 310
    assert sum(isinstance(r["raw"]["source_cells"]["B"], (int, float)) for r in rows.values()) == 25
    assert Counter(r["values"]["price_unit"] for r in rows.values()) == {
        "м": 2086,
        "шт.": 1497,
        "м²": 339,
        "коробка": 23,
        "упак.": 10,
    }
    assert all(
        Decimal(r["values"]["listed_price"]) > 0
        and r["values"]["currency"] == "RUB"
        and r["values"]["vat_mode"] == "included"
        and Decimal(r["values"]["vat_rate"]) == 22
        for r in rows.values()
    )
    assert sum(1 for r in rows.values() if not r["raw"]["source_terms"]["source_multiple"]) == 1
    assert (
        sum(
            1
            for r in rows.values()
            if Decimal(r["raw"]["source_terms"]["source_multiple"] or 0) % 1
        )
        == 3
    )
    ff = {k: facts(r) for k, r in rows.items()}
    for key, field, expected in (
        ("R060152155PED", "Внутренний диаметр изоляции", "15"),
        ("800032101PEG", "Ширина", "1000"),
        ("850TA057052", "Размеры", "57×57×52"),
        ("85T90K09018CL", "Толщина теплоизоляции", "9"),
        ("85T90K09018CL", "Размеры", "18×18"),
        ("R85GK1204K03SL", "Длина", "2.5"),
        ("R85GK1204K03SL", "Площадь", "3"),
        ("850CL020020", "Вес", "220"),
        ("R85CFGS00070", "Размер", "75/80"),
        ("850PC021030", "Количество в упаковке", "100"),
    ):
        assert ff[key][field] == expected
    assert "Толщина теплоизоляции" not in ff["850TA057052"]
    for code in (
        "R13022214403",
        "85LA0L25100CL",
        "R85LA25100TCS",
        "850TA061052",
        "R604261080BARPS",
    ):
        assert rows[code]["raw"]["diagnostics"]
    for code, unit, qty, total in (
        ("20018LR1080BNUP", "м", 1, "146.40"),
        ("20018LR1080BNUP", "шт.", 1, "146.40"),
        ("20018LR1080BNUP", "шт.", 2, "292.80"),
        ("20018LR1080BNUP", "упак.", 1, "6148.80"),
        ("R060152155PED", "м", 1, "19.32"),
        ("R060152155PED", "шт", 1, "38.64"),
        ("R060152155PED", "упак", 1, "8500.80"),
        ("800032101PEG", "упак", 1, "3568.50"),
        ("R85CFGS00040", "упак", 1, "49190.40"),
        ("R06006214403", "коробка", 1, "2293.60"),
        ("R06006214403", "м", 53, "4587.20"),
        ("850PC021030", "упак", 1, "4532.30"),
        ("13060215582", "упак", 1, "1315.57"),
        ("R604261080BARPS", "м", 1, "11677.64"),
    ):
        assert commercial(rows[code], unit, qty)[0] == Decimal(total)
    with pytest.raises(PriceUnavailable):
        commercial(rows["13060215582"], "м", 1)
    assert rows["09080005508"]["values"]["name"] == rows["R09080215508"]["values"]["name"]
    assert rows["R06006214403"]["values"]["unit"] == "м"


def test_cutwool_original_prices_axes_and_packs(settings):
    doc = parse(KatvulParser, original("price_katvul*"), settings)
    cov = doc.counts["sheet_coverage"]
    assert len(cov) == 10 and len(doc.rows) == len({r["source_key"] for r in doc.rows}) == 3926
    assert len({(r["sheet"], r["row"]) for r in doc.rows}) == 3926
    totals = Counter()
    dates = Counter()
    for reports in cov.values():
        for b in reports:
            totals.update({k: v for k, v in b.items() if isinstance(v, int)})
            dates[b["date"]] += 1
    assert totals == Counter(priced=3874, mats=52, zero=230, empty=81) and dates == {
        "2024-07-01": 20,
        "2024-07-10": 1,
    }
    assert str(doc.price_date) == "2024-07-01" and doc.counts["filename_date"] == "2026-09-16"
    assert all(not r["values"]["mpn"] and not r["values"]["article"] and facts(r) for r in doc.rows)
    controls = {}
    for r in doc.rows:
        v = r["values"]
        f = facts(r)
        assert (
            v["vat_mode"] == ("included" if v["price_unit"] == "м²" else "unknown")
            and v.get("vat_rate") is None
        )
        controls[v["series"], v["size"]] = r
        if note := f.get("Конструктивное примечание"):
            assert "45" in note and f["Угол отвода"] == "90"
    for series, size, price in (
        ("CL", "Ø18×20 мм", 153),
        ("CL", "Ø21×40 мм", 354),
        ("CL", "Ø38×50 мм", 548),
        ("CL-AL", "Ø18×20 мм", 209),
        ("CL-Protect", "Ø18×20 мм", 289),
        ("CL-Protect (НФ)", "Ø18×20 мм", 240),
        ("CL-Protect Outside", "Ø18×20 мм", 343),
        ("FO", "Ø21×20 мм", 234),
        ("FO-AL", "Ø21×20 мм", 272),
        ("FO-Protect", "Ø21×20 мм", 303),
        ("FO-Protect (НФ)", "Ø21×20 мм", 297),
        ("FO-Protect Outside", "Ø21×20 мм", 323),
        ("FT", "Ø18×20 мм", 246),
        ("FT-AL", "Ø18×20 мм", 249),
        ("FT-Protect", "Ø18×20 мм", 286),
        ("FT-Protect (НФ)", "Ø18×20 мм", 273),
        ("FT-Protect Outside", "Ø18×20 мм", 326),
    ):
        assert Decimal(controls[series, size]["values"]["listed_price"]) == price
    for series, size, price, pack in (
        ("MT-Protect", "10800×1000×20 мм", 773, "8348.40"),
        ("MT-LAM", "12000×1000×20 мм", 455, "5460"),
        ("MT-LAM-Protect", "12000×1000×20 мм", 804, "9648"),
        ("MP", "2400×1000×40 мм", 779, "1869.60"),
        ("MP-AL", "2400×1000×40 мм", 843, "2023.20"),
        ("MP-Protect", "2400×1000×40 мм", 1179, "2829.60"),
        ("MP-Protect", "2400×1000×120 мм", 2056, "4934.40"),
    ):
        row = controls[series, size]
        assert Decimal(row["values"]["listed_price"]) == price
        assert commercial(row, "упак", 1)[0] == Decimal(pack)
    mat = controls["MT-Protect", "10800×1000×20 мм"]
    assert commercial(mat, "м²", 20) == (Decimal("15460"), 20)
    assert commercial(mat, "упак", 2)[0] == Decimal("16696.80")


def test_cutwool_key_survives_sheet_move_and_price_change(tmp_path, settings):
    def make(skip, price):
        book = Workbook()
        s = book.active
        for _ in range(skip):
            s.append([])
        s.append([None, None, 'Прайс-лист ООО "КАТВУЛ" от 01.07.2024'])
        s.append([None, "ЦИЛИНДРЫ БЕЗ ПОКРЫТИЯ CUTWOOL®CL М100"])
        s.merge_cells(start_row=s.max_row, start_column=2, end_row=s.max_row, end_column=3)
        s.append([None, "Внешн. Ø трубы, мм", 20])
        s.append([None, None, "руб/м.п."])
        s.append([None, 18, price])
        s.append([None, 21, 0])
        path = tmp_path / "price.xlsx"
        book.save(path)
        doc = parse(KatvulParser, path, settings)
        (row,) = doc.rows
        return row["source_key"]

    assert make(0, 153) == make(2, 175)
