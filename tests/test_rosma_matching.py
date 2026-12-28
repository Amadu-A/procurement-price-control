# tests/test_rosma_matching.py
"""Совпадение артикула без подтверждения производителя и совместимости недостаточно."""

from itertools import permutations

import pytest

from app.domain.product_identity import CodeIndex, Evidence, group_products
from app.domain.rosma_identity import resolve_rosma_article, rosma_conflict

CODE = "00000002404"
MARK = "БТ-31.211(-40-+60°С)G1/2.64.2,5"
FACTORY = dict(
    brand="РОСМА",
    model="БТ-31.211",
    article=CODE,
    mpn=CODE,
    name="Биметаллический термометр · Осевое присоединение · −40…+60 °C · "
    f"Длина погружной части 64 мм · {MARK} · РОСМА {CODE}",
)
SELLER = dict(
    brand="Росма",
    article=CODE,
    name=f'Термометр биметаллический осевой Дк63 -40+60С L=64мм G1/2" БТ-31.211 Росма {CODE}',
)


def _groups(a, b):
    """Два независимых предприятия, без подсказок общей карточки."""
    return group_products({i: Evidence.from_values(x, i) for i, x in enumerate((a, b))})


@pytest.mark.parametrize(
    "label",
    [
        "Термометр жидкостной прямой L=100мм ТТ-В-110 110/100",
        "Термометр виброустойчивый жидкостной ТТ-В-110 110/100 L=100мм",
        "Термометр ТТ-В-110",
    ],
)
def test_liquid_and_bimetallic_instruments_cannot_merge_via_partial_description(label):
    liquid = dict(SELLER, name=f"{label} Росма {CODE}")
    incomplete = dict(SELLER, name=f"Термометр Росма {CODE}")
    assert len(_groups(liquid, FACTORY).members) == 2
    assert len(_groups(liquid, dict(liquid)).members) == 1
    for rows in permutations((liquid, FACTORY, incomplete)):
        grouped = group_products({i: Evidence.from_values(row, i) for i, row in enumerate(rows)})
        assert all(len(part) == 1 for part in grouped.members)


def test_identity_fix_requires_both_article_and_compatible_description():
    before = _groups(dict(brand="РОСМА", model="БТ-31.211", mpn=MARK, name=MARK), SELLER)
    assert before.comparisons == 0 and before.reasons["no_common_code"] == 2
    for brand in ("ROSMA", "РОСМА", "ЗАО «Росма»"):
        for a, b in permutations((FACTORY, dict(SELLER, brand=brand))):
            assert _groups(a, b).members == [(0, 1)]
    assert CodeIndex({CODE}).mentions(SELLER["name"].lower()) == {CODE: False}
    assert _groups(FACTORY, dict(SELLER, article=None)).members == [(0,), (1,)]
    assert not CodeIndex({CODE}).mentions("подшипник dinroll 22330mw33 6000000002404")


@pytest.mark.parametrize(
    "old,new",
    [
        ("64мм", "80мм"),
        ("Дк63", "Дк80"),
        ("-40+60С", "-20+60С"),
        ("-40+60С", "-40+90С"),
        ("G1/2", "G3/4"),
        ("БТ-31.211", "БТ-31.220"),
        ("осевой", "радиальный"),
        ("Термометр", "Гильза для термометра"),
        (CODE, "00000002405"),
    ],
)
def test_change_of_execution_for_same_code_requires_separation(old, new):
    other = dict(SELLER, name=SELLER["name"].replace(old, new))
    for a, b in permutations((FACTORY, other)):
        assert _groups(a, b).members == [(0,), (1,)]


def test_checked_dimensions_and_secondary_article_must_be_consistent():
    assert (
        rosma_conflict(
            FACTORY, SELLER, CODE, [{"name": "Диаметр корпуса", "value": "80", "unit": "мм"}]
        )
        == "rosma_conflict:Диаметр корпуса"
    )
    assert _groups(FACTORY, dict(SELLER, mpn="00000002403")).members == [(0,), (1,)]
    assert _groups(FACTORY, dict(SELLER, brand="Спецавтоматика")).members == [(0,), (1,)]
    assert _groups(FACTORY, dict(SELLER, article="00000002403")).members == [(0,), (1,)]


@pytest.mark.parametrize(
    "label",
    [
        "Штуцер для термометра БТ-31.211",
        "Футляр к термометру",
        "Термометр аналог БТ-31.211",
        "Термометр, совместимый с БТ-31.211",
        "Запчасть для БТ-31.211",
        "Термометр для ТТ-В-110",
        "Термометр к ТТ-В-110",
    ],
)
def test_reference_does_not_prove_same_product_even_with_explicit_article(label):
    name = f"{label} Росма {CODE}"
    for brand in ("РОСМА", None):
        other = dict(SELLER, brand=brand, name=name)
        assert resolve_rosma_article(name, brand, CODE, {CODE}) == (CODE, "rosma_reference")
        assert resolve_rosma_article(name, brand, None, {CODE}) == (None, "rosma_reference")
        for a, b in permutations((FACTORY, other)):
            assert _groups(a, b).members == [(0,), (1,)]


def test_own_use_and_separate_accessory_model_are_not_references_to_the_same_product():
    other = dict(SELLER, name=f"Термометр для отопления БТ-31.211 Росма {CODE}")
    assert _groups(FACTORY, other).members == [(0, 1)]
    accessory = dict(SELLER, name=f"Штуцер для термометра БТ-31.211 · РОСМА {CODE}")
    assert _groups(FACTORY, accessory).members == [(0,), (1,)]
    assert _groups(accessory, dict(SELLER, name=f"Штуцер Росма {CODE}")).members == [(0, 1)]


@pytest.mark.parametrize(
    "label", ["ТТ-В-11", "ТТ-В-110/150", "ТТ-В-110 или ТТ-В-160", "для отопления ТТ-В-110"]
)
def test_unconfirmed_tt_model_cannot_merge_on_generic_type_and_code(label):
    other = dict(SELLER, name=f"Термометр {label} Росма {CODE}")
    assert rosma_conflict(FACTORY, other, CODE) == "rosma_unconfirmed_kind"
    assert _groups(FACTORY, other).members == [(0,), (1,)]


@pytest.mark.parametrize("accuracy,expected", [("кл.1,5", False), ("класс точности 2.50", True)])
def test_accuracy_in_marking_checked_with_and_without_saved_facts(accuracy, expected):
    for factory, seller in (
        (FACTORY, SELLER),
        (
            dict(
                FACTORY,
                model="ТМ-110Р",
                name=f"Манометры ТМ серии 10 · ТМ-110Р.00(0-0,1MPa)G1/8.2,5 · РОСМА {CODE}",
            ),
            dict(SELLER, name=f"Манометр 0–100 кПа ТМ-110Р.00 G1/8 Росма {CODE}"),
        ),
    ):
        other = dict(seller, name=f"{seller['name']} {accuracy}")
        facts = [{"name": "Класс точности", "value": "2,5"}]
        assert (rosma_conflict(factory, other, CODE, facts) is None) == expected
        for a, b in permutations((factory, other)):
            assert (_groups(a, b).members == [(0, 1)]) == expected


def test_pressure_gauge_checks_scale_and_execution():
    factory = dict(
        FACTORY,
        model="ТМ-110Р",
        name=f"Манометры ТМ серии 10 · ТМ-110Р.00(0-0,1MPa)G1/8.2,5 · РОСМА {CODE}",
    )
    seller = dict(SELLER, name=f"Манометр 0–100 кПа ТМ-110Р.00 G1/8 Росма {CODE}")
    assert _groups(factory, seller).members == [(0, 1)]
    for old, new in (("100 кПа", "160 кПа"), ("110Р", "110Т"), (".00", ".03"), ("G1/8", "G1/4")):
        assert _groups(factory, dict(seller, name=seller["name"].replace(old, new))).members == [
            (0,),
            (1,),
        ]


def test_title_only_requires_complete_registry_code_and_nearby_provenance():
    registry = {CODE, "УТ-00000001"}
    assert resolve_rosma_article(SELLER["name"], None, None, registry) == (CODE, None)
    assert resolve_rosma_article("Манометр арт. УТ‑00000001", "ROSMA", None, registry) == (
        "УТ-00000001",
        None,
    )
    assert resolve_rosma_article(SELLER["name"], "Росма", "00000000001", registry) == (
        "00000000001",
        "rosma_article_conflict",
    )
    for title in (
        "Подшипник DINROLL 22330MW33 6000000002404",
        f"Гильза для РОСМА {CODE}",
        f"Термометр {CODE}",
        f"РОСМА {CODE}.02",
        f"РОСМА {CODE}/1",
        f"РОСМА {CODE}-S",
        "РОСМА 2404",
        f"РОСМА {CODE} УТ-00000001",
        "Термометр РОСМА 00000002401",
    ):
        assert resolve_rosma_article(title, "РОСМА", None, registry)[0] is None
    assert resolve_rosma_article(SELLER["name"], "DINROLL", None, registry)[0] is None
