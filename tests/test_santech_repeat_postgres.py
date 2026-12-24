# tests/test_santech_repeat_postgres.py
"""Повтор всех предложений Сантехкомплекта независимо от состояния общей карточки."""

import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import null, select, update

from app.domain.catalog_enrichment import model_row
from app.domain.characteristics import dictionary
from app.domain.santech_facts import (
    SUPPLIER_PROMPT_VERSION,
    SUPPLIER_VALIDATION_VERSION,
    validate_supplier_row,
)
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.santech_repeat import Store, check_stamps, publish_page, undo_page
from app.infrastructure.database.schema import (
    jobs,
    observations,
    offers,
    products,
    sources,
    suppliers,
)
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching import CODE, SELLER

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def _fixture(conn):
    """Два предложения на общей карточке, один продавец вне области и снятая позиция."""
    seller = await conn.scalar(select(suppliers.c.id).where(suppliers.c.slug == "santech"))
    if seller is None:
        seller = await _add(conn, suppliers, slug="santech", name="Сантехкомплект")
    series = await _series(conn, seller, uuid4().hex)
    await conn.execute(
        update(sources)
        .where(sources.c.id == series[1])
        .values(adapter="santech", config={"structured_only": True})
    )
    factory = await _series(conn, await _add(conn, suppliers, slug=uuid4().hex, name="Завод"))
    await conn.execute(
        update(sources).where(sources.c.id == factory[1]).values(config={"parser": "rosma_xls"})
    )
    foreign = await _series(
        conn, await _add(conn, suppliers, slug=uuid4().hex, name="Другой поставщик")
    )
    await conn.execute(update(sources).where(sources.c.id == foreign[1]).values(adapter="santech"))
    product = await _add(
        conn,
        products,
        name="Техническое имя другого поставщика",
        identity_key=uuid4().hex,
        attributes={"characteristic_provenance": {"authoritative": True}},
    )
    oid = UUID(await _offer(conn, factory, product, 740))
    await conn.execute(update(offers).where(offers.c.id == oid).values(sku=CODE))
    await _offer(conn, foreign, product, 730)
    await _offer(conn, series, product, 760, active=False)
    first, second = (
        UUID(await _offer(conn, series, product, 750)),
        UUID(await _offer(conn, series, product, 800)),
    )
    await conn.execute(
        update(offers)
        .where(offers.c.id == first)
        .values(
            original_name=SELLER["name"],
            original_brand="РОСМА",
            ens_number="3805-00112",
            jde_number="011-0753",
            characteristic_extraction=dict(hash="old", facts=[], issues=[], incomplete=False),
        )
    )
    await conn.execute(
        update(offers)
        .where(offers.c.id == second)
        .values(
            original_name="Клапан Ду15 PN25",
            original_brand="Завод Б",
            supplier_article="XX-02",
            characteristic_extraction=dict(hash="stale", stale=True, incomplete=True),
        )
    )
    await conn.execute(
        update(observations)
        .where(observations.c.offer_id == second)
        .values(
            original_payload={
                "param": [
                    {"name": "Материал", "value": "латунь"},
                    {"name": "Цена", "value": "800"},
                ],
                "description": "С резьбой",
                "_identity": {"technical_characteristics": "Чугунный корпус"},
            }
        )
    )
    return product, first, second


def _result(row):
    """Структура выходного документа после разбора и проверки модели."""
    d = dictionary()
    facts, issues = validate_supplier_row(model_row(0, row["fields"]), [])
    return dict(
        offer_id=str(row["offer_id"]),
        source_id=str(row["source_id"]),
        supplier_id=str(row["supplier_id"]),
        hash=row["hash"],
        input=row["fields"],
        extracted_at=datetime.now(UTC).isoformat(),
        prompt_version=SUPPLIER_PROMPT_VERSION,
        validation_version=SUPPLIER_VALIDATION_VERSION,
        model="shared-vlm",
        dictionary_version=d.version,
        dictionary_revision=d.revision,
        facts=facts,
        issues=issues,
        incomplete=False,
    )


async def _state(conn, product):
    """Сверяет стоимость по неизменной ссылке, обе локальные колонки и извлечение."""
    return {
        row.id: dict(row)
        for row in (
            await conn.execute(
                select(
                    offers.c.id,
                    offers.c.supplier_article,
                    offers.c.ens_number,
                    offers.c.jde_number,
                    offers.c.current_version_id,
                    offers.c.characteristic_extraction,
                ).where(offers.c.product_id == product)
            )
        ).mappings()
    }


async def test_final_stamps_detect_earlier_page_edits_and_scope_changes(db):
    """Изменение наблюдения, версии источника, новый или пропавший UUID запрещают слияние."""
    container, conn = db
    pid, first, second = await _fixture(conn)
    store = Store(container.engine, page_size=1)
    stamps = {r["offer_id"]: r["stamp"] async for page in store.pages() for r in page}
    await catalog_lock(conn)
    await check_stamps(conn, stamps)
    source = await conn.scalar(select(offers.c.source_id).where(offers.c.id == first))
    for edit in (
        update(observations)
        .where(observations.c.offer_id == first)
        .values(original_payload={"description": "Новая редакция"}),
        update(sources).where(sources.c.id == source).values(revision=sources.c.revision + 1),
        update(offers).where(offers.c.id == first).values(is_available_in_source=False),
        update(offers)
        .where(offers.c.product_id == pid, offers.c.source_id == source)
        .where(offers.c.is_available_in_source.is_(False))
        .values(is_available_in_source=True),
        update(offers).where(offers.c.id == second).values(characteristic_extraction=None),
    ):
        async with conn.begin_nested() as tx:
            assert (await conn.execute(edit)).rowcount == 1
            with pytest.raises(Conflict, match="изменился во время сверки"):
                await check_stamps(conn, stamps)
            await tx.rollback()
        await check_stamps(conn, stamps)


async def test_supplier_pages_scope_recheck_and_undo(db, tmp_path):
    """Изоляция, проверка версии, отказ по изменённому входу, повтор и адресный откат."""
    container, conn = db
    pid, first, second = await _fixture(conn)
    store = Store(container.engine, page_size=1)
    records = []
    async for page in store.pages():
        assert len(page) == 1
        if page[0]["product_id"] == pid:
            records.extend(page)
    assert len(records) == 2
    inputs = {r["offer_id"]: r for r in records}
    assert inputs.keys() == {first, second}
    assert inputs[first]["fields"]["article"] is None
    assert inputs[first]["fields"]["catalog_name"] == SELLER["name"]
    assert inputs[second]["fields"]["description"] == "Чугунный корпус"
    assert inputs[second]["fields"]["structured"] == [("Материал", "латунь", "")]
    path = tmp_path / "page.json"
    old = await _state(conn, pid)
    answers = {k: json.loads(json.dumps(_result(v))) for k, v in inputs.items()}
    for mutation in (
        dict(hash="other"),
        dict(offer_id=str(second)),
        dict(validation_version=-1),
        dict(dictionary_revision=-1),
        dict(incomplete=True),
        dict(input=inputs[second]["fields"]),
    ):
        with pytest.raises(Conflict):
            await publish_page(
                conn, records, {**answers, first: {**answers[first], **mutation}}, path
            )
    assert not path.exists()
    async with conn.begin_nested() as tx:
        await conn.execute(
            update(offers).where(offers.c.id == second).values(original_name="Другая строка")
        )
        with pytest.raises(Conflict):
            await publish_page(conn, records, answers, path)
        assert not path.exists()
        await tx.rollback()
    assert await publish_page(conn, records, answers, path) == {pid}
    assert path.is_file()
    assert await publish_page(conn, records, answers, path) == set()
    now = await _state(conn, pid)
    assert now[first]["supplier_article"] == old[first]["supplier_article"]
    assert now[second]["characteristic_extraction"] == answers[second]
    for oid in now:
        if oid in answers:
            for k in ("current_version_id", "ens_number", "jde_number"):
                assert now[oid][k] == old[oid][k]
        else:
            assert now[oid] == old[oid]
    async with conn.begin_nested() as tx:
        await conn.execute(
            update(offers).where(offers.c.id == first).values(characteristic_extraction=None)
        )
        with pytest.raises(Conflict):
            await undo_page(conn, path)
        await tx.rollback()
    assert await undo_page(conn, path) == {pid}
    assert await _state(conn, pid) == old
    assert await undo_page(conn, path) == set()


@pytest.mark.parametrize("kind", ["spec_pricing", "catalog_enrich"])
async def test_busy_yields_to_worker(db, kind):
    """Проверка очереди не захватывает чужое задание."""
    container, conn = db
    store = Store(container.engine)
    ident = await _add(conn, jobs, kind=kind, status="queued", actor="test")
    assert await store.busy()
    assert await conn.scalar(select(jobs.c.status).where(jobs.c.id == ident)) == "queued"


async def test_auto_worker_restarts_with_second_offer_and_own_title(db):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.catalog_enrichment import CatalogEnrichment
    from app.domain.santech_facts import SUPPLIER_PROMPT_VERSION
    from app.infrastructure.database.enrichment_jobs import EnrichmentJobs, schedule
    from tests.test_santech_repeat import entry, response

    container, conn = db
    pid, first, second = await _fixture(conn)
    src = await conn.scalar(select(offers.c.source_id).where(offers.c.id == first))
    await conn.execute(update(sources).where(sources.c.id == src).values(config={}))
    await conn.execute(
        update(offers)
        .where(offers.c.id.in_([first, second]))
        .values(characteristic_extraction=null())
    )
    # В общей тестовой БД могли остаться пакеты других фикстур. Изоляция действует
    # только до отката внешней транзакции данного теста.
    await conn.execute(
        update(jobs)
        .where(
            jobs.c.kind.in_(["catalog_enrich", "spec_pricing"]),
            jobs.c.status.in_(["queued", "running", "paused"]),
        )
        .values(status="succeeded")
    )
    await schedule(conn, [pid], True)
    baseline = await _state(conn, pid)
    config = SimpleNamespace(
        catalog_vlm_batch=100, catalog_vlm_timeout=60, spec_vlm_model="test", catalog_vlm_interval=0
    )
    model = AsyncMock()
    model.extract_catalog.return_value = response(entry(0))
    active = dict(
        (
            await conn.execute(
                select(offers.c.id, offers.c.original_name).where(
                    offers.c.product_id == pid, offers.c.is_available_in_source
                )
            )
        ).all()
    )
    assert first in active and second in active
    for _ in range(len(active)):
        worker = CatalogEnrichment(EnrichmentJobs(container.engine, config), model, config)
        assert await worker.step()
    actual = await _state(conn, pid)
    assert {
        call.args[0][0]["catalog_name"] for call in model.extract_catalog.await_args_list
    } == set(active.values())
    for k, data in actual.items():
        if k not in active:
            assert data == baseline[k]
            continue
        doc = data["characteristic_extraction"]
        assert doc["offer_id"] == str(k) and doc["prompt_version"] == SUPPLIER_PROMPT_VERSION
        assert doc["input"]["catalog_name"] == doc["input"]["name"]
