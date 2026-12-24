# tests/test_catalog_unified.py
"""Собственные доказательства и единый контракт в смешанной очереди."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from app.application.catalog_enrichment import CatalogEnrichment
from app.domain import catalog_characteristics_extractor as u
from app.domain.catalog_characteristics import raw_parameters
from app.domain.catalog_enrichment import merge_text_sources
from app.infrastructure.database import catalog_review as review
from app.infrastructure.database.enrichment_inputs import build_item, inputs
from app.infrastructure.database.enrichment_jobs import EnrichmentJobs
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import jobs, offers
from app.infrastructure.specification_search import SharedModels
from tests.test_fiztech_postgres import db as db
from tests.test_santech_repeat_postgres import _fixture, _state


def item(title, params=()):
    return build_item(
        dict(
            name=title,
            article=None,
            brand=None,
            mpn=None,
            manufacturer=None,
            category="",
            raw=dict(param=list(params)),
            offer_id="offer",
            source_id="source",
            supplier_id="seller",
        )
    )


def test_commercial_labels_do_not_remove_technical_features():
    assert list(
        raw_parameters(
            {
                "param": {
                    "Наличие на складе": 10,
                    "Наличие привода": "да",
                    "Цена за штуку": 8,
                    "Цена деления": 0.5,
                }
            }
        )
    ) == [("Наличие привода", "да", ""), ("Цена деления", "0.5", "")]


def test_thread_and_preserved_model():
    src = item(r"Манометр МД02-100мм 0..40бар G1\2")
    facts, _ = u.extract(u.catalog_row(0, src["fields"]), [], src)
    assert any(
        f["name"] == "Резьба присоединения" and f["value"] == "G1/2" and f["evidence"] == r"G1\2"
        for f in facts
    )
    src = item("AX-32/4.15-B PN6")
    title = src["fields"]["name"]
    src["previous"] = dict(
        offer_id=src["offer_id"],
        input=src["fields"],
        facts=[dict(name="Модель", value=title, unit=None, origin="rule", evidence=title)],
    )
    facts, _ = u.extract(u.catalog_row(0, src["fields"]), [], src)
    assert any(f["name"] == "Модель" and f["value"] == title for f in facts)


def test_roles_and_complete_designation():
    for title, expected in [
        ("Медаль d=70 мм, вкладыш d=42 мм", ("Диаметр вкладыша", "42")),
        ("Лестница, 3 секции по 5 ступеней", ("Количество секций", "3")),
    ]:
        src = item(title)
        facts, _ = u.extract(u.catalog_row(0, src["fields"]), [], src)
        assert expected in {(f["name"], f["value"]) for f in facts}
    for title, allowed in [
        ("Привод АС-100-02", True),
        ("Привод АС-100-02В", False),
        ("Блок для АС-100-02", False),
    ]:
        prior = dict(name="Модель", value="АС-100-02", unit=None, evidence=title)
        assert u._supported_prior({"name": title}, prior) is allowed
    src = item("Коннектор (230V. 115V)")
    facts, _ = u.extract(u.catalog_row(0, src["fields"]), [], src)
    assert {
        f["value"] for f in facts if f["name"] == "Напряжение" and f["usage"] == ["search"]
    } == {"230", "115"}


def test_main_type_is_grounded_in_title_not_reconstructed_owner():
    fact = {"name": "Тип изделия", "value": "группа насосная"}
    assert u._main_type("Группа насосная правая А-02", fact)
    assert not u._main_type("Насадка для изделия (группа насосная)", fact)
    assert not u._main_type("Группа насосная-В", fact)
    assert not u._main_type("Группа насосная правая", dict(fact, name="Материал"))
    src = item("Группа насосная правая А-02")
    v = dict(fact, evidence="Группа насосная", unit=None, owner="Группа насосная А-02")
    facts, _ = u.extract(u.catalog_row(0, src["fields"]), [v], src)
    assert any(f["name"] == "Тип изделия" and f.get("usage") != ["search"] for f in facts)


def test_type_capitalization_is_not_a_technical_conflict():
    for field, a, b, expected in [
        ("Тип изделия", "Заглушка", "заглушка", []),
        ("Тип изделия", "Заглушка", "переходник", ["Тип изделия"]),
        ("Модель", "АБ-2", "аб-2", ["Модель"]),
    ]:
        base = [dict(name=field, value=a, unit=None)]
        extra = dict(facts=[dict(name=field, value=b, unit=None, origin="vlm")])
        visible, meta = merge_text_sources(base, dict(sources=[]), [extra])
        assert visible == base
        assert meta["text_conflicts"] == expected
        assert meta["text_sources"] == [extra]


def test_fields_and_units():
    raw = dict(param={"Толщина, мм": "2", "Длина": "", "НДС": "20", "Цена": 560, "DN": "32 ф/ф"})
    assert list(raw_parameters(raw)) == [
        ("Толщина", "2", "мм"),
        ("Условный проход", "32", ""),
        ("Присоединение", "ф/ф", ""),
    ]
    src = item(
        "АБС, толщина 2 мм, 1000 х 3000 мм",
        [dict(name="Цвет", value="белый"), dict(name="Тиснение", value="01")],
    )
    row = u.catalog_row(0, src["fields"])
    assert u.context(row)["supplied"] == ["Тиснение", "Цвет"]
    result = u.prepare(row, src, "test")
    assert {("Толщина", "2"), ("Размер", "1000×3000")} <= {
        (f["name"], f["value"]) for f in result["facts"]
    }


def test_unknown_diameter_and_roles():
    src = item("Анемостат D150 сосна 15DW Pine")
    facts, issues = u.extract(u.catalog_row(0, src["fields"]), [], src)
    assert any("150" in f["value"] and f.get("usage") == ["search"] for f in facts)
    assert not any(f["name"] == "Наружный диаметр" for f in facts)
    src = item("Двигатель 50 Гц")
    facts, _ = u.extract(
        u.catalog_row(0, src["fields"]),
        [dict(name="Напряжение", value="50", unit="В", evidence="50 Гц", owner="изделие")],
        src,
    )
    assert not any(f["name"] == "Напряжение" for f in facts)


def test_conflict_keeps_column_and_model_cache_is_separate():
    src = item("Лист, толщина 3 мм", [dict(name="Толщина", unit="мм", value=2)])
    row = u.catalog_row(0, src["fields"])
    data = u.validate(row, src, [], "test")
    base = [dict(name="Толщина", value="2", unit="мм")]
    merged, meta = merge_text_sources(base, dict(sources=[]), [data])
    assert base[0] in merged and "Толщина" in meta["text_conflicts"]
    old = u.source_record(src, data, "test", "then")
    src["previous"] = dict(old, validation_version=0)
    assert not u.current(src)
    assert u.prepare(row, src, "test")["mode"] == "cached"
    assert u.cached(dict(row, name="Другое изделие"), src, "test") is None


@pytest.mark.asyncio
async def test_contract_ignores_routing_and_batch_order(monkeypatch):
    chat = AsyncMock()
    monkeypatch.setattr(SharedModels, "_chat", chat)
    service = SharedModels(SimpleNamespace(catalog_vlm_max_tokens=10000, catalog_vlm_timeout=60))
    src = item("Рулон, толщина 0.4 мм, 1,3×60 м")
    row = u.catalog_row(2, src["fields"])
    foreign = dict(row, name="Фланец Ду25", row_id=4)
    for switch in ({"zenon": True}, {"santech": True}, {"supplier_id": "other"}):
        target = dict(row, **switch, catalog_name="Насос DN50")
        for group in ([target], [foreign, target], [target, foreign]):
            await service.extract_catalog(group)
            args = chat.await_args.args
            assert args[1] == u.PROMPT and args[-1] == u.SCHEMA
            assert u.context(row) in args[0]
            assert u.extract(target, [], src) == u.extract(row, [], src)
    assert (
        u.prepare(u.catalog_row(0, item("Кран латунный")["fields"]), item("Кран латунный"), "test")
        is None
    )


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная база")
@pytest.mark.asyncio
async def test_review_restart_replay_and_version_guard(db, tmp_path):
    app, conn = db
    pid, one, two = await _fixture(conn)
    await conn.execute(
        update(jobs)
        .where(jobs.c.kind.in_(["catalog_enrich", "spec_pricing"]))
        .values(status="succeeded")
    )
    settings = SimpleNamespace(catalog_vlm_batch=10, catalog_vlm_timeout=20, spec_vlm_model="test")
    store = EnrichmentJobs(app.engine, settings)
    before = await _state(conn, pid)
    jid = (await store.review([one, two]))["job_id"]
    assert (await store.review([two, one]))["job_id"] == jid
    await store.control("pause", jid)
    assert not await store.claim()
    await store.control("resume", jid)
    service = AsyncMock()
    service.extract_catalog.return_value = dict(
        content=json.dumps(dict(items=[dict(row_id=0, characteristics=[])])),
        usage={},
        finish="stop",
    )
    for _ in range(2):
        assert await CatalogEnrichment(
            EnrichmentJobs(app.engine, settings), service, settings
        ).step()
    assert not await store.claim()
    cache = await store.review_answers(jid)
    assert set(cache) == {str(one), str(two)}
    assert before == await _state(conn, pid)
    items = await inputs(conn, [pid], offer_ids=[one, two])
    rows = [
        dict(
            x["fields"],
            **review.identity(x),
            technical=x["fields"]["description"],
            ex=x["previous"],
            raw={"param": [dict(name=n, value=v, unit=u) for n, v, u in x["fields"]["structured"]]},
        )
        for x in items.values()
    ]
    plan = tmp_path / "review"
    info = review.preview(rows, plan, "test", cache, batch=1)
    assert info["pending"] == 0 and info["changed"] == 2
    assert (await review.apply(app.engine, plan, info["sha256"]))["updated"] == 2
    assert (await review.apply(app.engine, plan, info["sha256"]))["updated"] == 0
    assert (await review.apply(app.engine, plan, info["sha256"], undo=True, last=1))["updated"] == 1
    await review.apply(app.engine, plan, info["sha256"], undo=True, first=1)
    assert before == await _state(conn, pid)
    await conn.execute(
        update(offers).where(offers.c.id == one).values(original_name="Другая редакция")
    )
    with pytest.raises(Conflict, match="редакция"):
        await review.apply(app.engine, plan, info["sha256"])
