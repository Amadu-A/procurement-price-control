# tests/test_cnp_retail_characteristics.py
"""Подтверждённые характеристики CNP и переключение изданий каталога."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, update

from app.domain.catalog_characteristics import compose, snapshot_values
from app.domain.cnp import RETAIL, SPARES
from app.infrastructure.database.characteristics import refresh_file_changes, refresh_products
from app.infrastructure.database.schema import (
    jobs,
    observations,
    price_lists,
    products,
    sources,
    suppliers,
)
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db


def _raw(value):
    return {
        "cnp": True,
        "param": [
            {"name": "Материал корпуса", "value": "чугун"},
            {"name": "Диаметр рабочего колеса по схеме CNP", "value": value, "unit": "мм"},
            {"name": "Цена", "value": "415", "unit": "USD"},
        ],
        "source_terms": {"page": 8, "sheet": "Насосы", "cell": "B20"},
        "quote": {"row": 20},
        "param_sources": {"Материал корпуса": "Насосы!20"},
        "series_limits": [{"name": "Максимальная мощность", "value": "200", "unit": "кВт"}],
    }


def _facts(fields):
    return {f["name"]: f["value"] for f in fields}


def test_unknown_cnp_field_is_searchable_with_evidence_without_a_global_alias():
    raw = _raw("160")
    field = raw["param"][1]
    cnp = dict(
        origin="file",
        source_id="cnp",
        offer_id="1",
        observed_at="2027-01-04",
        raw=raw,
        supplement=True,
    )
    only = compose([cnp], {})
    assert _facts(only["characteristics"]) == {"Материал корпуса": "чугун", field["name"]: "160"}
    [issue] = only["characteristic_provenance"]["sources"][0]["issues"]
    assert issue["name"] == field["name"] and issue["unit"] == "мм"
    assert issue["usage"] == ["search"]
    assert compose([cnp], only["characteristic_provenance"]) is None
    old = dict(
        origin="file",
        source_id="other",
        offer_id="2",
        observed_at="2026-10-01",
        raw={"param": [{"name": "Материал корпуса", "value": "сталь"}, field]},
    )
    assert field["name"] not in _facts(compose([old], {})["characteristics"])
    mixed = compose([old, cnp], {})
    assert _facts(mixed["characteristics"]) == {"Материал корпуса": "сталь", field["name"]: "160"}
    assert "Материал корпуса" in mixed["characteristic_provenance"]["current_conflicts"]
    source = mixed["characteristic_provenance"]["sources"][0]
    assert _facts(snapshot_values(mixed["characteristics"], source))["Материал корпуса"] == "чугун"
    changed = compose([old, dict(cnp, raw=_raw("180"))], mixed["characteristic_provenance"])
    assert _facts(changed["characteristics"])[field["name"]] == "180"


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная база")
@pytest.mark.parametrize("code", [RETAIL, SPARES])
async def test_initial_and_next_cnp_file_use_identical_projection(db, code):
    c, conn = db
    seller = await _add(conn, suppliers, slug=uuid4().hex, name="Стенд CNP")
    series = await _series(conn, seller, code)
    _, source, first = series
    await conn.execute(
        update(sources)
        .where(sources.c.id == source)
        .values(adapter="cnp", config={"parser": "cnp", "structured_only": True})
    )
    pid = await _add(conn, products, name="Тестовый насос", identity_key=uuid4().hex, attributes={})
    oid = UUID(await _offer(conn, series, pid, 415))
    await conn.execute(
        update(observations)
        .where(observations.c.offer_id == oid)
        .values(original_payload=_raw("160"))
    )

    async def verify(value):
        card = (await c.spec_catalog.cards([pid], structured=True))[str(pid)]
        assert bool(card["offer_facts"][0].get("cnp_retail")) == (code == RETAIL)
        state = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
        assert _facts(state["characteristics"]) == {
            "Материал корпуса": "чугун",
            "Диаметр рабочего колеса по схеме CNP": value,
        }
        [entry] = state["characteristic_provenance"]["sources"]
        assert entry["variant_source"]["row"] == 20
        assert entry["variant_source"]["param_sources"] == _raw(value)["param_sources"]
        assert entry["issues"][0]["usage"] == ["search"]

    await refresh_file_changes(conn, first, None)
    await verify("160")
    await conn.execute(
        update(price_lists).where(price_lists.c.id == first).values(is_current=False)
    )
    job = await _add(conn, jobs, source_id=source, kind="upload", status="succeeded", actor="test")
    second = await _add(
        conn,
        price_lists,
        source_id=source,
        job_id=job,
        sha256="b" * 64,
        filename="next.xlsx",
        size=1,
        origin="manual",
        received_at=func.now(),
        is_current=True,
        parser_version="test",
        summary={},
    )
    previous = (
        (await conn.execute(select(observations).where(observations.c.offer_id == oid)))
        .mappings()
        .one()
    )
    await conn.execute(
        insert(observations).values(
            source_id=source,
            price_list_id=second,
            offer_id=oid,
            offer_version_id=previous["offer_version_id"],
            source_item_key=previous["source_item_key"],
            original_payload=_raw("180"),
            is_primary=True,
        )
    )
    await refresh_file_changes(conn, second, first)
    await verify("180")
    assert (await refresh_products(conn, [pid]))["updated"] == 0
