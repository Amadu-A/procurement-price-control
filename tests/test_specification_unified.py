# tests/test_specification_unified.py
"""Сквозные инварианты набора свойств, запроса к каталогу и снимка интерфейса."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.specification_name_matching import (
    SpecificationNames,
    query_text,
    reuse_extraction,
    search_plans,
)
from app.application.specification_pricing import SpecificationPricing
from app.domain.characteristics import dictionary
from app.domain.specification_grounding import grounded
from app.domain.specification_inputs import prepare
from app.domain.specification_measurements import compare_facts, fact
from app.infrastructure.specification_io import SpecificationDocuments, read_json
from app.infrastructure.storage import Storage
from tests.test_specification_pricing import query


def proposed(name, value, evidence, unit=None):
    return dict(name=name, value=value, evidence=evidence, unit=unit)


def test_dictionary_resolution_is_conservative():
    d = dictionary()
    assert d.find("Ширина рамы").relation == "canonical"
    frame = d.find("Толщина рамы")
    assert (frame.name, frame.relation, frame.role) == ("Рама", "general", "толщина")
    assert d.find("Регулировка наклона рамы") is None
    assert d.find("Кол-во полюсов").id == d.find("Количество полюсов").id
    assert d.find("Число полюсов").id != d.find("Количество полюсов").id


def test_units_with_context_and_unlabelled_axes():
    row = query("Корпус 300×500×200 мм, питание 230 В AC, с козырьком")
    props, errors = grounded(
        row,
        [
            proposed("Размер (В×Ш×Г)", "300×500×200", "300×500×200 мм", "мм"),
            proposed("Высота", "300", "300×500×200 мм", "мм"),
            proposed("Размеры", "300×500×200", "300×500×200 мм", "мм"),
            proposed("Напряжение питания", "230", "230 В AC", "В"),
            proposed("С козырьком", "да", "с козырьком"),
            proposed("С дверью", "да", "с козырьком"),
        ],
    )
    assert len(errors) == 3
    assert [f["name"] for f in props] == ["Размеры", "Напряжение питания", "С козырьком"]
    line = query("Шкаф 300×500×200 мм (Ш×В×Г)")
    valid, errors = grounded(
        line,
        [
            proposed("Высота", "300", line["name"], "мм"),
            proposed("Высота", "500", line["name"], "мм"),
        ],
    )
    assert len(errors) == 1 and valid[0]["value"] == "500"


def test_unknown_literal_and_fabricated_values():
    row = query("Обтекатель, фактура чешуйчатая, нахлёст ≤12 мм, ход 5–9 мм")
    props, errors = grounded(
        row,
        [
            proposed("Фактура оболочки", "чешуйчатая", "фактура чешуйчатая"),
            proposed("Нахлёст", "12", "нахлёст ≤12 мм", "мм"),
            proposed("Ход", "5–9", "ход 5–9 мм", "мм"),
            proposed("Нахлёст", "2", "2 мм", "мм"),
            proposed("Нахлёст", "13", "нахлёст ≤12 мм", "мм"),
            proposed("Нахлёст", "12", "нахлёст ≤12 мм", "м"),
            proposed("Цвет", "синий", "синий"),
            proposed("ГОСТ", "12", "нахлёст ≤12 мм"),
        ],
    )
    assert len(errors) == 5
    assert [f["operator"] for f in props] == ["=", "<=", "range"]
    features = prepare(row, props)
    custom = next(f for f in features["characteristics"] if f["name"] == "Фактура оболочки")
    assert (
        custom["value"] == "чешуйчатая" and custom["limitation"] and custom["usage"] == ["search"]
    )
    assert custom["value"] in search_plans(row, features)[""][1]["hints"]
    assert custom["name"] in query_text(row, features)


def test_roles_are_independent_of_value_and_label():
    row = query("Толщина рамы ≥2 мм, высота рамы ≥2 мм")
    props, errors = grounded(
        row,
        [
            proposed("Толщина рамы", "≥2", "Толщина рамы ≥2 мм", "мм"),
            proposed("Высота рамы", "2", "высота рамы ≥2 мм", "мм"),
        ],
    )
    assert not errors
    facts = [f for f in prepare(row, props)["characteristics"] if f["name"] == "Рама"]
    assert [(f["role"], f["display_value"]) for f in facts] == [
        ("толщина", "≥2 мм"),
        ("высота", "≥2 мм"),
    ]
    assert all(f["operator"] == ">=" and f["unit"] == "мм" and f["value"] == "2" for f in facts)


@pytest.mark.parametrize("size", ["600", "750"])
def test_scoped_requirements_and_axis_order(size):
    row = query(
        f"Шкаф НКУ, ≥600×{size}×600 мм (Г×В×Ш), сталь ≥1,5 мм (рама ≥2 мм), нижнее кабельное окно"
    )
    feature = prepare(row, [])
    facts = feature["characteristics"]
    axes = [f for f in facts if f["role"].startswith("ось ")]
    assert [f["name"] for f in axes] == ["Глубина", "Высота", "Ширина"]
    assert [f["value"] for f in axes] == ["600", size, "600"]
    assert all(f["operator"] == ">=" and f["usage"] == ["search", "comparison"] for f in axes)
    assert not {"Количество жил", "Сечение жилы кабеля", "Стандарт"} & {f["name"] for f in facts}
    assert f"Высота ≥{size} мм" in query_text(row, feature)
    height = next(f for f in feature["requirements"] if f["role"] == "ось в")
    assert height["value"] == size
    assert compare_facts([height], [fact("ось в", "620", "620", "мм")])[0]["result"] == (
        "satisfied" if size == "600" else "conflict"
    )
    frame = next(f for f in facts if f["name"] == "Рама")
    assert frame["original_name"] == "Толщина рамы" and frame["evidence"] == "рама ≥2 мм"
    req = next(f for f in feature["requirements"] if f.get("scope") == "рама")
    offered = [
        dict(fact("толщина", "3", "3", "мм"), scope="сталь"),
        fact("материал рамы", "сталь", "сталь"),
    ]
    assert compare_facts([req], offered)[0]["result"] == "unknown"


async def test_unique_input_reuse_search_and_snapshot(tmp_path, settings):
    docs = SpecificationDocuments(Storage(tmp_path), settings)
    ident = uuid4()
    source = dict(
        Caption="Колпак с отделкой муар",
        Quantity=1,
        Units="шт",
        Brand="Маяк",
        Article="К-11",
        Note="петля слева",
    )
    other = dict(source, Caption="Колпак с отделкой сатин")
    data = [source, dict(source, Quantity=3), other, dict(source, Note="петля справа")]
    await docs.prepare(ident, "test.json", json.dumps(dict(items=data)).encode())

    async def extract(batch):
        return dict(
            finish="stop",
            content=json.dumps(
                dict(
                    items=[
                        dict(
                            row_id=r["row_id"],
                            characteristics=[
                                proposed("Покрытие колпака", r["name"].split()[-1], r["name"])
                            ],
                        )
                        for r in batch
                    ]
                )
            ),
        )

    models = AsyncMock()
    models.extract.side_effect = extract
    models.embed.return_value = [[1]] * 3
    vectors = AsyncMock()
    vectors.current.return_value = ("current", True)
    vectors.search.return_value = [[], [], []]
    catalog = AsyncMock()
    catalog.articles.return_value = {}
    catalog.additional_candidates.return_value = {}
    catalog.commercial.return_value = ({}, {})
    config = SimpleNamespace(
        spec_embedding_batch=10, spec_vlm_batch=10, spec_top_k=12, catalog_origin=""
    )
    names = SpecificationNames(models, vectors, catalog, config)
    jobs = AsyncMock()
    service = SpecificationPricing(docs, catalog, names, vectors, jobs, config)
    job = dict(
        id=ident,
        filename="test.json",
        lease_token=uuid4(),
        parameters=dict(
            articles=True, names=True, budget=False, refresh=False, comparison_currency="RUB"
        ),
    )
    await service.execute(job)
    assert models.extract.await_count == 1
    assert [r["row_id"] for r in models.extract.await_args.args[0]] == [0, 2, 3]
    assert jobs.finish.await_args.args[1]["caption_calls"] == 1
    folder = docs.folder(ident) / str(job["lease_token"])
    shown = (await docs.facts_view(folder / "characteristics.json"))["items"]
    result = read_json(folder / "result.json")["items"]
    for display_row, item in zip(shown, result, strict=True):
        e = item["characteristic_extraction"]
        props = display_row["characteristics"]
        assert (
            props
            == e["characteristics"]
            == e["search_characteristics"]
            == e["caption"]["characteristics"]
        )
        assert {f["source"] for f in props} >= {"Article", "Brand", "Caption", "Note"}
        assert all(f["evidence"] in item[f["source"]] for f in props)
        assert e["query"]["embedding"] in models.embed.await_args.args[0]
        assert "pricing" not in display_row and "candidates" not in display_row
    assert shown[0]["characteristics"] == shown[1]["characteristics"]
    plans = catalog.additional_candidates.await_args_list[0].args[0]
    for k, value in (("0", "муар"), ("2", "сатин")):
        assert value in plans[k][1]["hints"]
        assert any(f["value"] == value for f in shown[int(k)]["characteristics"])
    assert "сатин" not in plans["0"][1]["hints"]
    await service.execute(job | {"lease_token": uuid4()})
    assert models.extract.await_count == 1 and models.embed.await_count == 1


def test_reuse_rechecks_quotes_and_never_copies_commercial_decisions():
    def previous(fact, status="extracted"):
        return {
            "0": dict(
                candidates=[{"offer_id": "old"}],
                status=status,
                attempts=[dict(finish="stop", raw=[dict(row_id=0, characteristics=[fact])])],
            )
        }

    row = dict(query("Колпак с отделкой муар"), row_id=0)
    cache = {}
    fact = proposed("Покрытие колпака", "муар", row["name"])
    reuse_extraction([row], previous(fact, status="error"), cache)
    reuse_extraction([row], previous(dict(fact, value="сатин", evidence="сатин")), cache)
    assert not cache
    reuse_extraction([row], previous(fact), cache)
    assert cache["0"]["attempts"][0]["cached"]
    assert any(v["value"] == "муар" for v in cache["0"]["characteristics"])
    assert "candidates" not in cache["0"]
