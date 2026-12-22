# tests/test_supplier_roles.py
"""Собственная модель и числовые поля с одинаковыми значениями разных ролей."""

import pytest

from app.domain.santech_facts import _foreign_fragment, validate_supplier_row


@pytest.mark.parametrize(
    ("title", "name", "value", "unit"),
    [
        ("Насос 1х220 В 50 Гц", "Напряжение", "50", "Гц"),
        ("Ванна 160х80 см", "Внутренняя длина", "160", "см"),
        ("Привод для задвижки 31ч21р", "Модель", "31ч21р", None),
        ("Фильтр 20 мкм", "Зона действия сенсорного датчика", "20", "мкм"),
        ("Прибор ПТ-520Р.02", "Модель", "ПТ-520Р", None),
        ("Переходник КТР ВР/НР", "Техническое обозначение", "КТР ВР/НР", None),
        ("Фланец 1040RA.CA ISO F16", "Техническое обозначение", "1040RA.CA ISO F16", None),
        ("Фланец сталь 1040RA.CA", "Марка стали", "1040RA", None),
        ("Комплект крепежных деталей Ду 32", "Условный проход", "32", "мм"),
    ],
)
def test_do_not_extend_quote_to_another_role(title, name, value, unit):
    assert _foreign_fragment(
        dict(name=title), dict(name=name, value=value, unit=unit, evidence=title)
    )


def test_model_excludes_separate_sum():
    facts, _ = validate_supplier_row(
        dict(name="Пульт управления УПТ-40(Б) 22+18 Завод", brand="Завод"), []
    )
    assert [(x["value"], x["evidence"]) for x in facts if x["name"] == "Модель"] == [
        ("УПТ-40(Б)", "УПТ-40(Б)")
    ]
