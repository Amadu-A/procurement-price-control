# tests/test_santech_fields.py
"""Потери моделей и ошибки назначения из контрольного прогона, без привязки к SKU."""

import pytest

from app.domain.santech_facts import validate_supplier_row


@pytest.mark.parametrize(
    ("title", "brand", "code", "model"),
    [
        (
            "Пресс-инструмент электрический для обжатия радиальных фитингов ROMAX 3000 AC 230В",
            "Rothenberger",
            "1000001001",
            "ROMAX 3000 AC",
        ),
        (
            "Радиатор биметаллический Корвет 500*80 12 секций Qну=1956 Вт",
            "Русский Радиатор",
            "RRC500*80BM12",
            "Корвет 500*80",
        ),
        (
            "Вентилятор крышный серый центробежный сталь оцинкованная",
            "ERA PRO",
            "ERF 192",
            "ERF 192",
        ),
        ('Колпачок для клапана T29C/T31C 1/2" хром T26C', "Giacomini", "T26CX003", "T26C"),
        ('Отвод телескопический 1/2" R173', "Giacomini", "R173X003", "R173"),
        ("Втулка адаптерная P19 M28-M30", "Giacomini", "P19Y001", "P19"),
        ("Контроллер S11 CT-K 230В 5Нм", "Wester", "0-04-0200", "S11 CT-K"),
        (
            'Узел нижнего/бокового подключения ручной регулировки Ду 15 Ру10 1/2"x16 однотр прямой штуцер с герметичной прокладкой R314N',
            "Giacomini",
            "R314NX002",
            "R314N",
        ),
        ("Отвод T15TG", "Giacomini", "T15TGX004", "T15TG"),
        ("Верстак универсальный ROBENCH 800", "Rotorica", "RT.1186800", "ROBENCH 800"),
        (
            'Удлинитель телескопический 3/4"ПУx3/4"ПУ ВР/нак/гайка R176P',
            "Giacomini",
            "R176PY018",
            "R176P",
        ),
        (
            "Мановакуумметр ТМВ-510Р.00 радиальный Дк100мм -0,1-0,5 МПа",
            "Росма",
            "00000007307",
            "ТМВ-510Р.00",
        ),
        ("Электропривод Z008 CT-S 24В", "Завод", "00123", "Z008 CT-S"),
    ],
)
def test_complete_model(title, brand, code, model):
    row = dict(
        name=f"{title} {brand} {code}",
        brand=brand,
        article=code,
        category="Вентилятор крышный ERF ERA PRO" if code == "ERF 192" else None,
    )
    facts, _ = validate_supplier_row(row, [])
    assert [f["value"] for f in facts if f["name"] == "Модель"] == [model]


def test_meter_nominal_not_range():
    title = "Теплосчетчик ультразвуковой Пульсар (РОС) Ду15-0,6 Ру16 б/к"
    facts, _ = validate_supplier_row(dict(name=title), [])
    assert ("Условный проход", "15") in {(x["name"], x["value"]) for x in facts}


@pytest.mark.parametrize(
    ("title", "label", "value", "unit"),
    [
        (
            'Бобышка сталь нержавеющая No3 БП-БТ-55 вварная прямая ВР G1/2" L=55мм для термометра биметаллического',
            "Техническое обозначение",
            "No3",
            None,
        ),
        (
            'Картридж бактерицидный уголь из скорлупы кокосовых орехов и KDF 1 мкм Slim Line 10"',
            "Зона действия",
            "1",
            "мкм",
        ),
        ("Насос 1х230В/50 Гц", "Напряжение", "50", "Гц"),
        ("Манометр ТМ-110Р.00 Дк63", "Модель", "ТМ-110Р", None),
        ("Вентиль сталь AISI 304", "Модель", "AISI 304", None),
        ("Клапан рабочее давление 10 бар", "Номинальное давление", "10", "бар"),
    ],
)
def test_unrelated_values_do_not_reach_offer(title, label, value, unit):
    facts, _ = validate_supplier_row(
        dict(name=title), [dict(name=label, value=value, unit=unit, evidence=title)]
    )
    assert not any(x["name"] == label and x["value"] == value for x in facts)


@pytest.mark.parametrize(
    ("title", "name", "value"),
    [
        ("Воронка водосточная Ду 100 в сборе", "Напряжение", "100"),
        ("Радиатор S100 12 секций", "Модель", "S100 12"),
        ("Насос T1 PN16 3х380В/50 Гц", "Модель", "T1 PN16"),
        ("Крышка пластиковая с гайкой М30х1,5", "Тип изделия", "Гайка"),
        ("Манжета переходная резина на чугун Дн 123х110", "Материал", "чугун"),
    ],
)
def test_local_risk_isolated_for_current_and_old_facts(title, name, value):
    from app.domain.santech_facts import reconcile

    proposal = dict(
        name=name, value=value, unit="В" if name == "Напряжение" else None, evidence=value
    )
    prior = dict(hash="same", facts=[dict(proposal, origin="vlm")])
    fs, _ = reconcile(dict(name=title), [proposal], dict(previous=prior, hash="same"))
    assert not any(x["name"] == name and x["value"] == value for x in fs)


@pytest.mark.parametrize(
    ("title", "name", "value", "unit", "evidence", "keep"),
    [
        ("Задвижка клиновая сталь газ Ду 150 Ру25", "Материал", "сталь", None, "сталь", True),
        ("Задвижка чугун клин сталь Ду 100 Ру16", "Материал", "сталь", None, "сталь", False),
        ("Клапан обратный чугун шар чугун+NBR", "Материал", "чугун", None, "чугун", True),
        ("Диск сталь+EPDM для клапана Ду 50", "Материал", "сталь", None, "сталь", False),
        (
            "Угольник для подключения радиатора латунь пресс Дн 16х15 L=250мм",
            "Длина",
            "0.25",
            "м",
            "L=250мм",
            True,
        ),
        (
            "Кран для манометра трехходовой Ду 15 Ру16",
            "Номинальное давление",
            "16",
            None,
            "Ру16",
            True,
        ),
        (
            "Фланец плоский сталь Ду 125 Ру16 тип 01 ряд 1",
            "Техническое обозначение",
            "тип 01",
            None,
            "тип 01",
            True,
        ),
    ],
)
def test_product_property_does_not_describe_accessory(title, name, value, unit, evidence, keep):
    from app.domain.santech_facts import reconcile

    prior = dict(name=name, value=value, unit=unit, evidence=evidence, origin="rule")
    fs, _ = reconcile(
        dict(name=title), [], dict(previous=dict(hash="same", facts=[prior]), hash="same")
    )
    assert any(f["name"] == name and f["value"] == value for f in fs) == keep
