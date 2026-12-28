# tests/test_rotorica.py
"""Подтверждённое уточнение XML неприменимо к другим товарам и комплектам."""

import pytest

from app.application.vi_products import same_listing
from app.domain.catalog_evidence import designation
from app.domain.product_identity import Evidence, conflict, differences
from app.domain.rotorica import xml_correction
from app.domain.source_conflicts import replacement

_XML = dict(
    sku="31146888",
    offer_id="888",
    vendor="Rotorica",
    vendorCode="RT.1412054",
    model="propresser M54E",
    name=(
        "Шуруповерт аккумуляторный ударный Rotorica Impact Drill 80B, 80 Нм, "
        "20 В, 2 аккумулятора 4 Ач (Makita), ЗУ, в кейсе BMC RT.91180204"
    ),
)
_PRESS = "Пресс электрогидравлический Дн 12-110мм ProPresser M54E Rotorica RT.1412054"


@pytest.mark.parametrize(
    "change",
    [
        dict(sku="31146889"),
        dict(vendor="Другая марка"),
        dict(vendorCode="RT.1412054-01"),
        dict(model="M54"),
        dict(name=_PRESS),
        dict(name=_XML["name"] + "-1"),
        dict(name="Чехол для " + _XML["name"]),
        dict(name=_XML["name"].replace("2 аккумулятора", "1 аккумулятор")),
        dict(name=_XML["name"] + " и пресс RT.1412054"),
    ],
)
def test_no_permanent_sku_override(change):
    assert xml_correction({**_XML, **change}) is None


def test_xml_and_api_must_agree_on_new_code_and_full_title():
    sku = _XML["sku"]
    api = dict(
        sku=sku,
        productCode="RT.91180204",
        brandName="Rotorica",
        name=_XML["name"],
        siteUrl="https://www.vseinstrumenti.ru/view_goods_by_id_redirect.php?id=888",
    )
    assert same_listing(_XML, api, sku)
    for change in (
        dict(name=_PRESS),
        dict(productCode="RT.1412054"),
        dict(siteUrl=api["siteUrl"] + "1"),
        dict(brandName=None),
        dict(sku="1234"),
    ):
        assert not same_listing(_XML, {**api, **change}, sku)


def test_different_tools_with_reused_key_are_replacements():
    drill = dict(name=_XML["name"], brand="Rotorica", article=xml_correction(_XML))
    press = dict(name=_PRESS, brand="Rotorica", article=_XML["vendorCode"])
    assert designation(drill) == "Impact Drill 80B"
    assert designation(press) == "ProPresser M54E"
    a = Evidence.from_values(dict(drill, model=_XML["model"]))
    b = Evidence.from_values(press)
    assert a.codes.isdisjoint(b.codes)
    assert conflict(a, b) == "model"
    assert replacement(a.values, b.values, differences(a, b))
