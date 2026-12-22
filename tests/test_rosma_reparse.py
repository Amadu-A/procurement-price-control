# tests/test_rosma_reparse.py
"""Закрытая PostgreSQL. Сравнение цен и адресное восстановление описаний РОСМА."""

import json
import os
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import insert, select, update

from app.infrastructure.database.imports import Publisher
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import ProductIdentityRepository
from app.infrastructure.database.rosma_reparse import rosma_reparse, rosma_rollback
from app.infrastructure.database.schema import (
    observations,
    offers,
    price_lists,
    products,
    sources,
    versions,
)
from app.infrastructure.sources.rosma import RosmaParser
from app.infrastructure.storage import digest
from tests.test_fiztech_postgres import db as db
from tests.test_rosma_book import parse
from tests.test_rosma_matching_postgres import _prices, _supplier

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL"
)


async def _seed(conn, settings):
    """Формирует сохранённый оригинал и прежний набор идентификаторов для трёх исполнений."""
    _, source_id, price = await _supplier(conn, True)
    source = dict(
        (await conn.execute(select(sources).where(sources.c.id == source_id))).mappings().one()
    )
    settings.data_dir.mkdir(exist_ok=True, parents=True)
    file = settings.data_dir / "catalog.xlsx"
    parse(settings, file)
    book = load_workbook(file)
    book.active.delete_rows(13)
    book.save(file)
    book.close()
    parsed = RosmaParser(settings).parse_configured(file, source["config"], lambda *_: None)
    await conn.execute(
        update(price_lists)
        .where(price_lists.c.id == price)
        .values(
            sha256=digest(file),
            path=file.name,
            filename=file.name,
            size=file.stat().st_size,
            price_date=parsed.price_date,
            parser_version="rosma-v1",
        )
    )
    for row in parsed.rows:
        raw, v = row["raw"], row["values"]
        v.update(
            name=raw["marking"],
            mpn=raw["marking"] if v["model"] else None,
            article=None,
            category_path=raw["source_group_path"],
        )
        raw.update(article=None, mpn=v["mpn"])
        raw.pop("source_group_rows")
    await Publisher(100, ProductIdentityRepository(conn.engine, 100)).publish(
        conn, source, parsed, price
    )
    return source_id


async def test_rosma_projection_prices_repeated_apply_and_rollback(db, settings, tmp_path):
    """Предварительный расчёт не изменяет историю, повтор не создаёт цен, откат адресный."""
    _, conn = db
    source = await _seed(conn, settings)

    async def actual():
        """Включает всю исходную строку, оставляя системную дату записи вне сравнения."""
        return (
            await conn.execute(
                select(
                    offers.c.id,
                    offers.c.product_id,
                    offers.c.current_version_id,
                    offers.c.original_name,
                    offers.c.supplier_article,
                    offers.c.mpn_raw,
                    offers.c.source_group_path,
                    products.c.name,
                    products.c.attributes,
                    products.c.normalized_mpn,
                    observations.c.original_payload,
                )
                .join_from(offers, products, products.c.id == offers.c.product_id)
                .join_from(offers, observations, observations.c.offer_id == offers.c.id)
                .where(offers.c.source_id == source)
                .order_by(offers.c.id)
            )
        ).all()

    initial = await actual()
    ids = {r.id for r in initial}
    prices = await _prices(conn, ids)
    with pytest.raises(Conflict, match="предварительная"):
        await rosma_reparse(conn, settings, tmp_path, apply=True)
    preview = await rosma_reparse(conn, settings, tmp_path)
    assert set(preview) == ids and await actual() == initial
    assert (tmp_path / "categories.csv").exists()
    assert json.loads((tmp_path / "rosma_book.json").read_text(encoding="utf-8"))["rows"] == 3
    assert await rosma_reparse(conn, settings, tmp_path, apply=True) == preview
    edited = await actual()
    assert all(r.original_name == r.name == preview[r.id]["name"] for r in edited)
    assert all(r.supplier_article == r.mpn_raw == r.original_payload["article"] for r in edited)
    assert all(r.original_payload["marking"] in r.name for r in edited)
    assert all("СТАНДАРТ" not in r.source_group_path for r in edited)
    assert await rosma_reparse(conn, settings, tmp_path, apply=True) == preview
    assert await actual() == edited and await _prices(conn, ids) == prices
    async with conn.begin_nested() as sp:
        # После канонизации меняется UUID карточки, описание уже было обновлено.
        original = dict(
            (await conn.execute(select(products).where(products.c.id == edited[0].product_id)))
            .mappings()
            .one()
        )
        other = uuid4()
        await conn.execute(
            insert(products).values(dict(original, id=other, identity_key=other.hex))
        )
        await conn.execute(
            update(offers).where(offers.c.id == edited[0].id).values(product_id=other)
        )
        assert await rosma_reparse(conn, settings, tmp_path, apply=True) == preview
        assert (await actual())[0].product_id == other
        with pytest.raises(Conflict, match="Откат"):
            await rosma_rollback(conn, tmp_path)
        await sp.rollback()
    async with conn.begin_nested() as sp:
        await conn.execute(
            update(offers).where(offers.c.id == initial[0].id).values(original_name="Иное")
        )
        with pytest.raises(Conflict, match="Откат"):
            await rosma_rollback(conn, tmp_path)
        await sp.rollback()
    assert await rosma_rollback(conn, tmp_path) == {r.product_id for r in initial}
    assert await actual() == initial and await _prices(conn, ids) == prices
    assert await rosma_rollback(conn, tmp_path) == {r.product_id for r in initial}


async def test_rosma_reparse_refuses_stale_inputs(db, settings, tmp_path):
    """Изменившаяся цена, чужой оригинал и отсутствие активного предложения блокируют запись."""
    _, conn = db
    source = await _seed(conn, settings)
    await rosma_reparse(conn, settings, tmp_path)
    vid = await conn.scalar(select(offers.c.current_version_id).where(offers.c.source_id == source))
    async with conn.begin_nested() as sp:
        await conn.execute(update(versions).where(versions.c.id == vid).values(retail_price=123456))
        with pytest.raises(Conflict, match="цена"):
            await rosma_reparse(conn, settings, tmp_path, apply=True)
        await sp.rollback()
    async with conn.begin_nested() as sp:
        await conn.execute(
            update(offers)
            .where(offers.c.current_version_id == vid)
            .values(is_available_in_source=False)
        )
        with pytest.raises(Conflict, match="Наборы ключей"):
            await rosma_reparse(conn, settings, tmp_path, apply=True)
        await sp.rollback()
    (settings.data_dir / "catalog.xlsx").write_bytes(b"not original")
    with pytest.raises(Conflict, match="контрольная сумма"):
        await rosma_reparse(conn, settings, tmp_path, apply=True)
