# tests/test_term_registry.py
"""Настоящая PostgreSQL. Миграция, публикация ревизии, дедупликация и отмена."""

import asyncio
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.domain.catalog_characteristics import compose
from app.domain.catalog_enrichment import validate_catalog_row
from app.domain.specification_grounding import grounded
from app.domain.specification_inputs import prepare
from app.domain.term_seed import RESOURCE
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.term_edits import browse, decide
from app.infrastructure.database.term_observations import record
from app.infrastructure.database.term_refresh import advance, cohort, resume, schedule
from app.infrastructure.database.term_registry import Registry
from app.main import create_app
from app.presentation.term_api import Change

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна procurement_quality"
)


async def test_registry(settings, tmp_path):
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
    if test_db := os.getenv("PPC_TEST_POSTGRES_DB"):
        assert test_db.startswith("procurement_quality_")
        settings.postgres_db = test_db
    c = create_app(settings).state.container
    engine = c.engine
    r = c.terms
    try:
        preview = await r.import_file()
        await r.initialize()
        assert preview["conflicts"] == 0 and (await r.import_file(False))["aliases"] == 0
        data = await r.pin()
        assert len(data.index.points) == 14680
        assert (await browse(engine, "review", "", "alias", 0))["rows"]
        links = await browse(engine, "definitions", "Количество полюсов", "", 0)
        assert any(p["name"] == "Количество полюсов" for p in links["duplicates"])
        code = data.find("Цвет корпуса").id
        label = "Расцветка шкафа"
        alias = dict(action="bind", name=label, target=code, area="шкаф")

        async def change(**args):
            return await decide(
                engine, Change(revision=(await r.pin()).revision, **args), "operator"
            )

        assert (await change(**alias, preview=True))["count"] == 1
        index = c.term_index
        index.models = AsyncMock()
        index.models.identity.return_value = dict(size=3, model="test", probe=[1])
        index.models.embed.side_effect = lambda texts: [[1, 0, 0] for _ in texts]
        for op in ("check", "verify", "switch", "upsert", "remove", "call"):
            setattr(index, op, AsyncMock())
        original = index.alias + "_previous"
        current = index.alias + "_current"
        await index.save(collection=current, previous=original, indexed=data.revision)
        index.call.return_value = dict(config=dict(metadata=dict(revision=data.revision)))
        assert (await index.sync("rollback"))["collection"] == original
        index.switch.assert_awaited_once_with(index.alias, original)
        command = Change(revision=data.revision, **alias)
        concurrent = await asyncio.gather(
            *(decide(engine, command, "operator") for _ in range(2)), return_exceptions=True
        )
        for error in concurrent:
            if isinstance(error, Exception) and not isinstance(error, Conflict):
                raise error
        assert sum(isinstance(e, Conflict) for e in concurrent) == 1
        fresh = await Registry(engine).pin()
        assert not data.find(label, area="шкаф")
        link = fresh.find(label, area="шкаф")
        assert (
            link.id == code
            and not fresh.find(label, area="лампа")
            and not fresh.find(label, area="провод")
        )
        with pytest.raises(ValueError):
            await index.sync("rollback")
        assert (await index.sync())["uploaded"] == 1
        assert index.upsert.await_args.args[1][0]["id"] == link.alias_id
        row = dict(name="Шкаф. Расцветка шкафа: синяя", note="", brand="", article="", row_id=1)
        proposal = dict(name=label, value="синяя", unit=None, evidence="Расцветка шкафа: синяя")
        assert any(
            f.get("definition_id") == code
            for f in prepare(row, grounded(row, [proposal])[0])["characteristics"]
        )
        facts, _ = validate_catalog_row(row, [proposal])
        assert any(f.get("definition_id") == code for f in facts)
        src = dict(
            title=row["name"],
            offer_id="1",
            source_id="2",
            origin="file",
            raw=dict(param=[proposal]),
        )
        result = compose([src], {})
        assert result["characteristic_provenance"]["sources"][0]["bindings"][0][1] == code
        await change(action="disable", id=link.alias_id)
        assert not (await index.sync())["uploaded"]
        index.remove.assert_awaited_once_with(original, [link.alias_id])
        assert not (await r.pin()).find(label, area="шкаф")
        assert not (await r.import_file(False))["aliases"]
        old = data.find("Число полюсов").id
        main = data.find("Количество полюсов").id
        res = await change(action="merge", id=old, target=main)
        assert (await r.pin()).find("Число полюсов").id == main
        await change(action="undo", undo_of=res["revision"])
        assert (await r.pin()).find("Число полюсов").id == old
        events = [
            ("file", "42", dict(name=label, value="синяя", resolution="original", area="шкаф"))
        ]
        async with engine.begin() as conn:
            await record(conn, events)
            refs = await record(conn, events)
            assert (
                await conn.scalar(
                    text("SELECT hits FROM characteristic_observations WHERE id=:id"),
                    dict(id=next(iter(refs))),
                )
                == 1
            )
        batch = await c.resolve_terms.store.take(10)
        await c.resolve_terms.store.complete(
            batch, [dict(decision="no_match", reason="Нет близкого имени") for _ in batch]
        )
        assert (await browse(engine, "review", label, "definition", 0))["rows"]
        assert not await c.resolve_terms.store.take(10)
        await schedule(engine, dict(source=uuid4(), batch=4), True)
        await advance(engine)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE characteristic_refresh SET state='completed' WHERE state IN ('queued','running')"
                )
            )
        sample = await schedule(engine, dict(sample=True, batch=10), True)
        async with engine.begin() as conn:
            assert len(await cohort(conn)) == sample["size"]
            await conn.execute(
                text("UPDATE characteristic_refresh SET state='failed' WHERE id=:id"),
                dict(id=sample["job"]),
            )
        assert (await resume(engine, sample["job"]))["state"] == "queued"
        assert await advance(engine)
        assert not (await r.status())["refresh"].get("failed")
        assert (await r.export())["registry"]["history"]
        # Для добавления термина под один профиль нужна только дельта индекса.
        source = uuid4()
        data = json.loads(RESOURCE.read_text("utf-8"))
        data["characteristics"].append(
            dict(
                name="Диаметр контрольной оправки",
                aliases=[],
                value_type="number",
                units=["мм"],
                canonical_unit="мм",
            )
        )
        path = tmp_path / "extended.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        result = await r.import_file(False, path, refresh_source=source)
        assert result["definitions"] == 1
        async with engine.connect() as conn:
            delta, selector = (
                await conn.execute(
                    text("""SELECT changes,selector FROM characteristic_changes
                JOIN characteristic_refresh USING(revision) WHERE revision=:r"""),
                    dict(r=result["revision"]),
                )
            ).one()
        assert selector["source"] == str(source)
        assert len(delta) == 1 and delta[0]["table"] == "definitions"
    finally:
        await engine.dispose()
