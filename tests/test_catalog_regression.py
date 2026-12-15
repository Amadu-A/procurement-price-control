# tests/test_catalog_regression.py
"""Границы присоединения старых карточек, комплектаций и неполных заявок."""

from uuid import uuid4

import pytest

from app.domain.characteristics import dictionary
from app.domain.product_identity import Evidence, group_products
from app.domain.structured_matching import assess
from app.infrastructure.database.product_identity import Item, make_plan

PUMP = dict(name="Насос серии DX", brand="Завод Д", mpn="DX-107", model="DX-107", execution="230 В")


def test_preserved_duplicates_with_confirmed_identity():
    first, second = uuid4(), uuid4()
    catalog = {p: dict(attributes={}, created_at=n) for n, p in enumerate((first, second))}
    src = dict(id=uuid4(), supplier_id=uuid4(), config={"parser": "pumpman"})
    a, b, c = [(uuid4(), "01"), (uuid4(), "02"), (src["id"], "03")]

    def plan(values, mapped):
        entries = {k: Item(p, uuid4(), uuid4(), PUMP) for k, p in [(a, first), (b, second)]}
        result = make_plan(catalog, entries, [(c, values, {})], src, mapped, {}, set(), set(), [])
        assert not result.redirects and not result.moves
        assert result.targets.get(a, first) == first and result.targets.get(b, second) == second
        return result.targets[c]

    assert plan(PUMP, {}) == first
    assert plan(dict(PUMP, execution="380 В"), {}) not in catalog
    assert plan(PUMP, {first: {uuid4()}, second: {uuid4()}}) not in catalog


def test_confirmed_configuration_without_internal_key():
    full = dict(PUMP, configuration="230 В, с датчиком Д1", size="DN25")
    keyed = Evidence.from_values(dict(full, configuration_key="private-1"), "one")

    def joined(values):
        return len(group_products({1: keyed, 2: Evidence.from_values(values, "two")}).members) == 1

    assert joined(full)
    assert not joined(PUMP)
    assert not joined(dict(full, configuration="380 В, без датчика"))
    assert not joined(dict(full, configuration_key="private-2"))


def test_ter_supplier_full_facts_without_private_key():
    from app.domain.vzlet_ter import configuration
    from tests.test_vzlet_ter import LINE

    spec = configuration("ТЭР Ду 25", "Расходомер ВЗЛЕТ ТЭР Ду 25 мм", LINE)
    base = dict(brand="ВЗЛЕТ", article="T25", name=spec.title())
    original = Evidence.from_values(dict(base, configuration_key=spec.signature()), "one")

    def joined(fields):
        other = Evidence.from_values(dict(base, param=fields), "two")
        return len(group_products({1: original, 2: other}).members) == 1

    facts = list(spec.facts.values())
    assert joined(facts)
    assert not joined(facts[:-1])
    assert not joined([])


@pytest.mark.parametrize("configured", [True, False])
def test_secondary_voltage_does_not_replace_core_or_meter_requirements(configured):
    d = dictionary()
    base = [
        d.fact(d.roles[k], v)[0]
        for k, v in [("type", "Кран"), ("valve_type", "шаровой"), ("dn", "20"), ("pn", "16")]
    ]
    request = d.fact("Напряжение питания", "24", "В")[0]

    def decide(facts):
        offer = dict(name="Кран", configuration_key="valve-20" if configured else None)
        return assess(
            {"name": "Кран"}, [*base, request], offer, [], facts, set(), set(), "кран", False
        )["match_status"]

    assert decide(base) == "preliminary"
    assert decide([*base, request]) == "exact"
    assert decide([*base, d.fact("Напряжение питания", "220", "В")[0]]) == "conflict"
    assert decide(base[:-1]) == "insufficient"
