# tests/test_dreno.py
"""Входные фланцы комплектов DRENO и смена назначения артикула."""

from app.domain.product_identity import Evidence, decision

_NAME = "Комплект подключения DRENO B4"
_PN6, _PN10 = 10011509, 10011514


def test_dreno_own_inlet_evidence():
    row = dict(
        name=_NAME, series="Coupling set", brand="DRENO", mpn="B4", model="B4", article=str(_PN6)
    )
    own = Evidence.from_values(row, 1)
    assert decision(own, Evidence.from_values(row, 2), "b4", True) == "match"
    opposite = Evidence.from_values(dict(row, article=str(_PN10)), 2)
    assert decision(own, opposite, "b4", True) == "dreno_inlet"
    for changed in (
        {"name": "Насос DRENO B4"},
        {"brand": "Иная марка"},
        {"model": "B5"},
        {"series": "EX"},
        {"article": "10011509EX"},
        {"execution": "другое"},
        {"_own_dn": "80"},
    ):
        other = Evidence.from_values(row | changed, 2)
        assert "dreno_inlet" not in other.values
        assert decision(own, other, "b4", True) == "insufficient_evidence"
