# tests/test_metallservis_facts.py
"""Семантика шапок десяти книг МЕТАЛЛСЕРВИС, без персональных цен и документов."""

import pytest

from app.domain.characteristics import dictionary
from app.infrastructure.sources.metallservis.facts import extract


def _facts(series, group, primary, second, token, first="Марка", **extra):
    """Формирует минимальную строку печатной таблицы и сохраняет все роли с координатами."""
    row = dict(
        group=group, primary=primary, header=[first, second], address="A7", group_address="A5"
    )
    return {
        (r["name"], r["value"], r["unit"], r["source"]) for r in extract(series, row | extra, token)
    }


def test_sheet_grade_treatment_and_missing_grade():
    """Пустая марка не наследуется, код марки, обработка и состояние не смешиваются."""
    props = _facts(
        "listovojprokat", "СТАЛЬ ЛИСТОВАЯ Г/К", "Ст08пс н/обр УЗК неконд", "толщина", "4"
    )
    assert {
        ("Марка стали", "Ст08пс", None, "A7"),
        ("Технология", "Г/К", None, "A5"),
        ("Вид обработки", "н/обр", None, "A7"),
        ("Вид обработки", "УЗК", None, "A7"),
        ("Состояние", "неконд", None, "A7"),
        ("Толщина", "4", "мм", "B7"),
    } <= props
    assert _facts("listovojprokat", "ЛИСТ РИФЛЕНЫЙ", "", "толщина", "4") == {
        ("Толщина", "4", "мм", "B7")
    }


def test_steel_continuation_does_not_change_grade():
    """У продолжения свой адрес, числовое оформление диаметра не меняет его значения."""
    props = _facts(
        "kachestvst", "КРУГ", "09Г2С", "диаметр", "24,00", address="F69", second_address="B75"
    )
    assert props == {("Марка стали", "09Г2С", None, "F69"), ("Диаметр", "24", "мм", "B75")}


def test_aluminium_angle_disputed_heading():
    """Две подписи «полка» не доказывают, что последнее число является толщиной."""
    props = _facts("cvetmet", "АЛЮМИНИЕВЫЙ УГОЛОК", "АД31Т1 12x12", "полка", "1,5", "полка")
    assert props == {
        ("Марка", "АД31Т1", None, "A7"),
        ("Размер профиля", "12×12", "мм", "A7"),
        ("Параметр прайса (полка)", "1,5", None, "B7"),
    }


def test_diameter_column_changes_meaning():
    """У рулона нет диаметра, у фланца параметр означает номинальный диаметр."""
    props = _facts(
        "engineering", "Фланцы стальные", "Фланец воротниковый Ду сталь Py16", "диаметр", "15"
    )
    assert {
        ("Номинальный диаметр", "15", "мм", "B7"),
        ("Материал", "сталь", None, "A7"),
        ("Исполнение", "воротниковый", None, "A7"),
        ("Номинальное давление", "16", None, "A7"),
    } <= props
    roll = _facts(
        "engineering", "Теплоизоляция", "Рулон полиэтилен 13мм x 1м x 7м", "диаметр", "13"
    )
    assert {
        ("Толщина", "13", "мм", "A7"),
        ("Ширина", "1", "м", "A7"),
        ("Длина", "7", "м", "A7"),
    } <= roll
    assert all(f[0] != "Диаметр" for f in roll)


def test_diameter_disagreement_and_outlets():
    """Расхождение обозначений сохраняется, количество выходов не считается Ду."""
    props = _facts("engineering", "Задвижки", "Задвижка Ду 80 Ру4", "диаметр", "40")
    assert ("Проверка размера", "Ду 80, в колонке диаметра 40", None, "B7") in props
    manifold = _facts("engineering", "Коллекторы", "Коллектор Ду 3 выхода Ру16", "диаметр", "20")
    assert ("Номинальный диаметр", "20", "мм", "B7") in manifold
    assert ("Количество выходов", "3", None, "A7") in manifold
    assert not any(n == "Проверка размера" for n, *_ in manifold)
    gasket = _facts("engineering", "Прокладки", "Прокладка Ду 20 h=2м", "диаметр", "20")
    assert all(f[0] != "Длина" for f in gasket)


@pytest.mark.parametrize(
    ("text", "diameter", "length"), [("Болт 16 к.п.10.9", "16", "100"), ("Анкер 10", "10", "40")]
)
def test_fastener_diameter_and_length(text, diameter, length):
    """Длина из второго поля и класс из названия не подменяют диаметр."""
    props = _facts("krepezh", "Крепёж", text, "длина", length, "Наим.,Диаметр")
    assert ("Диаметр", diameter, "мм", "A7") in props
    assert ("Длина", length, "мм", "B7") in props
    if text.startswith("Болт"):
        assert ("Класс прочности", "10.9", None, "A7") in props


def test_mesh_width_separate_from_wire():
    """У сетки физические значения первого и второго полей различаются по смыслу."""
    props = _facts("metizy", "СЕТКА ПЛЕТЕНАЯ", "10.00х1.00", "ширина", "1000", "Наименование")
    assert props == {
        ("Размер ячейки", "10", "мм", "A7"),
        ("Диаметр проволоки", "1", "мм", "A7"),
        ("Ширина", "1000", "мм", "B7"),
    }


def test_two_stainless_designations():
    """Наименование AISI и отечественное обозначение являются двумя фактами."""
    props = _facts(
        "nerzhaveika", "СТАЛЬ ЛИСТОВАЯ НЕРЖАВ", "AISI 304 L (08Х18Н10) 2B", "толщина", "0.5"
    )
    assert {v for n, v, *_ in props if n == "Марка стали"} == {"AISI 304L", "08Х18Н10"}
    assert ("Тип поверхности", "2B", None, "A7") in props


def test_profile_colour_kept_without_changing_importance():
    """Цвет из обозначения не становится толщиной или персональным ключом бренда."""
    props = _facts("profnastil", "ПРОФНАСТИЛ", "С20 1100(1150)-0.5 RAL 8017", "толщина", "0,5")
    assert {
        ("Цвет", "RAL 8017", None, "A7"),
        ("Толщина", "0.5", "мм", "B7"),
        ("Профиль", "С20", None, "A7"),
    } <= props


def test_beam_designation_and_unsplit_grade():
    """Профиль двутавра не выражен в мм, перечень в названии арматуры не делится."""
    props = _facts("sortovojprokat", "БАЛКИ ДВУТАВРОВЫЕ", "14", "Хар-ка", "Б2", "Размеры")
    assert props == {("Размер", "14", None, "A7"), ("Исполнение", "Б2", None, "B7")}
    rebar = _facts("sortovojprokat", "АРМАТУРА", "кл А3 А400;500 12м", "диаметр", "10")
    assert ("Класс арматуры", "кл А3 А400;500", None, "A7") in rebar
    assert all(f[0] != "Марка стали" for f in rebar)


def test_pipe_geometry_and_dictionary():
    """Ду, наружный диаметр и стороны профиля остаются независимыми ролями."""
    vgp = _facts("truby", "ТРУБЫ ГОСТ 3262-75", "ДУ 15 черн", "стенка", "2")
    assert vgp == {
        ("ГОСТ", "ГОСТ 3262-75", None, "A5"),
        ("Номинальный диаметр", "15", "мм", "A7"),
        ("Толщина стенки", "2", "мм", "B7"),
    }
    for n, v, u, _ in vgp:
        assert dictionary().normalized(n, v, u or "")[3] is None
    tube = _facts("truby", "ТРУБЫ Х/Д", "6 Ст10", "стенка", "0,8")
    assert {
        ("Наружный диаметр", "6", "мм", "A7"),
        ("Толщина стенки", "0.8", "мм", "B7"),
        ("Марка стали", "Ст10", None, "A7"),
    } <= tube
    rect = _facts("truby", "ТРУБЫ ПРЯМОУГ", "30х20", "стенка", "1,2")
    assert {
        ("Ширина", "30", "мм", "A7"),
        ("Высота", "20", "мм", "A7"),
        ("Толщина стенки", "1.2", "мм", "B7"),
    } <= rect
    assert all("диаметр" not in name.lower() and name != "Марка стали" for name, *_ in rect)
