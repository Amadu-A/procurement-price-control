# tests/test_rosma_run.py
"""Синтетический допуск и адресный проход с откатом в изолированной PostgreSQL."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update

from app.domain.characteristics import dictionary
from app.infrastructure.database import rosma_run as run
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import offers, products, sources, suppliers
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_matching import CODE, SELLER
from tests.test_rosma_reparse import _seed

_pg = pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна изолированная БД")


@pytest.fixture
def gate(settings, tmp_path, monkeypatch):
    """Фиктивный образ. SHA рабочего сервиса и данные продавцов не используются."""
    build = tmp_path / "BUILD_SHA"
    build.write_text("a" * 40)
    monkeypatch.setattr(run, "_BUILD", build)
    monkeypatch.setenv("PPC_RUN_SHA", "a" * 40)
    app = tmp_path / "app"
    app.mkdir()
    (app / "sample.py").write_bytes(b"pass\r\n")
    monkeypatch.setattr(run, "_ROOT", app)
    return run._build()


def test_refuse_wrong_build_and_concurrent_run(tmp_path, settings, gate, monkeypatch):
    monkeypatch.setenv("PPC_RUN_SHA", "b" * 40)
    with pytest.raises(Conflict, match="BUILD_SHA"):
        run._build()
    with run._exclusive(tmp_path), pytest.raises(Conflict, match="блокиров"):
        with run._exclusive(tmp_path):
            pytest.fail("Запущен второй проход")


@_pg
async def test_complete_run_and_addressed_return(db, settings, tmp_path, gate, monkeypatch):
    """Один производитель, один продавец, подтверждённый код, собственные документы и версии."""
    c, conn = db
    await _seed(conn, settings)
    seller = await conn.scalar(select(suppliers.c.id).where(suppliers.c.slug == "santech"))
    if seller is None:
        seller = await _add(conn, suppliers, slug="santech", name="Сантехкомплект")
    series = await _series(conn, seller, uuid4().hex)
    await conn.execute(update(sources).where(sources.c.id == series[1]).values(adapter="santech"))
    pid = await _add(conn, products, name="Термометр", identity_key=uuid4().hex, attributes={})
    oid = UUID(await _offer(conn, series, pid, 751, article="УТ-00000092"))
    await conn.execute(
        update(offers)
        .where(offers.c.id == oid)
        .values(original_name=SELLER["name"].replace(CODE, "УТ-00000092"), original_brand="Росма")
    )
    await conn.execute(
        text("UPDATE characteristic_registry SET revision=:r"), {"r": dictionary().revision}
    )
    # Фикстура оставляет в очереди синтетическое задание импорта.
    await conn.execute(
        text("UPDATE processing_jobs SET status='succeeded' WHERE status IN ('queued','running')")
    )
    with pytest.raises(Conflict, match="preview"):
        await run.run(c, "apply", tmp_path)
    preview = await run.run(c, "preview", tmp_path)
    assert preview["status"]["new"] == 1, preview["refusal_reasons"]
    await conn.execute(
        update(offers).where(offers.c.id == oid).values(original_name="Новая редакция")
    )
    with pytest.raises(Conflict, match="план"):
        await run.run(c, "apply", tmp_path)
    await conn.execute(
        update(offers)
        .where(offers.c.id == oid)
        .values(original_name=SELLER["name"].replace(CODE, "УТ-00000092"))
    )
    assert (await run.run(c, "apply", tmp_path))["status"]["new"] == 1
    (tmp_path / "merge.json").unlink()
    assert (await run.run(c, "apply", tmp_path))["already_applied"]
    assert (tmp_path / "merge.json").exists()
    assert (tmp_path / "rosma_matches.csv").is_file() and (tmp_path / "conflicts.csv").is_file()
    monkeypatch.delenv("PPC_RUN_SHA")
    assert (await run.run(c, "undo", tmp_path))["links"]["state"] == "restored"
    assert (await run.run(c, "undo", tmp_path))["state"] == "no_active_merge"
    assert await conn.scalar(select(offers.c.product_id).where(offers.c.id == oid)) == pid
