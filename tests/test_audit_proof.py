# tests/test_audit_proof.py
"""Синтетические контрольные группы для автономного аудита исходных строк."""

import json

import pytest

from app.domain.catalog import fingerprint
from app.domain.catalog_enrichment import input_hash
from app.infrastructure.database.matching_audit.proof import classify, prepare


def offer(
    i,
    *,
    name="Клапан Z DN15 PN16",
    mpn="Z-0020",
    brand="Z",
    params=(),
    price=10,
    article="444",
    source=1,
    identity=None,
    **terms,
):
    raw = {
        "name": name,
        "_identity": identity or {},
        "param": [{"name": n, "value": v, "unit": u} for n, v, u in params],
    }
    tariff = dict(
        price_unit="шт.",
        price_quantity=1,
        vat_mode="included",
        currency="RUB",
        price_with_vat=price,
        price_status="numeric" if price is not None else "on_request",
    )
    return dict(
        id=str(i),
        source_id=source,
        source_item_key=f"row-{i}",
        supplier_id=1,
        original_name=name,
        original_brand=brand,
        mpn_raw=mpn,
        supplier_article=article,
        original_payload=raw,
        version={**tariff, **terms},
        price_date="2026-01-21",
        sheet_name="Лист",
        row_number=i,
    )


def compare(*rows):
    return classify([prepare(row) for row in rows])


def test_terms_are_not_differences_in_products():
    a = offer(1)
    assert compare(a, offer(2, price=15))["verdict"] == "price_only"
    for extra in (
        dict(price=None),
        dict(price=12, vat_mode="unknown"),
        dict(price_unit="упак."),
        dict(pack_quantity=10),
        dict(currency="USD"),
        dict(delivery_terms="Самовывоз"),
    ):
        assert compare(a, offer(2, **extra))["verdict"] == "commercial"
    assert (
        compare(offer(1, price=10, vat_mode="unknown"), offer(2, price=12, vat_mode="unknown"))[
            "verdict"
        ]
        == "commercial"
    )
    a["price_list_id"] = "x"
    assert compare(a, dict(offer(2), price_list_id="x"))["verdict"] == "technical_repeat"
    # Другой прайс того же юрлица — не технический повтор.
    assert compare(a, dict(offer(2, source=2), price_list_id="y"))["verdict"] == "same"


def test_code_roles_and_normalization():
    for extra in (
        dict(mpn=None),
        dict(brand=None),
        dict(name="Клапан"),
        dict(mpn="Z-20"),
        dict(mpn="Z-0020-R"),
        dict(mpn="Z0020"),
        dict(identity={"series": "Z-0020"}),
        dict(name="Клапан Z-0020-R DN15 PN16"),
    ):
        assert compare(offer(1), offer(2, **extra))["verdict"] == "insufficient"
    a = offer(1, mpn=None)
    assert compare(a, offer(2, mpn=None))["verdict"] == "insufficient"
    assert "partial_code" in compare(offer(1), offer(2, mpn="Z-0020*"))["flags"]
    assert "punctuation_collision" in compare(offer(1), offer(2, mpn="Z0020"))["flags"]
    assert "series_code" in compare(offer(1), offer(2, identity={"series": "Z-0020"}))["flags"]
    assert compare(offer(1), offer(2, mpn="z‑0020"))["verdict"] == "same"


def test_unclassified_parameter_blocks_unproven_equality():
    a = offer(1, params=[("Параметр исполнения", "A", "")])
    b = offer(2, params=[("Параметр исполнения", "B", "")])
    result = compare(a, b)
    assert result["verdict"] == "insufficient"
    assert "additional_parameters" in result["flags"]


def test_mixed_group_and_absent_bridge():
    rows = [
        offer(1),
        offer(2, price=12),
        offer(3, name="Клапан Z"),
        offer(4, name="Клапан Z DN25 PN16"),
    ]
    result = compare(*rows)
    assert result == compare(*reversed(rows))
    assert result["verdict"] == "mixed"
    assert len(set(result["subgroups"].values())) == 3
    assert "conflict:Условный проход" in result["flags"]
    assert compare(rows[0], rows[2], rows[3])["verdict"] == "conflict"


@pytest.mark.parametrize(
    "name,left,right,verdict",
    [
        ("Длина", ("100", "см"), ("1", "м"), "same"),
        ("Диаметр", ("100", "мм"), ("1", "м"), "conflict"),
        ("Номинальное давление", ("0.8", "МПа"), ("8", "бар"), "same"),
        ("Мощность", ("0,5", "кВт"), ("500", "Вт"), "same"),
        ("Номинальный ток", ("12", "А"), ("16", "А"), "conflict"),
        ("Количество полюсов", ("3", ""), ("4", "шт"), "conflict"),
        ("Длина", ("≥10", "мм"), ("10", "мм"), "insufficient"),
        ("Длина", (">10", "мм"), ("10", "мм"), "conflict"),
        ("Длина", ("5-10", "мм"), ("12", "мм"), "conflict"),
        ("Размеры", ("20×30×60", "мм"), ("30×20×60", "мм"), "insufficient"),
        ("Материал", ("латунь", ""), ("чугун", ""), "conflict"),
    ],
)
def test_named_measurements(name, left, right, verdict):
    a, b = (
        offer(i, name="Деталь Z", params=[(name, *value)]) for i, value in enumerate((left, right))
    )
    assert compare(a, b)["verdict"] == verdict


def test_distinct_roles_and_drive_model():
    a = offer(1, name="Кран DN15")
    b = offer(2, name="Кран Ø25 мм")
    assert compare(a, b)["verdict"] == "insufficient"
    c, d = (
        offer(i, name=f"Преобразователь частоты VEDA VF-51-P10-{val}-X-Y-Z-F", brand="VEDA")
        for i, val in enumerate(("0860", "0870"))
    )
    assert compare(c, d)["verdict"] == "conflict"


def test_vlm_only_checks_link_and_literal_quote():
    a = offer(1)
    fields = {"name": a["original_name"]}
    src = dict(
        supplier_id=1,
        source_id=1,
        offer_id="1",
        input=fields,
        hash=input_hash(fields),
        facts=[
            {"name": "Условный проход", "evidence": text, "origin": "vlm"}
            for text in ("DN15", "DN25")
        ],
    )
    row = prepare(dict(a, characteristic_extraction=src))
    assert row["vlm_verified"] == row["vlm_rejected"] == 1
    assert json.loads(row["evidence"])["vlm_quotes"][0][2] == "name"
    assert prepare(dict(a, characteristic_extraction=dict(src, offer_id="2")))["vlm_verified"] == 0
    assert classify([row, prepare(offer(2))])["verdict"] == "same"


def test_two_delivery_columns_require_independent_confirmation():
    keys = (
        "Тип изделия",
        "Серия",
        "Плотность",
        "Толщина теплоизоляции",
        "Диаметр изолируемой трубы",
    )
    technical = ("Цилиндр", "Т-1", "120", "50", "80")
    params = list(zip(keys, technical, (None, None, "кг/м³", "мм", "мм"), strict=True))

    def matrix(i, mode):
        r = offer(
            i,
            name="Цилиндр XOTPIPE Т-1, толщина 50 мм, Ø80 мм",
            brand="XOTPIPE",
            mpn=None,
            identity={"configuration_key": "xotpipe:" + fingerprint(technical), "series": "Т-1"},
            params=params,
            source_terms={"delivery_mode": mode},
        )
        r["original_payload"]["columns"] = dict(B="50 мм", C="80 мм")
        return r

    a, b = matrix(1, "целиком"), matrix(2, "посегментно")
    assert compare(a, b)["verdict"] == "commercial"
    b["original_payload"]["columns"]["C"] = "85 мм"
    assert compare(a, b)["verdict"] == "insufficient"
