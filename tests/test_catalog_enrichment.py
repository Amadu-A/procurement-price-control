# tests/test_catalog_enrichment.py
"""Контракт пакетного извлечения, подтверждение цитат и приоритет источников."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.catalog_enrichment import CatalogEnrichment
from app.domain.catalog_enrichment import merge_text_sources, read_answer, validate_catalog_row


def test_flange_proof_and_damaged_response():
    name = "Фланец плоский сталь Ду 200 Ру25 тип 01 ряд 1 исп. B HXCX"
    facts, issues = validate_catalog_row(
        {"name": name},
        [{"name": "Марка стали", "value": "Ст.20", "unit": None, "evidence": "сталь Ст.20"}],
    )
    assert {f["name"]: f["value"] for f in facts} == {
        "Тип изделия": "Фланец",
        "Материал": "сталь",
        "Исполнение": "плоский",
        "Условный проход": "200",
        "Номинальное давление": "25",
        "Тип фланца": "01",
        "Ряд фланца": "1",
        "Исполнение уплотнительной поверхности": "B",
    }
    assert issues and all(f["evidence"] in name for f in facts)
    assert read_answer('{"items":[{"row_id":0,"characteristics":[]},{"row_id":') == [
        {"row_id": 0, "characteristics": []}
    ]
    assert read_answer(None) == []


def test_catalog_title_count_colour_and_component_evidence():
    name = (
        'Радиатор трубчатый 24 секции боковая подводка ВР G 3/4" RAL 9005 (черный) без кронштейнов'
    )
    proposals = [
        dict(name="Тип изделия", value="Радиатор", unit=None, evidence="Радиатор трубчатый"),
        dict(name="Боковая подводка", value="true", unit=None, evidence="боковая подводка"),
        dict(name="Длина", value="250", unit="мм", evidence="24 секции"),
    ]
    facts, issues = validate_catalog_row({"name": name}, proposals)
    values = {f["name"]: f["value"] for f in facts}
    assert values["Тип изделия"] == "Радиатор" and values["Количество секций"] == "24"
    assert (
        values["Боковая подводка"] == "да"
        and values["Цвет RAL"] == "9005"
        and values["Цвет"] == "черный"
    )
    assert values["Резьба"] == "G 3/4" and "Длина" not in values and issues
    for title in ("Радиатор без боковой подводки", "Радиатор. Боковая подводка отсутствует"):
        facts, _ = validate_catalog_row(
            {"name": title},
            [dict(name="Боковая подводка", value="true", unit=None, evidence=title)],
        )
        assert not any(f["name"] == "Боковая подводка" for f in facts)
    facts, _ = validate_catalog_row({"name": "Клапан чугунный с рукояткой из пластика"}, [])
    assert {f["value"] for f in facts if f["name"] == "Материал"} == {"чугун"}


def test_type_of_accessory_and_pack_unit_do_not_describe_product():
    for name, kind, wrong in (
        ("Сварочный аппарат (160 А; кабель 2,5 м)", "Сварочный аппарат", "Кабель"),
        ("Дюбель для кабель-канала 6x45, 50 шт.", "Дюбель", "Кабель"),
        ("Экран под ванну 1700 МДФ белая эмаль", "Экран", "Эмаль"),
    ):
        facts, _ = validate_catalog_row(
            {"name": name}, [dict(name="Тип изделия", value=kind, unit=None, evidence=name)]
        )
        assert any(f["value"] == kind for f in facts)
        assert all(f["value"] != wrong and f["name"] != "Единица измерения" for f in facts)
        if kind == "Дюбель":
            assert not {"Сечение жилы кабеля", "Марка кабеля", "Количество жил"} & {
                f["name"] for f in facts
            }
    facts, _ = validate_catalog_row({"name": "Коронка биметаллическая М42 Cobalt 8% 182 мм"}, [])
    assert not any(f["name"] == "Резьба" for f in facts)


def test_reference_precedes_text_and_conflicts_cannot_confirm():
    def fact(val):
        return {"name": "Материал", "value": val, "unit": None}

    source = {
        "offer_id": "sample",
        "facts": [dict(**fact("латунь"), origin="vlm", evidence="латунь")],
    }
    base = [fact("сталь")]
    facts, meta = merge_text_sources(base, {"sources": []}, [source])
    assert facts == base and meta["text_conflicts"] == ["Материал"]
    assert meta["text_sources"][0] == source and not meta["text_names"]
    assert merge_text_sources(base, meta, []) == (base, {"sources": []})


def test_cable_mark_is_distinct_from_brand_and_flow_from_volume():
    facts, _ = validate_catalog_row(
        {"name": "Гибкий кабель КГтп-ХЛ ПРОВОДНИК 4x50 мм2, 900м", "brand": "ПРОВОДНИК"}, []
    )
    assert {f["value"] for f in facts if f["name"] == "Марка кабеля"} == {"КГтп-ХЛ"}
    assert any(f["name"] == "Длина" and f["value"] == "900" for f in facts)
    for title, values in (("Краска 0,9 л", {"0.9"}), ("Насос 30 л/мин", set())):
        facts, _ = validate_catalog_row({"name": title}, [])
        assert {f["value"].replace(",", ".") for f in facts if f["name"] == "Объем"} == values


def test_existing_identifiers_are_not_counted_as_new_technical_properties():
    row = {"name": "Z-11", "brand": "No name", "article": "Z-11"}
    raw = [
        dict(name="Артикул", value="Z-11", unit=None, evidence="Z-11"),
        dict(name="Бренд", value="No name", unit=None, evidence="No name"),
    ]
    facts, _ = validate_catalog_row(row, raw)
    assert not facts


@pytest.mark.asyncio
async def test_partial_model_response_preserves_complete_rows():
    fields = dict(
        name="Фланец Ду20",
        article="",
        brand="",
        description="",
        mpn="",
        manufacturer="",
        category="",
        catalog_name="",
        structured=[],
    )
    store = AsyncMock()
    store.claim.return_value = (
        {"id": "job"},
        {v: {"hash": "current", "fields": fields} for v in ("a", "b", "c")},
    )
    models = AsyncMock()
    models.extract_catalog.return_value = {
        "finish": "length",
        "usage": {"prompt_tokens": 11, "completion_tokens": 10},
        "content": json.dumps(
            {
                "items": [
                    {"row_id": 1, "characteristics": []},
                    {"row_id": 2, "characteristics": []},
                    {"row_id": 2, "characteristics": []},
                ]
            }
        ),
    }
    assert await CatalogEnrichment(store, models, SimpleNamespace(catalog_vlm_timeout=50)).step()
    job, items, ready, metrics = store.save.await_args.args
    assert ready["a"][0] == ready["c"][0] == "retry" and ready["b"][0] == "enriched"
    assert metrics["incomplete"] == 2 and metrics["requests"] == 1
