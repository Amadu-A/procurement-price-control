# app/application/index_rollback.py
"""Адресное восстановление товарного алиаса из отдельной копии со сверкой журнала."""

import asyncio
from uuid import UUID

from app.application.index_validation import validate_page
from app.application.specification_name_matching import SearchUnavailable


async def _replay(service, target, generation, identity, expected, *, active=False) -> int:
    catalog = service.catalog
    channel = None if active else generation
    size = service.s.spec_index_batch
    pending = (await catalog.queue_status(channel))["pending"]
    confirmed = 0
    # Допускаем фоновые изменения, но не остаёмся в бесконечном цикле,
    # когда скорость записи в каталог выше доступной скорости доставки.
    for _ in range((pending + size - 1) // size + 8):
        rows = await catalog.changes(size, channel)
        if not rows:
            return confirmed
        if await service.vectors.alias_target(service.vectors.alias) != expected:
            raise SearchUnavailable("Во время доставки изменился товарный алиас")
        await service.batch(
            target,
            [str(pid) for pid, _ in rows],
            identity["size"],
            identity=identity,
            confirm=True,
        )
        await catalog.acknowledge(rows, generation)
        if active:
            await catalog.acknowledge(rows)
        confirmed += len(rows)
    raise SearchUnavailable("Остаются изменения каталога. Продолжите с тем же UUID восстановления")


async def _audit(service, target, generation, identity) -> int:
    cursor, checked = None, 0
    while True:
        cursor, count = await validate_page(
            service.catalog,
            service.vectors,
            target,
            generation,
            identity["size"],
            cursor,
            service.s.spec_index_batch,
        )
        checked += count
        if cursor is None:
            return checked


async def rollback(
    service, generation: UUID, expected_active: str, *, publish: bool = False
) -> dict:
    """Сначала проверить восстановленную коллекцию, публиковать только по явной команде."""
    vectors, catalog = service.vectors, service.catalog
    alias = vectors.alias
    target = f"{alias}_restore_{generation.hex}"
    if (
        not expected_active.startswith(alias + "_")
        or expected_active.startswith(alias + "_sample")
        or expected_active == target
    ):
        raise SearchUnavailable("Недопустимая исходная цель товарного алиаса")
    async with catalog.index_writer():
        if await service.jobs.latest_index(active=True):
            raise SearchUnavailable("Задание индексации уже зарегистрировано")
        actual = await vectors.alias_target(alias)
        if actual not in (expected_active, target) or (actual == target and not publish):
            raise SearchUnavailable("Не подтверждена исходная цель товарного алиаса")
        identity = await service.models.identity()
        if actual == expected_active:
            await vectors.verify_detached(target, identity, expected_active=actual)
        else:
            await vectors.verify(target, identity)
        state = await catalog.start_build(generation, target, actual)
        if state["previous"] != expected_active:
            raise SearchUnavailable("Изменилась исходная цель зарегистрированного восстановления")
        result = dict(generation=str(generation), target=target, previous=expected_active)
        if actual != target:
            result["replayed"] = await _replay(service, target, generation, identity, actual)
            result["verified"] = await _audit(service, target, generation, identity)
            identity = await service.models.identity()
            await vectors.verify_detached(target, identity, expected_active=actual)
            await _replay(service, target, generation, identity, actual)
            result["checked_points"] = await service.control(target, identity)
            if not publish:
                return dict(result, published=False)
        # При потере ответа после switch фактический алиас уже указывает
        # на target. В этом случае барьер только фиксирует исход в PostgreSQL.
        for _ in range(3):
            current = await vectors.alias_target(alias)
            if current not in (actual, target):
                raise SearchUnavailable("Во время отката изменился товарный алиас")
            if current == expected_active:
                await _replay(service, target, generation, identity, expected_active)
            if await catalog.publish_if_complete(vectors, target, alias, generation):
                break
            await asyncio.sleep(0.25)
        else:
            raise SearchUnavailable(
                "Не подтверждена публикация. Проверьте алиас и повторите с тем же UUID"
            )
        if await vectors.alias_target(alias) != target:
            raise SearchUnavailable("Не подтверждён восстановленный товарный алиас")
        identity = await service.models.identity()
        await vectors.verify(target, identity)
        result["post"] = await _audit(service, target, generation, identity)
        await _replay(service, target, generation, identity, target)
        result["synced"] = await _replay(service, target, generation, identity, target, active=True)
        result["indexed"] = await service.control(target, identity)
        return dict(result, published=True)
