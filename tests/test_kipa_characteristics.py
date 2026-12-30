# tests/test_kipa_characteristics.py
"""Собственные факты КИПА, доказательства из книги и граница фонового обогащения."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from app.domain.catalog_characteristics import compose, raw_parameters, snapshot_values
from app.infrastructure.database.characteristics import refresh_file_changes, refresh_products
from app.infrastructure.database.enrichment_inputs import inputs
from app.infrastructure.database.schema import observations, products, sources, suppliers
from app.infrastructure.sources.kipa import KipaParser
from tests.kipa_books import kipa_book
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db


@pytest.fixture
def rows(tmp_path, settings):
    path = tmp_path / "pumps.xlsx"
    path.write_bytes(kipa_book())
    return KipaParser(settings).parse_configured(path, {}, lambda *_: None).rows


def _observation(row):
    return dict(
        raw=row["raw"],
        title=row["values"]["name"],
        source_id="kipa_equipment",
        offer_id=row["source_key"],
        origin="file",
        observed_at="2026-12-29",
        supplement=True,
    )


def test_kipa_each_parameter_once(rows):
    for row in rows:
        observation = _observation(row)
        labels = [p["name"] for p in row["raw"]["param"]]
        assert [n for n, _, _ in raw_parameters(row["raw"])] == labels
        assert set(labels) == row["raw"]["param_sources"].keys()
        card = compose([observation], {})
        meta = card["characteristic_provenance"]
        [origin] = meta["sources"]
        assert not origin["issues"]
        assert len(origin["bindings"]) == len(labels) == len(set(labels))
        assert {p["name"] for p in card["characteristics"]} == set(labels)
        assert compose([observation], meta) is None


def test_kipa_keeps_own_values_on_shared_card(rows):
    current = _observation(rows[-1])
    other = dict(
        source_id="other",
        offer_id="previous",
        origin="file",
        observed_at="2026-12-15",
        raw={"param": [{"name": "Частота вращения", "value": "1480", "unit": "об/мин"}]},
    )
    mixed = compose([other, current], {})
    meta = mixed["characteristic_provenance"]
    assert meta["reference_group"] == ["other", "previous"]
    assert meta["current_conflicts"] == ["Частота вращения"]
    saved = snapshot_values(mixed["characteristics"], meta["sources"][0])
    assert {p["name"]: p["value"] for p in saved}["Частота вращения"] == "2900"
    assert {p["name"]: p["value"] for p in mixed["characteristics"]}["Частота вращения"] == "1480"


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная база")
async def test_kipa_sources_and_vlm_isolation(db, rows):
    _, conn = db
    seller = await _add(conn, suppliers, slug=uuid4().hex, name="Стенд КИПА")
    series = await _series(conn, seller, "kipa_equipment")
    _, source, book = series
    await conn.execute(
        update(sources)
        .where(sources.c.id == source)
        .values(config={"parser": "kipa_xlsx", "structured_only": True})
    )
    pid = await _add(conn, products, name="Насос", identity_key=uuid4().hex, attributes={})
    oid = UUID(await _offer(conn, series, pid, 100))
    raw = rows[0]["raw"]
    await conn.execute(
        update(observations).where(observations.c.offer_id == oid).values(original_payload=raw)
    )
    await refresh_file_changes(conn, book, None)
    card = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
    [entry] = card["characteristic_provenance"]["sources"]
    assert entry["variant_source"] == {
        "code": "CNK",
        "sheet": "ЦНК",
        "row": 6,
        "cell": "H6",
        "param_sources": raw["param_sources"],
    }
    assert len(entry["bindings"]) == len(card["characteristics"]) == len(raw["param"])
    assert (await refresh_products(conn, [pid]))["updated"] == 0
    assert await inputs(conn, [pid]) == {}
    other = await _series(conn, seller, "kipa_grandfar_pumps")
    await conn.execute(
        update(sources)
        .where(sources.c.id == other[1])
        .values(config={"parser": "grandfar_xlsx", "structured_only": True})
    )
    grandfar_id = UUID(await _offer(conn, other, pid, 115))
    eligible = await inputs(conn, [pid], selective_only=True, all_offers=True)
    assert set(eligible) == {grandfar_id}
