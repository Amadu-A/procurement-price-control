# tests/test_terms.py
"""Снимок, смысловые запреты и устойчивость проверок без сети."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application.term_resolution import Resolution, evaluate, incompatible, validated
from app.domain.catalog_characteristics import compose
from app.domain.catalog_enrichment import validate_catalog_row
from app.domain.characteristics import dictionary
from app.domain.terms import Term, key
from app.infrastructure.database.term_observations import group
from app.infrastructure.term_index import TermIndex, payload


def test_canonical_before_alias_and_pending():
    d = dictionary()
    assert len(d.index.points) == 14680
    for first, second in [("Ду", "dn"), ("PN", "ру"), ("Количество полюсов", "кол-во  полюсов")]:
        assert d.find(first).id == d.find(second).id
    assert d.find("Число полюсов").id != d.find("Количество полюсов").id
    assert d.find("Ширина рамы").relation == "canonical"
    assert d.find("Толщина рамы").role == "толщина"
    assert key("ЁлКА") == key("ёлка")
    assert (
        len({key(label) for label in ("DC", "AC", "не AC", "НО", "НЗ", "A 1", "A 2", "min", "max")})
        == 9
    )


def test_unknown_from_import_and_model():
    f = dict(name="Вынос траверсы", value="215", unit="мм", evidence="Вынос траверсы 215 мм")
    row = dict(name="Блок " + f["evidence"], article="", brand="", note="")
    facts, _ = validate_catalog_row(row, [f, dict(f, value="112")])
    actual = [v for v in facts if v["name"] == f["name"]]
    assert len(actual) == 1 and actual[0]["usage"] == ["search"] and actual[0]["value"] == "215"
    src = dict(title=row["name"], offer_id="1", source_id="2", origin="file", raw=dict(param=[f]))
    patch = compose([src], {})
    meta = patch["characteristic_provenance"]
    assert meta["sources"][0]["issues"][0]["evidence"] == f["evidence"]
    assert json.loads(json.dumps(meta)) == meta
    assert compose([src], meta) is None
    assert compose([src], dict(meta, revision=-1))


@pytest.mark.parametrize(
    "a,b",
    [
        ("Рабочее давление", "Номинальное давление"),
        ("Ток утечки", "Ток нагрузки"),
        ("Толщина рамы", "Толщина стали"),
        ("Высота", "Ширина"),
        ("Диаметр", "Радиус"),
        ("Число створок", "Число дверей"),
        ("Напряжение AC", "Напряжение DC"),
        ("Канал входа", "Канал выхода"),
        ("Покрытие рамы", "Материал рамы"),
        ("Толщина рамы", "Материал рамы"),
    ],
)
def test_guards(a, b):
    assert incompatible(group(dict(name=a), "catalog"), Term("id", b))


def hit(label, score):
    d = dictionary()
    t = d.find(label)
    return dict(id=t.alias_id or t.id, payload=payload(t, d), score=score)


def test_different_ids_and_raw_margin(settings):
    row = group(dict(name="Давление узла"), "catalog")
    result = evaluate(row, [hit("PN", 0.991), hit("Ру", 0.99), hit("DN", 0.98)], settings)
    assert result["decision"] == "ask" and result["gap"] == pytest.approx(0.011)
    assert len(result["candidates"]) == 2
    assert evaluate(row, [hit("DN", 0.5)], settings)["decision"] == "no_match"
    wrong = group(dict(name="Давление узла", unit="мм"), "catalog")
    assert evaluate(wrong, [hit("PN", 0.995)], settings)["decision"] == "ambiguous"
    assert not evaluate(row, [hit("PN", 0.995), hit("DN", 0.70)], settings)["automatic"]
    with pytest.raises(ValueError):
        evaluate(row, [dict(hit("PN", 0.9), id="revoked")], settings)


def test_one_bad_field_does_not_cancel_batch():
    requests = [
        dict(row_id=i, field_id=str(i), options=[dict(id=str(i), reject=None)]) for i in range(5)
    ]
    items = [
        dict(
            row_id=i,
            field_id=str(i),
            decision="match",
            candidate_id=str(i),
            reason="Тот же параметр",
        )
        for i in range(4)
    ]
    for q in requests:
        q["options"][0]["name"] = "Поле"
    items[1]["candidate_id"] = "0"
    items[2]["field_id"] = "other"
    assert list(validated(requests, dict(content=json.dumps(dict(items=items + [items[3]]))))) == [
        "0"
    ]


async def test_exact_does_not_invoke_models(settings):
    store = AsyncMock()
    store.take.return_value = [
        group(dict(name=k), "catalog") for k in ("DN", "Ду", "PN", "Ру", "Кол-во полюсов")
    ]
    index, models = AsyncMock(), AsyncMock()
    assert await Resolution(store, index, models, settings).step()
    index.nearest.assert_not_called()
    models.resolve_terms.assert_not_called()


async def test_outage_and_separate_collection(settings):
    store = AsyncMock()
    store.take.return_value = [group(dict(name="Неизвестный термин"), "catalog")]
    index = TermIndex(SimpleNamespace(engine=None), AsyncMock(), settings)
    assert index.alias != settings.spec_index_alias
    index.nearest = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await Resolution(store, index, index.models, settings).step()
    store.complete.assert_not_called()


def test_legacy_sources_and_redirects():
    from app.infrastructure.database.term_refresh import affected

    assert affected({}, {"число полюсов"}, [{"name": "Число полюсов"}])
    assert affected({"sources": [{"additional": [{"name": "Число полюсов"}]}]}, {"число полюсов"})
    assert affected(
        {"sources": [{"bindings": [["Кол-во полюсов", "id", "a", "Количество полюсов"]]}]},
        {"кол-во полюсов"},
    )
    assert not affected({"sources": [{"issues": [{"name": "Ширина"}]}]}, {"высота"})


def test_named_requirement_uses_active_spelling():
    from app.domain.specification_inputs import prepare
    from app.domain.specification_technical import assess_technical

    d = dictionary()
    for label in ("Количество полюсов", "Кол-во полюсов"):
        row = dict(name=f"Автоматический выключатель {label}: 3", article="", brand="", note="")
        f = prepare(row, [])
        value = next(x for x in f["characteristics"] if x.get("role") == "полюса")
        assert (
            value["original_name"] == label
            and value["definition_id"] == d.find("Количество полюсов").id
        )
        assert value["usage"] == ["search", "comparison"]
        offer = dict(name="Автоматический выключатель")
        result = assess_technical(
            row,
            f["family"],
            f["requirements"],
            offer,
            [dict(name="Количество полюсов", value="2", unit="шт")],
        )
        assert result["conflicting_characteristics"]
