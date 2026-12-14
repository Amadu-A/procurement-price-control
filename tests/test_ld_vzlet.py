# tests/test_ld_vzlet.py
"""Закупочные тарифы, точность калькуляции и независимость ключей от цен."""

import os
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest

from app.application.source_ports import SourceFormatError
from app.composition.container import Container
from app.domain.characteristics import dictionary
from app.domain.ld_fittings import ld_code
from app.domain.product_identity import Evidence, group_products
from app.infrastructure.sources.ld_pride import describe
from app.infrastructure.sources.vzlet_armatura import VzletArmaturaParser

HEADERS = [
    "НомерКомплекта",
    "Номенклатура",
    "Итого себестоимость, без НДС",
    "К",
    "Цена",
    "Примечание",
]


def original(name):
    path = Path(os.environ.get("PPC_TEST_LDVZ_DIR", "examples")) / name
    if not path.is_file():
        pytest.skip(f"Для сверки необходим оригинал {name}")
    return path


def test_ld_thread_order_and_aliases():
    _, _, params, _ = describe(
        'Тройник переходной DN20x15x20 (3/4" ВР х 1/2" ВР х 3/4" ВР) латунь', "LD.65.523.20x15x20"
    )
    values = {p["name"]: p["value"] for p in params}
    assert [values[k + " условный проход"] for k in ("Первый", "Второй", "Третий")] == [
        "20",
        "15",
        "20",
    ]
    assert values["Тип резьбы"] == "ВР/ВР/ВР"
    assert ld_code("LD.65.503.25х20.0") == "LD.65.503.25x20.0"
    full = "LD.65.516.20х15"
    other = full.replace("х", "x")
    a = dict(name="Муфта переходная латунь DN20х15", mpn=full, brand="LD")
    b = dict(name="Муфта переходная Ду20x15 " + other, brand="ЛД Прайд")

    def paired(left, right):
        return group_products(
            {1: Evidence.from_values(left, 1), 2: Evidence.from_values(right, 2)}
        ).members == [(1, 2)]

    assert paired(a, b)
    for mismatch in (
        dict(name="Муфта переходная Ду20x10 " + other),
        dict(name="Тройник Ду20x15 " + other),
        dict(name="Муфта Ду20x15 " + other + ".2"),
        dict(name="Аналог для " + other),
    ):
        assert not paired(a, {**b, **mismatch})
    assert not paired(
        {**a, "name": "Муфта 3/4″ ВР латунь"}, {**b, "name": "Муфта 3/4″ НР латунь " + other}
    )


def test_original_ld_prices_and_variants(settings):
    path = original("price_fitingi.xls")
    doc = Container(settings).import_price.parse(
        path,
        dict(kind="xlsx", adapter="generic", config={"parser": "ld_pride_xls"}),
        lambda *_: None,
    )
    assert str(doc.price_date) == "2026-10-01" and doc.counts["file_format"] == "xls"
    rows = list(doc.rows)
    unique = {r["source_key"]: r for r in rows}
    assert len(rows) == len(unique) == 297
    assert {
        k: doc.counts[k]
        for k in ("packed", "nickel", "gaskets", "parenthetical", "discount_matches")
    } == dict(packed=98, nickel=172, gaskets=3, parenthetical=8, discount_matches=199)
    cols = [
        (Decimal(r["values"]["listed_price"]), Decimal(r["values"]["retail_price"])) for r in rows
    ]
    assert sum(x for x, _ in cols) == Decimal("61199.92") and sum(y for _, y in cols) == 117844
    controls = {
        "LD.65.504.15": ("32.96", 64),
        "LD.67.504.15.2": ("38.16", 64),
        "LD.65.529.50x40": ("304.88", 592),
        "LD.65.503.25x20.0": ("103.52", 201),
        "LD.65.385.1.15x12L": ("49.44", 96),
        "LD.67.182.4.15NP": ("45.32", 88),
    }
    for code, (purchase, retail) in controls.items():
        v = unique[code]["values"]
        assert (
            Decimal(v["listed_price"]) == Decimal(purchase) and Decimal(v["retail_price"]) == retail
        )
    assert Counter(r["values"]["category_path"][-1] for r in rows) == dict(
        Ниппели=39,
        Муфты=38,
        Штуцеры=36,
        Тройники=35,
        Углы=26,
        Футорки=23,
        Сгоны=22,
        Заглушки=21,
        Переходы=21,
        Контргайки=18,
        Пробки=18,
    )
    assert sorted(
        int(r["values"]["pack_quantity"]) for r in rows if r["values"].get("pack_quantity")
    ) == [12, 18]
    for r in rows:
        t = r["raw"]["source_terms"]
        assert Decimal(t["observed_difference"]) == (
            Decimal("5.20") if t["individual_packaging"] else 0
        )
        assert (
            r["pricing"]["purchase_price_field"] == "purchase_price"
            and r["values"]["discount_included"]
        )
        assert all(dictionary().fact(**p)[1] is None for p in r["raw"]["param"])


def test_original_kit_precision_and_compatibility(settings):
    doc = VzletArmaturaParser(settings).parse_configured(
        original("price_armatura_v2.xlsx"), {}, lambda *_: None
    )
    rows = list(doc.rows)
    assert (
        len(rows) == 221 and len({r["source_key"] for r in rows}) == 220 and doc.price_date is None
    )
    assert doc.counts["coefficient_formulas"] == 16 and len(doc.issues) == 2
    private = [r["raw"]["private_calculation"] for r in rows]
    costs = [Decimal(p["cost_without_vat"]) for p in private]
    totals = [Decimal(r["raw"]["source_price"]) for r in rows]
    cents = Decimal(".01")
    assert sum(costs).quantize(cents, rounding=ROUND_HALF_UP) == Decimal("2058424.55")
    assert sum(x.quantize(cents, rounding=ROUND_HALF_UP) for x in costs) == Decimal("2058424.47")
    assert sum(totals) == 4439500 and (min(totals), max(totals)) == (1900, 170000)
    assert sum(p["note"] == "Зукуп ТД" for p in private) == 16
    assert all(
        abs(Decimal(p["coefficient"]) - total / cost) < Decimal("1e-12")
        for p, total, cost in zip(private, totals, costs, strict=True)
    )
    assert Counter(r["values"]["execution"] for r in rows) == {
        "1": 22,
        "2": 53,
        "3": 22,
        "4": 13,
        "1-Ф": 26,
        "2-Ф": 50,
        "3-Ф": 26,
        "4-Ф": 9,
    }
    assert (
        sum("×" in r["values"]["size"] for r in rows) == 103
        and sum(bool(r["values"]["variant"]) for r in rows) == 46
    )
    assert sum(r["values"]["configuration"] == "ТЭР" for r in rows) == 6
    conflict = [r for r in rows if r["values"].get("is_available_in_source") is False]
    assert [(r["row"], r["primary"], r["raw"]["source_price"]) for r in conflict] == [
        (104, True, "8300"),
        (105, False, "10600"),
    ]
    for r in rows:
        assert not any(
            r["values"].get(k) for k in ("listed_price", "article", "mpn", "brand", "currency")
        )
        assert all(dictionary().fact(**p)[1] is None for p in r["raw"]["param"])


def test_kit_formulas_roles_and_stable_key(settings, xlsx, tmp_path):
    p = tmp_path / "книга.xlsx"

    def read(formula, role):
        p.write_bytes(
            xlsx(
                [
                    HEADERS,
                    [
                        2,
                        "К-т арматуры №2-Ф Ду 65х32 для ЭР, ЭМ (МО и МА)",
                        3200,
                        formula,
                        7000,
                        None,
                    ],
                ]
            )
        )
        doc = VzletArmaturaParser(settings).parse_configured(
            p, dict(kit_price_role=role, commercial=dict(currency="RUB")), lambda *_: None
        )
        return doc.rows[0]

    one = read("=E2/C2", "internal_sale")
    assert one["raw"]["private_calculation"]["derived"]
    assert Decimal(one["raw"]["private_calculation"]["coefficient"]) == Decimal("2.1875")
    assert one["values"]["listed_price"] is None
    assert one["raw"]["source_terms"]["additional_prices"] == {"Расчётная отпускная цена": "7000"}
    two = read(2.1875, "purchase")
    assert two["source_key"] == one["source_key"] == "kit-2f:dn65x32:material-unknown:er-em-mo-ma"
    assert two["values"]["listed_price"] == "7000" and two["values"]["vat_mode"] == "unknown"
    with pytest.raises(SourceFormatError, match="формула"):
        read("=1+1", "purchase")
