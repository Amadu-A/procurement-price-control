# tests/test_adl_models.py
"""Регрессии на границах заводских обозначений АДЛ, включая акции без основной книги."""

from datetime import date

import pytest

from app.domain.adl_models import designation, product_model
from app.domain.adl_offers import offer


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("466-01/166EС-01-0, L=160 мм", "466-01/166EС-01-0"),
        ("666-01/166ER-01-V, L=410 мм", "666-01/166ER-01-V"),
        ("Шаровой кран BV17.04.008.63", "BV17.04.008.63"),
        ("Шаровой кран BV17.04.065.40.", "BV17.04.065.40"),
        ("BV18.04.032.40.Ф/Ф, Нерж. сталь, PN40", "BV18.04.032.40.Ф/Ф"),
        ("Шаровой кран 3-ходовой BV3 L-010 L-порт", "BV3 L-010"),
        ("КШТ.15.150.25 С/С+R в сборе с редуктором", "КШТ.15.150.25 С/С+R"),
        ("ГРАНРЕГ КАТ26-01-3,4-02-01-025-25-9,0-Ф/Ф", "КАТ26-01-3,4-02-01-025-25-9,0-Ф/Ф"),
        ("КМ125Ф - 015 - 4,0 / СМП0,7 А - 220В", "КМ125Ф - 015 - 4,0 / СМП0,7 А - 220В"),
        ("Насос ЦНВ 100-30-18.5/2-Е 18.5 кВт 3х380В PN10", "ЦНВ 100-30-18.5/2-Е PN10"),
        ("Насос КСН 100-100-15-7.5(4P)", "КСН 100-100-15-7.5(4P)"),
        ("АЭП40-006-54КП-11УБ", "АЭП40-006-54КП-11УБ"),
        ("ЗПСС-150х2,5 - FLN(W)-5-150-MRR-E", "ЗПСС-150х2,5 - FLN(W)-5-150-MRR-E"),
        ("Интерфейс DEVICENET для 2.0 FDU, 01-3876-06", "01-3876-06"),
        ("V YC 560-DRM-1", "V YC 560-DRM-1"),
        ("Отвод 45°/45°Elbow", None),
        ("Насос циркуляционный AMT 80/40 F360 PN6 0,39кВт 1х230В", "AMT 80/40 F360 PN6"),
        ("Насос циркуляционный AMT 80/40 F360 PN10 0,39кВт 1х230В", "AMT 80/40 F360 PN10"),
        ("KR15-050. с электроприводом SA07.6, 380 В", "KR15-050 / SA07.6"),
        ("Тройник переходной/Grooved reducing tee", None),
        ("Плата резервного источника питания для 2.0 VFX", None),
        ("Конденсатная емкость на пар (в комплекте с трубкой 6х1 мм)", None),
    ],
)
def test_model_from_item_not_heading_or_sku(text, expected):
    title = f"Раздел KV16 {text}, DN100"
    base = dict(
        name=text,
        display=title,
        item_display=text,
        sku="AA01A0123",
        url="https://example.org/book",
        status="request",
        currency="RUB",
        stamp="2026-12-01",
        unit="шт",
    )
    product = dict(key="fixed", base=base, bases=[base], promos=[])
    item = offer(product, 1, None, date(2026, 12, 22))
    assert item["values"]["model"] == expected
    assert item["values"]["name"] == title and item["raw"]["name"] == text
    assert item["values"]["article"] == item["values"]["mpn"] == base["sku"]
    assert item["source_key"] == "fixed" and item["values"]["retail_price"] is None
    assert designation(base).rule != "unrecognized"


def test_exact_extension_in_another_base_only():
    basic = dict(sku="X", name="IS31")
    detailed = dict(sku="X", name="фильтр сетчатый IS31-020")
    assert product_model(basic, [basic, detailed]) == "IS31-020"
    assert product_model(basic, [basic, dict(detailed, sku="Y")]) == "IS31"
    assert product_model(basic, [basic, detailed, dict(detailed, name="IS31-025")]) == "IS31"


@pytest.mark.parametrize(
    ("text", "model"),
    [
        ("Насос NC 80-200/205 37,0 кВт, 3х380 В, 2900 об/мин", "NC 80-200/205"),
        ("Насос MATRIX 3-5T/0,75M Q1AEGG 0.75 кВт 1х220 В", "MATRIX 3-5T/0,75M Q1AEGG"),
        ("Насос ВМН 3-6 II 0,55 кВт 3х380 В", "ВМН 3-6 II"),
        ("Насос DPV 15/1 1,1 кВт 3x380 В 2P", "DPV 15/1 2P"),
        ("Преобразователь частоты GRANDRIVE PFD 85-17P0- 20, 7,5 кВт, 380В", "PFD 85-17P0- 20"),
    ],
)
def test_independent_promo(text, model):
    ad = dict(
        page=3,
        series="pump",
        name=text,
        unit="шт",
        quantity=1,
        net=5,
        url="https://example.org/ad",
        stamp="2026-12-01",
        currency="RUB",
        status="candidate",
    )
    entry = dict(base=None, bases=[], promos=[ad], key="promo")
    result = offer(entry, 1, None, date(2026, 12, 22))
    assert result["values"]["name"] == text
    assert result["values"]["model"] == model
    assert result["raw"]["source_terms"]["promos"][0]["page"] == 3
