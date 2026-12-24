# tests/test_zenon_facts.py
"""Инварианты адресного перерасчёта и повторной загрузки Зенона."""

from types import SimpleNamespace

import pytest

from app.application.catalog_enrichment import CatalogEnrichment
from app.domain.catalog_enrichment import merge_text_sources, model_row
from app.domain.specification_inputs import prepare
from app.domain.structured_matching import evaluate
from app.domain.zenon_facts import zenon_facts


def sample(title, category="", **kwargs):
    fields = dict(
        name=title,
        category=category,
        catalog_name=title,
        article=None,
        mpn=None,
        manufacturer=None,
        brand=None,
        description=None,
        structured=[],
    )
    return dict(offer_id="one", fields=fields, zenon=True, hash="new", **kwargs)


def extract(title, category="", proposals=()):
    item = sample(title, category)
    facts, _ = zenon_facts(model_row(1, item["fields"]), list(proposals), item)
    screen, meta = merge_text_sources([], {"sources": []}, [dict(facts=facts)])
    return {f["name"]: (f["value"], f.get("unit")) for f in screen}, facts, meta


@pytest.mark.parametrize("size", [19, 32, 55])
def test_badges(size):
    title = f"Сменная оснастка пресса для вальцовки значков диаметром {size} мм"
    result, _, _ = extract(
        title, proposals=[dict(name="Диаметр", value=str(size), unit="мм", evidence=title)]
    )
    assert result["Диаметр значка"] == (str(size), "мм")
    assert "Диаметр" not in result


@pytest.mark.parametrize("sep", ["x", "X", "х", "×"])
def test_sheet(sep):
    title = f"АБС, тиснение 02, толщина 2,5\u00a0мм, серый,, 1000{sep}2340 мм"
    result, facts, _ = extract(title, "Листовые материалы / АБС-пластики листовые")
    assert result["Тип изделия"] == ("Лист", None)
    assert result["Материал"] == ("АБС", None)
    assert result["Тиснение"] == ("02", None)
    assert result["Толщина"] == ("2.5", "мм")
    assert result["Размер"] == ("1000×2340", "мм")
    assert not result.keys() & {"Длина", "Ширина", "Единица измерения"}
    assert any(f["evidence"] == f"1000{sep}2340 мм" for f in facts)
    assert extract(title)[0].get("Тип изделия") != ("Лист", None)


def test_roles():
    title = "Ёлочный шар Ø6см, пластик, с алюминиевой вставкой D=42мм"
    result, _, meta = extract(title)
    assert result["Диаметр шара"] == ("60", "мм")
    assert result["Диаметр вставки"] == ("42", "мм")
    assert result["Материал вставки"] == ("алюминий", None)
    assert result["Материал"] == ("пластик", None)
    assert not meta["text_conflicts"] and "Диаметр" not in result
    assert extract("Для цепочек с диаметром звена 2.4 мм")[0]["Диаметр звена"] == ("2.4", "мм")


def test_layer_order_and_unsupported_dimension():
    title = "Пластик, АБС, 1.5 мм, 2 слоя, шагреневый белый-черный, матовый, 0,6 х 1.2 м"
    result, _, _ = extract(title, "Листы для гравировки")
    assert result["Цвет"][0] == "белый-черный"
    assert result["Фактура"][0] == "шагреневый"
    assert result["Толщина"] == ("1.5", "мм")
    assert result["Количество слоев"][0] == "2"
    assert result["Размер"] == ("0.6×1.2", "м")
    result, facts, _ = extract(title)
    assert "Толщина" not in result
    assert any(f.get("search_reason") and f["value"] == "1.5" for f in facts)


def test_series_and_filament():
    for suffix, finish in [("G", "глянцевая"), ("M", "матовая")]:
        title = (
            f"Плёнка мономерная, серия 004, 004{suffix}, осенне-жёлтая, {finish}, 1.22 x 50 м o031"
        )
        result, _, _ = extract(title)
        assert result["Поверхность"][0] == finish
        assert result["Серия"][0] == "004"
        assert result["Цвет"][0] == "осенне-жёлтая"
        assert result["Маркировка"][0] == "o031"
        assert result["Техническое обозначение"][0] == "004" + suffix
    for polymer in ("ABS", "PETG"):
        result, _, _ = extract(f"FILAMENT 3D {polymer} Зеленый пластик 2 кг 1.85 мм")
        assert result["Материал"][0] == polymer and result["Цвет"][0] == "Зеленый"
        assert result["Вес"] == ("2", "кг") and result["Диаметр нити"] == ("1.85", "мм")
        assert "Количество слоев" not in result


def test_marks_and_two_measurements():
    title = "Плёнка мономерная, серия 003, *010G, белая, глянцевая, 1×40 м o004"
    assert extract(title)[0]["Техническое обозначение"][0] == "*010G"
    result, _, _ = extract("Нож, толщина реза 7.7 мм, толщина лезвия 0,63 мм")
    assert result["Толщина реза"] == ("7.7", "мм")
    assert result["Толщина лезвия"] == ("0.63", "мм")
    assert "Толщина" not in result
    result, _, _ = extract("Крепление, диаметр внешний 50 мм, диаметр крепления изделия 21 мм")
    assert result["Наружный диаметр"] == ("50", "мм")
    assert result["Диаметр крепления"] == ("21", "мм")
    result, _, _ = extract("Бейдж 70×54 мм с окном 50×15 мм")
    assert result["Размер"] == ("70×54", "мм")


def test_thread_does_not_remove_verified_length():
    item = sample("Болт стяжной M8х65 мм")
    length = dict(name="Длина", value="0.065", unit="м", evidence="65 мм", origin="vlm")
    item["previous"] = dict(offer_id="one", input=item["fields"], facts=[length])
    facts, _ = zenon_facts(model_row(1, item["fields"]), [], item)
    assert any(f["name"] == "Длина" and f["value"] == "0.065" for f in facts)
    assert any(f["name"] == "Размер" and f.get("usage") == ["search"] for f in facts)


def test_sheet_suffix_and_component_color():
    assert extract("ПЭТ-Г, толщина 4 мм", "Листовые материалы")[0]["Материал"][0] == "ПЭТ-Г"
    result, _, _ = extract("Гирлянда, чёрный провод, 5 м")
    assert result["Цвет провода"][0] == "чёрный" and "Цвет" not in result


def test_component_and_multiplication():
    result, _, _ = extract("Алюминиевая двухсекционная лестница 2 х 12, Кат.№ 001")
    assert result["Количество секций"] == ("2", "шт")
    assert "Размер" not in result
    assert extract("Плёнка, белый клей, белая, глянцевая")[0]["Цвет"][0] == "белый"
    assert extract("Нож, угол заточки 45°")[0]["Угол заточки"] == ("45", "град")


@pytest.mark.parametrize(
    "title,section",
    [
        ("Оснастка. Сменная оснастка пресса для вальцовки значков диаметром {} мм", ""),
        ("АБС, тиснение 02, толщина {} мм, серый, 1230 х 2410 мм", "Пластики листовые"),
    ],
)
def test_matching_across_executions(title, section):
    row = dict(row_id=1, name=title.format(3), article="", unit="", note="", brand="")
    cards = {}
    for k in ("3", "4"):
        name = title.format(k)
        _, facts, _ = extract(name, section)
        cards[k] = dict(
            name=name,
            common=[],
            provenance={"text_sources": [dict(offer_id=k, facts=facts)]},
            offer_facts=[dict(id=k, name=name, brand=None, mpn=None)],
        )
    choice, diagnostic = evaluate(row, prepare(row, []), [("4", None), ("3", None)], cards)
    assert choice[0] == "3" and diagnostic[0]["offers"][0]["conflicting_characteristics"]
    assert not prepare(dict(row, name="Пластик, 3 мм"), [])["comparison"]["sufficient"]


def test_not_dimension():
    for title in (
        "Секция 3 х 5, кат. № 456",
        "Крепление M6х30 мм",
        "Модель XR54x50 мм",
        "Свет 2x5 Вт",
    ):
        assert not extract(title)[0].keys() & {"Размер", "Мощность"}
    assert extract("Комплект, упаковка 40×90 мм")[0]["Размер в упаковке"] == ("40×90", "мм")
    assert "Мощность" not in extract("Питание, до 30 Вт")[0]
    assert extract("Лист 12 х 40 см (для рамы 18 х 50 см)")[0]["Размер"] == ("12×40", "см")


@pytest.mark.asyncio
async def test_worker_profile():
    class Runner:
        async def claim(self):
            return {}, {"id": sample("Рулон, толщина 0.4 мм, 1,3×60 м")}

        async def extract_catalog(self, rows):
            assert rows[0]["name"] == rows[0]["catalog_name"]
            return dict(
                content='{"items":[{"row_id":0,"characteristics":[]}]}', usage={}, finish="stop"
            )

        async def save(self, job, items, ready, metrics):
            self.result = ready["id"]

    store = Runner()
    await CatalogEnrichment(store, store, SimpleNamespace(catalog_vlm_timeout=3)).step()
    assert store.result[0] == "enriched"
    assert {"Толщина", "Размер"} <= {f["name"] for f in store.result[1]["facts"]}
