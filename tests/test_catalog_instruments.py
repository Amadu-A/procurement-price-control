# tests/test_catalog_instruments.py
"""Контроль на собственном тексте продавца, без общей карточки и без запроса модели."""

import pytest

from app.domain import catalog_enrichment as catalog
from app.domain.characteristics import dictionary
from app.domain.santech_facts import validate_supplier_row

TITLE = 'Термометр биметаллический осевой Дк63 -40+60С L=64мм G1/2" БТ-31.211 Росма 00000002404'
ROW = dict(name=TITLE, article="00000002404", brand="Росма")
# Частичная реконструкция по трём принятым фактам (два от правил) и четырём отказам.
# Исходный ответ модели не сохранился.
PROPOSALS = [
    dict(name="Марка", value="БТ-31.211", unit=None, evidence="БТ-31.211"),
    dict(name="Исполнение", value="осевой", unit=None, evidence="биметаллический осевой"),
    dict(name="Диаметр", value="63", unit="мм", evidence="Дк63"),
    dict(name="Диапазон измерения", value="-40…+60", unit="°C", evidence="-40+60С"),
    dict(name="Резьба", value='G1/2"', unit="дюйм", evidence='G1/2"'),
]


def test_partial_reconstruction_before_supplier_revision():
    facts, issues = catalog.validate_catalog_row(ROW, PROPOSALS)
    assert {(f["name"], f["value"], f["unit"], f["origin"]) for f in facts} == {
        ("Тип изделия", "Термометр", None, "rule"),
        ("Длина", "0.064", "м", "rule"),
        ("Марка", "БТ-31.211", None, "vlm"),
    }
    assert [(i["proposal"]["name"], i["category"]) for i in issues] == [
        ("Исполнение", "unsupported_interpretation"),
        ("Диаметр", "unsupported_interpretation"),
        ("Диапазон измерения", "unsupported_rule"),
        ("Резьба", "unsupported_interpretation"),
    ]


@pytest.mark.parametrize("proposals", [PROPOSALS, []])
def test_supplier_scope_and_exact_evidence(proposals):
    row = dict(
        ROW, category="Термометры до 450°C", catalog_name="Сталь, латунь, класс точности 2,5"
    )
    facts, issues = validate_supplier_row(row, proposals)
    assert not issues
    expected = {
        "Тип изделия": ("Биметаллический термометр", None, "Термометр биметаллический"),
        "Тип присоединения": ("осевое", None, "осевой"),
        "Диаметр корпуса": ("63", "мм", "Дк63"),
        "Нижний предел измерения температуры": ("-40", "°C", "-40+60С"),
        "Верхний предел измерения температуры": ("60", "°C", "-40+60С"),
        "Длина погружной части": ("0.064", "м", "L=64мм"),
        "Резьба присоединения": ("G1/2", None, 'G1/2"'),
        "Тип резьбы": ("G", None, 'G1/2"'),
        "Модель": ("БТ-31.211", None, "БТ-31.211"),
    }
    assert len(facts) == len(expected)
    for f in facts:
        assert expected[f["name"]] == (f["value"], f["unit"], f["evidence"])
        assert f["evidence"] in row["name"]
        assert f["definition_id"] == dictionary().describe(f["name"])["definition_id"]
        assert f["usage"] == ["search", "comparison"]
    merged, meta = catalog.merge_text_sources([], {"sources": []}, [{"facts": facts}])
    assert {f["name"] for f in merged} == set(expected)
    assert not meta["text_conflicts"]


@pytest.mark.parametrize(
    "scale, low, high",
    [
        ("−40…+60 °C", "-40", "60"),
        ("-40-+60°С", "-40", "60"),
        ("0–120 °C", "0", "120"),
        ("−60…−10 °С", "-60", "-10"),
        ("−30 °С…−15 °C", "-30", "-15"),
        ("-80--4,5C", "-80", "-4.5"),
    ],
)
def test_signed_limits_and_metric_pitch(scale, low, high):
    name = f"Термометр биметаллический радиальный Дк100 {scale} L=100мм М10×1 БТ-52.220"
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Диаметр корпуса"] == "100"
    assert values["Длина погружной части"] == "0.1"
    assert values["Тип присоединения"] == "радиальное"
    assert values["Резьба присоединения"] == "M10×1"
    assert values["Шаг резьбы"] == "1"
    assert values["Тип резьбы"] == "M"
    for bound, val in (("Нижний", low), ("Верхний", high)):
        fact = next(f for f in facts if f["name"] == f"{bound} предел измерения температуры")
        assert (fact["evidence"], fact["value"], fact["unit"]) == (scale, val, "°C")


@pytest.mark.parametrize("scale", ["0–0,16 МПа", "0-160 кПа", "0…1,6 бар", "0-0.16 MPa"])
def test_pressure_is_separate_from_temperature_and_nominal(scale):
    name = f"Манометр осевой Дк100 {scale} G3/4 ТМ-510Т.00"
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Резьба присоединения"] == "G3/4"
    assert values["Нижний предел измерения давления"] == "0"
    assert values["Верхний предел измерения давления"] == "0.16"
    assert values["Расположение штуцера"] == "осевое"
    assert values["Модель"] == "ТМ-510Т.00"
    assert "Номинальное давление" not in values
    assert "Верхний предел измерения температуры" not in values


@pytest.mark.parametrize(
    "name",
    [
        "Подшипник DINROLL 22330MW33 6000000002404",
        "Гильза для термометра БТ-31.211 осевой Дк63 L=100мм",
        "Вентилятор осевой Дк63 0-120 °C",
        "Труба L=64мм",
        "Термометр электронный L=64мм, для установки осевой насадки",
        "Термометр от 120…-50°С",
        "Термометр АБ-23.12-45С",
    ],
)
def test_no_owner_or_no_scale(name):
    facts, _ = validate_supplier_row({"name": name}, [])
    assert not {
        "Тип присоединения",
        "Диаметр корпуса",
        "Нижний предел измерения температуры",
        "Верхний предел измерения температуры",
        "Длина погружной части",
        "Артикул",
    }.intersection(f["name"] for f in facts)


def test_false_value_does_not_inherit_the_valid_quote():
    wrong = [
        dict(name="Диаметр", value="100", unit="мм", evidence="Дк63"),
        dict(name="Тип присоединения", value="радиальное", unit=None, evidence="осевой"),
        dict(name="Резьба", value="G3/4", unit=None, evidence='G1/2"'),
        dict(name="Класс точности", value="2,5", unit=None, evidence="2,5"),
    ]
    facts, issues = validate_supplier_row(dict(ROW, catalog_name="Точность 2,5"), wrong)
    assert len(issues) == len(wrong)
    assert not {p["value"] for p in wrong}.intersection(f["value"] for f in facts)


@pytest.mark.parametrize(
    "title, expected",
    [
        ("Клапан Ду=20 Ру 1,6 МПа", {"Номинальное давление": "16", "Условный проход": "20"}),
        ("Задвижка DN50 PN25", {"Условный проход": "50", "Номинальное давление": "25"}),
        ("Труба полимерная 20х3,4мм длина 4м", {"Длина": "4"}),
        ("Насос 0,75 кВт 220 В", {"Мощность": "0.75", "Напряжение": "220"}),
        ('Клапан G1/2"', {"Резьба": "G1/2"}),
    ],
)
def test_named_values_in_other_product_classes(title, expected):
    facts, _ = validate_supplier_row({"name": title}, [])
    for label, value in expected.items():
        assert [f["value"] for f in facts if f["name"] == label] == [value]


def test_existing_nominal_pressure_does_not_discard_explicit_unit():
    name = "Клапан PN 1,6 МПа"
    old, _ = catalog.validate_catalog_row({"name": name}, [])
    assert [f["value"] for f in old if f["name"] == "Номинальное давление"] == ["1.6"]
    new, _ = validate_supplier_row({"name": name}, [])
    values = [f for f in new if f["name"] == "Номинальное давление"]
    assert len(values) == 1
    assert values[0]["value"] == "16" and values[0]["unit"] is None
    assert values[0]["evidence"] == "PN 1,6 МПа"


def test_vacuum_scale_does_not_retain_unsigned_duplicate():
    name = "Манометр -0,1...0,15 МПа"
    old, _ = catalog.validate_catalog_row({"name": name}, [])
    assert [f["value"] for f in old if f["name"] == "Диапазон измерения давления"] == ["0.1–0.15"]
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Нижний предел измерения давления"] == "-0.1"
    assert values["Верхний предел измерения давления"] == "0.15"
    assert "Диапазон измерения давления" not in values


def test_liquid_thermometer_requires_its_own_model_and_matching_length():
    title = 'Термометр жидкостной виброустойчивый прямой 160С L=100мм G1/2" ТТ-В-110 110/100'
    facts, _ = validate_supplier_row({"name": title}, [])
    own = {f["name"]: (f["value"], f["unit"], f["evidence"]) for f in facts}
    assert own["Тип изделия"] == ("Жидкостной термометр", None, "Термометр жидкостной")
    assert own["Длина погружной части"] == ("0.1", "м", "L=100мм")
    assert own["Модель"] == ("ТТ-В-110", None, "ТТ-В-110")
    for other in ("Гильза для " + title, title[:-3] + "150", title.replace("ТТ-В", "для ТТ-В")):
        rejected, _ = validate_supplier_row({"name": other}, [])
        assert "Длина погружной части" not in {f["name"] for f in rejected}


def test_thermometer_marking_does_not_depend_on_the_order_of_adjectives():
    title = "Термометр виброустойчивый жидкостной ТТ-В-110 110/100 L=100мм"
    facts, _ = validate_supplier_row({"name": title}, [])
    own = {f["name"]: (f["value"], f["evidence"]) for f in facts}
    assert own["Тип изделия"] == ("Жидкостной термометр", "Термометр виброустойчивый жидкостной")
    assert own["Модель"] == ("ТТ-В-110", "ТТ-В-110")
    assert own["Длина погружной части"] == ("0.1", "L=100мм")
    facts, _ = validate_supplier_row({"name": "Термометр ТТ‑В‑160 L=100мм"}, [])
    own = {f["name"]: (f["value"], f["evidence"]) for f in facts}
    assert own["Модель"] == ("ТТ‑В‑160", "ТТ‑В‑160")
    assert own["Тип изделия"] == ("Термометр", "Термометр")
    assert "Длина погружной части" not in own


@pytest.mark.parametrize(
    "title",
    [
        "Гильза для термометра ТТ-В-110",
        "Термометр жидкостной для ТТ-В-110",
        "Термометр к ТТ-В-110",
        "Термометр жидкостной, аналог ТТ-В-110",
        "Термометр жидкостной ТТ-В-11",
        "Термометр ТТ-В-110/150",
        "Термометр ТТ-В-110-01",
        "Термометр X.ТТ-В-110",
        "Термометр ТТ-В-110 или ТТ-В-160",
    ],
)
def test_tt_reference_or_fragment_is_not_a_device_model(title):
    facts, _ = validate_supplier_row({"name": title + " 110/100 L=100мм"}, [])
    assert not {"Модель", "Длина погружной части"}.intersection(f["name"] for f in facts)


def test_model_is_not_a_manufacturer_code_or_fragment():
    proposals = [
        *PROPOSALS,
        dict(name="Модель", value="БТ-31", unit=None, evidence="БТ-31.211"),
        dict(name="Модель", value="БТ-31.211", unit=None, evidence="БТ-31.211"),
        dict(name="Артикул", value="00000002404", unit=None, evidence="00000002404"),
    ]
    facts, _ = validate_supplier_row(ROW, proposals)
    assert [f["value"] for f in facts if f["name"] in {"Модель", "Артикул", "Марка"}] == [
        "БТ-31.211"
    ]


def test_gauge_class_and_model_come_from_seller_title():
    name = 'Манометр ТМ-320Р.00 радиальный Дк 63 мм 0-0,16 МПа кл.1,5 G 1/4"'
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Диаметр корпуса"] == "63"
    assert values["Расположение штуцера"] == "радиальное"
    assert values["Резьба присоединения"] == "G1/4"
    assert values["Класс точности"] == "1,5"
    assert values["Модель"] == "ТМ-320Р.00"
    assert all(f["evidence"] in name for f in facts)


@pytest.mark.parametrize(
    "title, forbidden",
    [
        ("Термометр 0–120 °C, осевой вывод кабеля", "Тип присоединения"),
        ("Манометр для насоса, тройник G1/2", "Резьба присоединения"),
        ("Манометр Дк63/80", "Диаметр корпуса"),
        ("Манометр Дк 10 см", "Диаметр корпуса"),
        ('Манометр G1/2"хG3/4"', "Резьба присоединения"),
        ("Манометр -0,1...0,15 МПа, 0-90 °C", "Верхний предел измерения температуры"),
        ('Клапан G1/2"x3/4"', "Резьба"),
        ("Труба длина 3м/уп", "Длина"),
        ("Двигатель 25 - 55 Вт", "Мощность"),
    ],
)
def test_ambiguous_value_or_secondary_part_does_not_confirm_a_property(title, forbidden):
    facts, _ = validate_supplier_row({"name": title}, [])
    assert forbidden not in {f["name"] for f in facts}


def test_nominals_cannot_be_truncated_or_assigned_the_wrong_unit():
    facts, issues = validate_supplier_row({"name": "Клапан Ду50 PN10/16"}, [])
    assert "Номинальное давление" not in {f["name"] for f in facts}
    assert any(i["category"] == "ambiguous_nominal" and i["evidence"] == "PN10/16" for i in issues)
    facts, _ = validate_supplier_row({"name": "Клапан Ру1,6МПа Ду25мм"}, [])
    assert {
        f["name"]: f["value"]
        for f in facts
        if f["name"] in ("Условный проход", "Номинальное давление")
    } == {
        "Условный проход": "25",
        "Номинальное давление": "16",
    }


def test_pipe_wall_is_not_a_fitting_thread():
    pipe = "Труба PP-MD светло-серая Дн 90х4,8 (DN80) L=2,0м"
    facts, _ = validate_supplier_row({"name": pipe}, [])
    values = {f["name"]: (f["value"], f["unit"]) for f in facts}
    assert values["Наружный диаметр"] == ("90", "мм")
    assert values["Толщина стенки трубы"] == ("4.8", "мм")
    assert values["Условный проход"] == ("80", None)
    assert values["Цвет"] == ("светло-серый", None)
    assert values["Длина"] == ("2", "м")
    assert values["Материал"] == ("PP-MD", None)
    assert all(f["evidence"] in pipe for f in facts)
    fitting = 'Муфта компрессионная ПЭ Дн 40х1 1/4" ВР Ру16'
    facts, _ = validate_supplier_row({"name": fitting}, [])
    values = {f["name"]: (f["value"], f["unit"]) for f in facts}
    assert values["Внутренняя резьба"] == ("1 1/4", "дюйм")
    assert values["Наружный диаметр"] == ("40", "мм")
    assert "Толщина стенки трубы" not in values
    assert "Условный проход" not in values
    assert all(f["evidence"] in fitting for f in facts)


def test_nominal_of_compatible_meter_cannot_override_insert():
    name = "Вставка ремонтная Ду25 L=130мм для счётчика Ду20"
    facts, issues = validate_supplier_row({"name": name}, [])
    assert [f["value"] for f in facts if f["name"] == "Условный проход"] == ["25"]
    assert any(i["category"] == "other_product" and i["evidence"] == "Ду20" for i in issues)


def test_pump_supply_does_not_describe_the_cable_or_a_second_product():
    name = "Насос циркуляционный с мокрым ротором PN10 3х380В/50 Гц"
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Количество фаз"] == "3"
    assert values["Тип ротора"] == "мокрый"
    assert values["Напряжение"] == "380"
    assert values["Частота"] == "50"
    assert "Количество жил" not in values
    accessory = "Кабель для насоса с мокрым ротором 3х380В/50 Гц"
    facts, _ = validate_supplier_row({"name": accessory}, [])
    assert not {"Тип ротора", "Количество фаз", "Частота"}.intersection(f["name"] for f in facts)


def test_rubber_tube_does_not_assume_dimension_roles():
    name = "Трубка вспененный каучук 28/13 L=2м Тмакс=110°C черная"
    facts, _ = validate_supplier_row({"name": name}, [])
    values = {f["name"]: f["value"] for f in facts}
    assert values["Материал"] == "вспененный каучук"
    assert values["Максимальная температура"] == "110"
    assert "Толщина стенки трубы" not in values
    assert "Наружный диаметр" not in values


@pytest.mark.parametrize(
    ("title", "role"),
    [
        ("Швеллер сталь 72х72х4", "Марка стали"),
        ('Коллектор нержавеющая сталь 2" ВР', "Марка стали"),
        ("Задвижка сталь 30с964нж Ду100", "Марка стали"),
        ("Радиатор трубчатый 30 V 1-500", "Напряжение"),
        ("Фланец ТЭН 14кВт", "Напряжение"),
    ],
)
def test_dimensions_and_marking_are_not_material_grade_or_voltage(title, role):
    facts, _ = validate_supplier_row(dict(name=title), [])
    assert not any(f["name"] == role for f in facts)


def test_missing_model_type_uses_explicit_product_noun():
    facts, _ = validate_supplier_row(dict(name="Подставка для насоса"), [])
    assert [f["value"] for f in facts if f["name"] == "Тип изделия"] == ["Подставка"]


def test_voltage_must_not_come_from_power_in_longer_quote():
    title = "ТЭН 14кВт для бойлера"
    facts, _ = validate_supplier_row(
        dict(name=title),
        [dict(name="Напряжение", value="14", unit="В", evidence="14кВт для бойлера")],
    )
    assert not any(f["name"] == "Напряжение" for f in facts)


def test_unrelated_connection_and_designation_in_long_quote():
    title = "Счётчик газа м/о 160 мм с фильтром 3 мкм"
    facts, _ = validate_supplier_row(
        dict(name=title),
        [
            dict(name="Размер соединения штуцер-источник", value="160", unit="мм", evidence=title),
            dict(name="Техническое обозначение", value="3 мкм", unit=None, evidence=title),
        ],
    )
    assert [f["name"] for f in facts if f["value"] in ("160", "3 мкм")] == ["Межосевое расстояние"]
    facts, _ = validate_supplier_row(dict(name="Шина фиксирующая для труб"), [])
    assert any(f["name"] == "Тип изделия" and f["value"] == "Шина фиксирующая" for f in facts)


def test_supply_voltage_is_not_cable_section_and_accessory_is_not_tank():
    facts, _ = validate_supplier_row(dict(name="Насос дренажный X-3 1x230В/50 Гц кабель 15м"), [])
    labels = {f["name"] for f in facts}
    assert "Напряжение" in labels
    assert not labels.intersection(
        {"Длина", "Сечение жилы кабеля", "Марка кабеля", "Количество жил"}
    )
    facts, _ = validate_supplier_row(dict(name="Мембрана для бака 120 л"), [])
    assert [(f["name"], f["value"]) for f in facts] == [("Тип изделия", "Мембрана")]


def test_fitting_model_and_sizing_context():
    facts, _ = validate_supplier_row(dict(name="Кран латунный R882 Ду 25"), [])
    assert any(f["name"] == "Модель" and f["value"] == "R882" for f in facts)
    name = "Скоба для труб 20-30 мм"
    facts, _ = validate_supplier_row(
        dict(name=name),
        [dict(name="Диапазон измерения", value="20-30", unit="мм", evidence=name)],
    )
    assert not any(f["name"] == "Диапазон измерения" for f in facts)


def test_model_after_purpose_and_accessory_size():
    name = "Узел подачи для отопления VX811-4 в комплекте проставки Ду25 L=90мм"
    proposal = dict(name="Модель", value="VX811-4", unit=None, evidence="для отопления VX811-4")
    facts, _ = validate_supplier_row(dict(name=name, article="VX811Y65"), [proposal])
    assert any(f["name"] == "Модель" and f["value"] == "VX811-4" for f in facts)
    assert not any(f["name"] in ("Условный проход", "Длина") for f in facts)
    facts, _ = validate_supplier_row(dict(name=name, article="VX8118Y65"), [proposal])
    assert not any(f["name"] == "Модель" for f in facts)


def test_separate_series_requires_own_article_and_whole_token():
    name = "Соединение латунь с краном R892"
    for title, article, expected in [
        (name, "R892Y015", True),
        (name, "R8921Y015", False),
        (name + "-2", "R892Y015", False),
        ("Соединение для клапана R892", "R892Y015", False),
    ]:
        facts, _ = validate_supplier_row(dict(name=title, article=article), [])
        assert any(f["name"] == "Модель" and f["value"] == "R892" for f in facts) == expected
    facts, _ = validate_supplier_row({"name": "Детали присоединительные чугун"}, [])
    assert ("Тип изделия", "Детали присоединительные") in {(f["name"], f["value"]) for f in facts}


def test_manifold_outlets_and_qualified_material():
    name = 'Коллектор 6в 3/4"'
    facts, _ = validate_supplier_row(dict(name=name), [])
    assert not any(f["name"] == "Напряжение" for f in facts)
    facts, _ = validate_supplier_row(dict(name="Отвод сталь нерж 90гр"), [])
    assert [f["value"] for f in facts if f["name"] == "Материал"] == ["нержавеющая сталь"]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Воздуховод гибкий D100 МаркаЗавода AX-12", False),
        ("Воздуховод гибкий D100 МаркаЗавода AX-12 .", False),
        ("Воздуховод гибкий модель AX-12", True),
        ("Воздуховод AX-12 МаркаЗавода AX-12", True),
    ],
)
def test_ordering_code_is_not_independent_model_evidence(title, expected):
    row = dict(name=title, brand="МаркаЗавода", article="AX-12")
    proposal = dict(name="Модель", value="AX-12", unit=None, evidence="AX-12")
    facts, _ = validate_supplier_row(row, [proposal])
    assert any(f["name"] == "Модель" and f["value"] == "AX-12" for f in facts) == expected
    assert row["article"] == "AX-12"


@pytest.mark.parametrize(
    ("title", "field"),
    [
        ("Выключатель поплавковый кабель 15 м", "Длина"),
        ("Редуктор для затвора Ду 150", "Условный проход"),
        ("Набор метчиков М5-М10", "Резьба"),
        ("Экран для радиатора 8 секций", "Количество секций"),
    ],
)
def test_target_and_kit_values_are_not_comparison_dimensions(title, field):
    facts, _ = validate_supplier_row(dict(name=title), [])
    assert not any(f["name"] == field for f in facts)
