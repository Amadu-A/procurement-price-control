# tests/test_identity_nominals.py
"""Повторное сопоставление предложений с разными номиналами."""

from itertools import permutations
from uuid import uuid4

import pytest

from app.domain.product_identity import Evidence, conflict
from app.infrastructure.database.product_identity import Item, make_plan
from tests.test_product_identity import groups


@pytest.mark.parametrize(
    "left,right",
    [
        (
            dict(brand="Valtec", name="Труба Valtec PP-R, PN 20, 32 белый (2м) VTp.700.0020.32.02"),
            dict(article="VTp.700.0020.32.02", name="Труба полипропиленовая VALTEC PP-R PN25"),
        ),
        (
            dict(
                brand="Oventrop",
                article="1091162",
                name="Вентиль Oventrop Combi 2, DN-15, ВН, PN 1091162",
            ),
            dict(
                brand="Oventrop",
                article="1091162",
                name="Клапан запорный Ду 15 Ру10 Combi 2 Oventrop 1091162",
            ),
        ),
        (
            dict(brand="AQUAVIVA", name="Шаровой кран НПВХ AQUAVIVA DN 63 мм, AQVBVD063 48018"),
            dict(
                brand="Aquaviva",
                article="AQVBVD063",
                name="Кран шаровой НПВХ Дн 63 (Ду 50) Ру16 Aquaviva AQVBVD063",
            ),
        ),
    ],
)
def test_explicit_nominals_before_strong_code(left, right):
    for pair in permutations((left, right)):
        assert len(groups(*pair).members) == 2


def test_transitive_incomplete_neighbor_cannot_cancel_pressure():
    rows = [
        dict(name="Клапан " + pn, brand="Brand", article="Q-002") for pn in ("PN20", "", "Ру 25")
    ]
    for order in permutations(rows):
        assert len(groups(*order).members) == 3


@pytest.mark.parametrize("recovery", [True, False])
def test_changed_rating_detaches_incoming_only(recovery):
    a, b, pid = uuid4(), uuid4(), uuid4()
    previous = dict(name="Клапан PN20", article="XX-200", brand="Тест")
    incoming = dict(previous, name="Клапан PN25")
    one, two = (a, "1"), (b, "2")
    old = {pid: dict(previous, attributes={}, created_at=1)}
    entries = {k: Item(pid, uuid4(), k[0], previous) for k in (one, two)}
    plan = make_plan(
        old,
        entries,
        [(one, incoming, {})],
        dict(id=a, supplier_id=a, recovery=recovery),
        {},
        {},
        set(),
        set(),
        [],
    )
    assert plan.targets[one] != pid
    assert plan.targets.get(two, pid) == pid


@pytest.mark.parametrize(
    "left,right",
    [
        ("PN 1,6 МПа", "Ру16 бар"),
        ("Ру 16", "рабочее давление 10 бар"),
        ("Дн63", "Ду50"),
        ("DN50", "Дн63 (Ду 50)"),
        ("PN10/16", "PN16"),
        ("Ду15", "для клапана Ду20"),
        ("DN50х25", "Ду25"),
    ],
)
def test_do_not_mix_roles(left, right):
    assert not conflict(
        Evidence.from_values(dict(name=left)), Evidence.from_values(dict(name=right))
    )


@pytest.mark.parametrize(
    "role,unit,a,b",
    [
        ("Глубина", "мм", "104.000", "108"),
        ("Ширина", "мм", "9", "12"),
        ("Мощность", "Вт", "250", "200"),
        ("Длина", "м", "1", "3"),
    ],
)
def test_original_params_block_contradiction(role, unit, a, b):
    def item(v):
        return dict(
            name="Прибор",
            brand="Тест",
            article="T-214",
            param=[dict(name=role, value=v, unit=unit)],
        )

    assert len(groups(item(a), item(b)).members) == 2
    assert len(groups(item(a), item(a)).members) == 1


def test_xml_and_title_compare_one_value_in_the_same_units():
    base = dict(brand="Brand", article="ZZ-334")

    def named(label, value, unit):
        return dict(base, name="Клапан", param=[dict(name=label, value=value, unit=unit)])

    title = dict(base, name="Клапан DN50 PN25")
    assert len(groups(title, named("Номинальное давление (PN) ", "1.60", "МПа")).members) == 2
    assert len(groups(title, named("Номинальный диаметр (DN)", "20", "мм")).members) == 2
    assert len(groups(title, named("Рабочее давление", "16", "бар")).members) == 1
    assert len(groups(title, named("Номинальное давление", "2.50", "МПа")).members) == 1
    assert len(groups(named("Длина", "0.20", "м"), named("Длина", "200", "мм")).members) == 1
    assert (
        len(groups(named("Ширина упаковки", "80", "мм"), named("Ширина", "200", "мм")).members) == 1
    )
