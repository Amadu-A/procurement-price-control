# app/infrastructure/database/index_delivery.py
"""Версионная доставка в активную коллекцию и в независимое поколение полной сборки."""

import asyncio
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import delete, func, select, text, tuple_, union_all, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.application.specification_name_matching import SearchUnavailable
from app.infrastructure.database.schema import index_builds, index_changes, index_journal

WRITER_LOCK = "procurement/product-index-writer"
Change = tuple[UUID, UUID]


def _pending(generation: UUID | None):
    if generation is None:
        return select(index_changes)
    return select(index_journal).where(index_journal.c.delivered_to.is_distinct_from(generation))


def _batch(limit: int, generation: UUID | None):
    if generation is None:
        q = index_changes.c
        return select(q.product_id, q.version).order_by(q.changed_at, q.product_id).limit(limit)
    # Три индексных диапазона вместо полного прохода по уже доставленным
    # строкам. Для новой сборки и отката доступны даже подтверждения старой.
    j = index_journal.c
    parts = [
        select(j.product_id, j.version, j.changed_at)
        .where(condition)
        .order_by(j.delivered_to, j.changed_at, j.product_id)
        .limit(limit)
        for condition in (
            j.delivered_to.is_(None),
            j.delivered_to < generation,
            j.delivered_to > generation,
        )
    ]
    rows = union_all(*parts).subquery().c
    return (
        select(rows.product_id, rows.version)
        .order_by(rows.changed_at, rows.product_id)
        .limit(limit)
    )


class IndexDelivery:
    engine: AsyncEngine

    @asynccontextmanager
    async def index_writer(self) -> AsyncIterator[None]:
        """Один пишущий процесс, в том числе при истечении аренды задания."""
        key = func.hashtextextended(WRITER_LOCK, 0)
        async with self.engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            try:
                acquired = await conn.scalar(select(func.pg_try_advisory_lock(key)))
            except BaseException:
                await conn.invalidate()
                raise
            if not acquired:
                raise SearchUnavailable("Уже выполняется запись товарного индекса")
            try:
                yield
            finally:
                try:
                    if not await conn.scalar(select(func.pg_advisory_unlock(key))):
                        raise SearchUnavailable("Потеряно право записи товарного индекса")
                except BaseException:
                    await conn.invalidate()
                    raise

    async def start_build(self, job_id: UUID, target: str, previous: str | None) -> dict:
        """Сохраняет ожидаемую цель до первой страницы, не меняет её при повторе."""
        async with self.engine.begin() as conn:
            if previous != target:
                await conn.execute(
                    insert(index_builds)
                    .values(
                        job_id=job_id,
                        target=target,
                        previous=previous,
                        pending=select(func.count()).select_from(index_changes).scalar_subquery(),
                    )
                    .on_conflict_do_nothing()
                )
            row = await _build(conn, job_id, target)
            if previous not in (row["previous"], target):
                raise SearchUnavailable("Во время сборки изменился активный индекс")
            if row["published_at"] and previous != target:
                raise SearchUnavailable("После публикации изменился активный индекс")
            return row

    async def changes(self, limit: int, generation: UUID | None = None) -> list[Change]:
        """Порядок по последнему изменению не даёт горячей карточке вытеснить старые."""
        async with self.engine.connect() as conn:
            return [
                (pid, version) for pid, version in await conn.execute(_batch(limit, generation))
            ]

    async def dirty(self, ids: Iterable[str | UUID], generation: UUID) -> set[str]:
        keys = [UUID(str(value)) for value in ids]
        if not keys:
            return set()
        j = index_journal.c
        stmt = select(j.product_id).where(
            j.product_id.in_(keys), j.delivered_to.is_distinct_from(generation)
        )
        async with self.engine.connect() as conn:
            return {str(value) for value in await conn.scalars(stmt)}

    async def acknowledge(self, values: Sequence[Change], generation: UUID | None = None) -> None:
        """Подтверждается только прочитанная версия и только для одной цели."""
        if not values:
            return
        j, q = index_journal.c, index_changes.c
        match = tuple_(j.product_id, j.version).in_(values)
        async with self.engine.begin() as conn:
            if generation is None:
                await conn.execute(
                    delete(index_changes).where(tuple_(q.product_id, q.version).in_(values))
                )
                await conn.execute(
                    update(index_journal)
                    .where(match, j.synced_at.is_(None))
                    .values(synced_at=func.clock_timestamp())
                )
            else:
                await conn.execute(
                    update(index_journal)
                    .where(match, j.delivered_to.is_distinct_from(generation))
                    .values(delivered_to=generation, delivered_at=func.clock_timestamp())
                )

    async def queue_status(self, generation: UUID | None = None) -> dict:
        rows = _pending(generation).subquery().c
        oldest = rows.first_changed_at
        stmt = (
            select(
                func.count().over(),
                rows.product_id,
                oldest,
                func.extract("epoch", func.clock_timestamp() - oldest),
            )
            .order_by(oldest, rows.product_id)
            .limit(1)
        )
        async with self.engine.connect() as conn:
            row = (await conn.execute(stmt)).first()
        return dict(
            pending=row[0] if row else 0,
            oldest_id=str(row[1]) if row else None,
            oldest_at=row[2].isoformat() if row else None,
            age_seconds=max(0, int(row[3])) if row else 0,
        )

    async def publish_if_complete(self, vectors, target: str, alias: str, generation: UUID) -> bool:
        """Короткая граница записи, за ней все изменения попадут в рабочую очередь."""
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SET LOCAL lock_timeout='450ms'"))
                row = await _build(conn, generation, target)
                # Блокируем только очередь. Импорт, ещё не дошедший до триггера,
                # завершится уже после публикации, а читающие запросы не ждут.
                await conn.execute(text("LOCK TABLE product_index_changes IN SHARE MODE"))
                async with asyncio.timeout(2):
                    actual = await vectors.alias_target(alias)
                    if actual != target:
                        if row["published_at"] or actual != row["previous"]:
                            raise SearchUnavailable("Перед переключением изменился активный индекс")
                        if await conn.scalar(_batch(1, generation)):
                            return False
                        await vectors.switch(alias, target, expected=row["previous"])
                    # Если процесс остановился между switch и COMMIT, фактический
                    # алиас подтверждает переключение. Обе очереди остаются целы.
                    if not row["published_at"]:
                        await conn.execute(
                            update(index_builds)
                            .where(index_builds.c.job_id == generation)
                            .values(published_at=func.clock_timestamp())
                        )
                return True
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", "") in ("55P03", "40P01"):
                return False
            raise
        except TimeoutError:
            # Следующая попытка снова начинает с чтения, не с отправки switch.
            return False


async def _build(conn: AsyncConnection, generation: UUID, target: str) -> dict:
    stmt = select(index_builds).where(index_builds.c.job_id == generation).with_for_update()
    row = (await conn.execute(stmt)).mappings().first()
    if not row or row["target"] != target:
        raise SearchUnavailable("Цель не соответствует зарегистрированной сборке индекса")
    return dict(row)
