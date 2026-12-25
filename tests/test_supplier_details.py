# tests/test_supplier_details.py
"""Публичный выпуск, сводные факты и независимость ключей от заголовка."""

from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.domain import valtec
from app.domain.catalog_characteristics import compose
from app.domain.specification_prices import PriceUnavailable, price_offer
from app.infrastructure.database.valtec import pairs
from app.infrastructure.sources.generic import GenericParser
from tests.test_specification_pricing import offer, query

NAME = "Автоматический регулятор перепада давления регулируемый"
VARIANT = "1”, 5-50 кПа, 15-2000 л/ч, с имп. трубкой 1 м"
CODE = "VT.043.G.0601"
EXPECTED = NAME + " 1″, 5–50 кПа, 15–2000 л/ч, с имп. трубкой 1 м · " + CODE


def example(variant=VARIANT, edition=""):
    w = Workbook()
    w.properties.title = edition
    sh = w.active
    sh.title = "Арматура"
    sh.append(["Арматура"])
    sh.merge_cells("A1:E1")
    sh.append(["Клапаны"])
    sh.merge_cells("A2:E2")
    sh.append([None, "Артикул", "Наименование", "Размер/количество", "Цена за единицу"])
    sh.append([None, "VT.043.G.0401", NAME, '1/2", 5-50 кПа', 300])
    sh.append([None, CODE, None, variant, 400])
    sh.append([None, "VT.043.G.0602", None, '1", 5–60 кПа', 500])
    sh.merge_cells("C4:C6")
    f = BytesIO()
    w.save(f)
    return f.getvalue()


def test_public_grid(tmp_path, settings):
    path = tmp_path / "test.xlsx"
    path.write_bytes(example())
    parser = GenericParser(settings)
    old = parser.parse_configured(path, {}, lambda *_: None).rows
    parsed = parser.parse_configured(path, dict(_valtec_public=True), lambda *_: None)
    assert parsed.parser_version == valtec.VERSION
    assert [r["source_key"] for r in parsed.rows] == [r["source_key"] for r in old]
    item = parsed.rows[1]
    assert item["values"]["name"] == EXPECTED
    assert item["raw"]["name"] == NAME and item["source_details"]["name_cell"] == "C4"
    assert valtec.title(EXPECTED, VARIANT, CODE) == EXPECTED
    assert (
        valtec.title('Вентиль 1" 5—50 кПа', "1″, 5-50 кПа", "A-001")
        == 'Вентиль 1" 5—50 кПа · A-001'
    )
    assert valtec.title('Линия 11"', "1″", "0001").endswith(" 1″ · 0001")
    params = item["source_details"]["params"]
    assert {v["name"] for v in params} == {
        "Размер",
        "Диапазон перепада давления",
        "Расход",
        "Импульсная трубка",
        "Длина импульсной трубки",
    }
    attrs = compose(
        [
            dict(
                raw=dict(valtec=True, param=params),
                origin="file",
                title=NAME,
                offer_id="o",
                source_id="s",
            )
        ],
        {},
    )
    assert len(attrs["characteristics"]) == 5
    assert not any(
        v["name"] in ("Условный проход", "Номинальное давление", "Длина")
        for v in attrs["characteristics"]
    )
    path.write_bytes(example(None))
    missing = parser.parse_configured(path, dict(_valtec_public=True), lambda *_: None).rows[1]
    assert missing["values"]["name"] == NAME + " · " + CODE
    rows = [dict(product_id="p", key=k, file=k, conditions=[]) for k in ("old", "new")]
    item["source_details"]["edition"] = "2026-12-03"
    missing["source_details"]["edition"] = "2026-12-18"
    links = dict(old=item, new=missing)
    assert not pairs([rows[0], dict(rows[1], conditions=["OEM"])], links, "new")
    assert not pairs([rows[0], dict(rows[1], product_id="other")], links, "new")
    assert pairs(rows, links, "new") == {"old": "new"}
    assert (
        missing["values"]["name"] == EXPECTED
        and missing["source_details"]["evidence"]["variant_cell"] == "D5"
    )

    item["source_details"].pop("successor")
    item["source_details"]["edition"] = "2026-12-24"
    assert pairs(rows, links, "old") == {"new": "old"}
    assert "evidence" not in missing["source_details"]
    assert missing["values"]["name"] == NAME + " · " + CODE


def test_explicit_and_unclassified_parts_are_not_competing_values():
    params = valtec.parameters("Узел этажный", '3/4", 2 вых., ввод слева, специальный, по заявке')
    assert [(p["name"], p["value"]) for p in params] == [
        ("Размер", "3/4″"),
        ("Количество выходов", "2"),
        ("Сторона ввода", "слева"),
        ("Уточнение исполнения по прайсу", "специальный, по заявке"),
    ]
    attrs = compose(
        [
            dict(
                raw=dict(valtec=True, param=params),
                origin="file",
                title="Узел этажный",
                offer_id="o",
                source_id="s",
            )
        ],
        {},
    )
    assert len(attrs["characteristics"]) == 4
    assert not attrs["characteristic_provenance"]["current_conflicts"]
    mixed = valtec.parameters("Отвод", '40 мм х 3/4", 30°')
    assert mixed == [
        dict(name="Размеры", value="40 мм х 3/4″", unit=None),
        dict(name="Угол", value="30", unit="°"),
    ]
    assert valtec.parameters("Датчик", "IP54, Ду 15 мм, 5-10 мм") == [
        dict(name="Степень защиты", value="IP54", unit=None),
        dict(name="Условный проход", value="15", unit=None),
        dict(name="Размер", value="5–10", unit="мм"),
    ]
    assert valtec.parameters("Узел", "4 вых. (3 контура), 2 канала, 1,5 м куб./ч") == [
        dict(name="Количество выходов", value="4", unit=None),
        dict(name="Количество контуров", value="3", unit=None),
        dict(name="Количество каналов", value="2", unit=None),
        dict(name="Расход", value="1,5", unit="м³/ч"),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('3/4", 15–25 мм', "3/4″, 15–25 мм"),
        ("10 мм, 20 х 30 х 40 мм, 5 см", "10 мм, 20 х 30 х 40 мм, 5 см"),
        ('1/2", 1/2", 1"', "1/2″, 1/2″, 1″"),
    ],
)
def test_unlabelled_sizes_keep_units_and_axis_order(text, expected):
    assert valtec.parameters("Узел", text) == [dict(name="Размеры", value=expected, unit=None)]


def test_public_is_not_agreed():
    assert not valtec.public_source(
        dict(
            adapter="generic",
            url="https://valtec.ru/document/price.html",
            config=dict(columns={"purchase": "R"}),
        )
    )
    assert not valtec.publication(
        dict(
            origin="manual",
            source_url="https://valtec.ru/document/valtec-full-price-2026-12-18.xlsx",
        )
    )
    assert not valtec.website("https://valtec.ru.example/document/price.html")
    with pytest.raises(PriceUnavailable, match="Публичный прайс"):
        price_offer(
            query("Регулятор"),
            offer(source_details=dict(profile="valtec_public")),
            [],
            dict(
                date=date(2026, 12, 22), tax_comparison_mode="estimate", comparison_currency="RUB"
            ),
        )
