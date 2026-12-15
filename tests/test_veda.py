# tests/test_veda.py
"""Видимое предложение VEDA не подменяется вспомогательной формулой или гарантией."""

import pytest

from app.domain.product_identity import Evidence, group_products, known
from app.domain.specification_prices import source_tariffs
from app.domain.specification_quantities import PriceUnavailable
from app.infrastructure.sources.veda import VedaParser, option
from tests.supplier_books import facts, original


@pytest.mark.parametrize(
    ("model", "marking", "expected"),
    [
        ("VF-101-P500-0860-A-T4-E20-N-H-D", "VF-101-P500-0870-A-T4-E20-N-H-D", 2),
        ("VF-51-P7K5-0017-T4-E20-B-H", "VF-51-P7K5-0016-T4-E20-B-H", 2),
        ("VF-51-P7K5-0017-T4-E20-B-H", "VF-51-P7K5-0017-T4-E20-B-H", 1),
    ],
)
def test_complete_model_in_distributor_title(model, marking, expected):
    common = {"brand": "VEDA", "article": "A1234"}
    title = f"Преобразователь частоты {marking} с панелью управления VEDA A1234"
    a = Evidence.from_values({**common, "mpn": model, "model": model}, "catalog")
    b = Evidence.from_values({**common, "name": title}, "dealer")
    assert len(group_products({"a": a, "b": b}).members) == expected
    assert "model" not in known({**common, "name": "Пульт для " + title})
    assert "model" not in known({**common, "name": "Преобразователь частоты VF-51"})
    assert known({**common, "name": title, "model": model})["model"] == model


def test_conditional_currency_not_comparable():
    assert option("Кабель связи ПЧ-HMI 300см", "VF-51 и VF-101")["Длина кабеля"] == ("300", "см")
    with pytest.raises(PriceUnavailable, match="условной единицы"):
        source_tariffs({"source_terms": {"unconfirmed_price": True, "source_currency": "у.е."}}, {})


def test_veda_hidden_reference_and_repeated_headers(settings):
    doc = original(VedaParser, settings, "veda_price_Июнь_2026.xls")
    rows = {r["values"]["article"]: r for r in doc.rows if r["primary"]}
    c = doc.counts
    assert len(doc.rows) == 308 and len(rows) == 234 and doc.price_date is None
    assert [v["lines"] for v in c["sheet_counts"].values()] == [10, 13, 252, 33]
    ref = c["reference"]
    assert [ref[k] for k in ("rows", "codes", "matched", "hidden_only")] == [3275, 3242, 234, 3008]
    assert not ref["different_prices"] and not ref["different_models"]
    assert [c["reference_" + k] for k in ("positive", "error", "zero", "repeat_groups")] == [
        3245,
        29,
        1,
        32,
    ]
    assert {r["amount"] for r in ref["conflicts"]["ABD0121"]} == {26742, 29698}
    assert len({r["model"] for r in ref["conflicts"]["ABD0122"]}) == 2
    assert (
        ref["conflicts"]["PBC00313"][0]["amount"] == 0
        and ref["conflicts"]["PBC01001"][0]["amount"] == "#REF!"
    )
    assert all(
        r["values"]["currency"] is None
        and r["values"]["vat_mode"] == "excluded"
        and r["raw"]["source_terms"]["unconfirmed_price"]
        for r in doc.rows
    )
    assert c["warranty_prices"] == 68 and c["warranty_missing"] == 1
    r = rows["ABA00022"]
    assert [x["amount"] for x in r["raw"]["source_terms"]["warranty"]] == [128, 192, 320]
    assert (
        facts(r)["Степень защиты"] == "IP20"
        and facts(r)["Масса"] == "820"
        and facts(r)["Ток перегрузки"] == "4.5"
    )
    assert facts(r)["Максимальная длина моторного кабеля"] == "100"
    assert facts(rows["ABA00002"])["Максимальная длина моторного кабеля"] == "150"
    assert [r["row"] for r in doc.rows if r["values"]["article"] == "ABC00023"] == [19, 59]
    assert facts(rows["ABC00023"])["Дроссель"] == "внешний"
    assert (
        facts(rows["ABC01304"])["Масса"] == "35500"
        and facts(rows["ABC01304"])["Тепловые потери"] == "2200"
    )
    assert facts(rows["HBC20041"])["Перегрузочная способность"] == "150%"
    assert facts(rows["ABC00023"])["Перегрузочная способность"] == "120%"
    assert "Размеры" not in facts(rows["PBC00004"]) and not rows["PBC00004"]["values"]["mpn"]
    for code, price in {
        "ABA00022": 1280,
        "ABC00023": 2561,
        "PBC00002": 3374,
        "PBC00003": 3442,
        "PBC00004": 488,
        "PBC00005": 924,
        "PBC00006": 1036,
        "PBC00001": 248,
        "PBC10016": 598,
        "PBC10025": 1450,
    }.items():
        assert rows[code]["values"]["price_without_vat"] == f"{price}.00"
