# app/workers/imports.py
"""Ограниченный обработчик проекта и доставка сохранённых заданий."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.application.specification_name_matching import SearchUnavailable
from app.composition.container import Container
from app.infrastructure.database import catalog_stats, currencies
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.term_refresh import advance
from app.infrastructure.messaging import PRICING_QUEUE, QUEUE_NAME, connect, publish
from app.settings import Settings

logger = logging.getLogger(__name__)


async def process(container: Container, message, tasks=None) -> None:
    async with message.process(requeue=True):
        await container.terms.pin()
        try:
            job_id = UUID(message.body.decode("ascii"))
        except (UnicodeError, ValueError):
            logger.warning("Некорректное сообщение очереди проекта")
            return
        claimed = await container.jobs.claim(job_id)
        if claimed is None:
            return
        job, source = claimed
        if job["kind"] == "product_index":
            await run_index(container, job)
            return
        if job["kind"] == "spec_pricing":
            try:
                await container.spec_pricing.execute(job)
            except Conflict:
                # При отмене или смене аренды прежний исполнитель утрачивает право публикации.
                return
            except SearchUnavailable as error:
                if job["attempts"] < 3:
                    await asyncio.sleep(2 ** job["attempts"])
                    await container.spec_jobs.release(job, retry=True)
                else:
                    await container.import_store.finish(job, error=str(error))
            except Exception as error:
                logger.error("Задание %s прервано (%s)", job_id, type(error).__name__)
                detail = (
                    str(error)
                    if isinstance(error, (ValueError, SearchUnavailable))
                    else "Внутренняя ошибка обработки задания"
                )
                try:
                    await container.import_store.finish(job, error=detail)
                except Conflict:
                    pass
            return
        if job["parameters"].get("listing"):
            # ACK после аренды в PostgreSQL. Долгий обход не держит слот RabbitMQ.
            if tasks is None:
                await run_listing(container, job, source)
            else:
                tasks.create_task(run_listing(container, job, source))
            return
        await run_import(container, job, source)


async def run_index(container: Container, job: dict) -> None:
    """Фиксировать сбой полной сборки и синхронизации, пока аренда принадлежит нам."""
    try:
        await container.indexing.execute(job)
    except Conflict:
        return
    except Exception as exc:
        logger.warning("Индексация %s прервана (%s)", job["id"], type(exc).__name__)
        temporary = isinstance(exc, SearchUnavailable)
        detail = (
            str(exc) if temporary or isinstance(exc, ValueError) else "Внутренняя ошибка индексации"
        )
        try:
            await container.spec_jobs.index_error(job, detail, retryable=temporary)
        except Conflict:
            return


async def run_listing(container, job, source):
    async def pulse(renew):
        while True:
            await asyncio.sleep(5)
            await renew()

    try:
        async with container.listings.exclusive(job) as renew:
            work = asyncio.create_task(run_import(container, job, source))
            heartbeat = asyncio.create_task(pulse(renew))
            try:
                done, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                work.cancel()
                heartbeat.cancel()
                await asyncio.gather(work, heartbeat, return_exceptions=True)
    except Conflict:
        return
    except Exception as exc:
        logger.error("Прерван обход %s (%s)", job["id"], type(exc).__name__)


async def run_import(container, job, source):
    job_id = job["id"]
    try:
        if job["kind"] == "refresh":
            revision = job["parameters"].get("retry_revision", source["revision"])
            if not source["enabled"] or not source["url"] or revision != source["revision"]:
                raise Conflict(
                    "Источник отключён или изменён. Проверьте настройки перед новым запуском"
                )
        operation = (
            container.refresh_offer_quote
            if job["kind"] == "offer_quote"
            else container.import_price
        )
        await operation.execute(job, source, container.jobs.progress)
    except (SourceAccessError, SourceFormatError, Conflict) as error:
        if job["parameters"].get("listing") and not await container.listings.active_lease(
            job_id, job["lease_token"]
        ):
            # Отказ уже зафиксирован вместе с остановкой, либо аренда отозвана.
            return
        if (
            job["kind"] == "refresh"
            and isinstance(error, SourceAccessError)
            and error.temporary
            and await container.jobs.defer_refresh(
                job, source["revision"], str(error), error.retry_after
            )
        ):
            return
        await container.import_store.finish(job, error=str(error))
    except Exception as error:
        logger.error("Импорт %s прерван, тип ошибки %s", job_id, type(error).__name__)
        await container.import_store.finish(job, error="Внутренняя ошибка обработки прайса")
    if job["kind"] != "offer_quote":
        await container.import_store.rotate(source["id"])


async def consume(container: Container, queue, tasks) -> None:
    async with queue.iterator() as iterator:
        async for message in iterator:
            await process(container, message, tasks)


async def cleanup_listings(container: Container) -> None:
    """Повторяем уборку после аварии, не прерывая диспетчер из-за ошибок диска или Grid."""
    for path in container.storage.path("staging").glob("*.*.jsonl"):
        try:
            ident, token = map(UUID, path.stem.split("."))
        except ValueError:
            continue
        if path.name != f"{ident}.{token}.jsonl" or path.is_symlink() or not path.is_file():
            continue
        try:
            if await container.listings.orphaned(ident, token):
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Отложена очистка снимка %s (%s)", ident, type(exc).__name__)
    for adapter in container.listing_adapters.values():
        try:
            async with asyncio.timeout(30):
                await adapter.cleanup()
        except Exception as exc:
            logger.warning("Отложена очистка сессий каталога (%s)", type(exc).__name__)


async def maintain_listings(container: Container) -> None:
    """Стартовая и периодическая уборка не задерживает очередь других поставщиков."""
    while True:
        try:
            await cleanup_listings(container)
        except Exception as exc:
            logger.warning("Отложена уборка обхода (%s)", type(exc).__name__)
        await asyncio.sleep(60)


async def schedule_index_sync(container: Container) -> None:
    """После любого исхода полной сборки снова доставляем накопившиеся изменения."""
    if not await container.spec_catalog.changes(1) or await container.spec_jobs.latest_index(
        active=True
    ):
        return
    try:
        if await container.vectors.alias_target(container.vectors.alias):
            await container.spec_jobs.create(
                "scheduler", "product_index", {"mode": "sync"}, None, ""
            )
    except Conflict:
        # Между проверкой и постановкой могли зарегистрировать или возобновить полную сборку.
        return
    except SearchUnavailable:
        logger.warning("Синхронизация индекса отложена до следующей проверки Qdrant")


async def dispatch(container: Container, channel) -> None:
    async def send(ident, kind):
        await publish(channel, ident, kind)

    last_cleanup = None
    while True:
        await container.jobs.recover()
        await container.jobs.dispatch(send)
        now = asyncio.get_running_loop().time()
        if last_cleanup is None or now - last_cleanup >= 60:
            await container.jobs.schedule_due()
            for source_id in await container.import_store.sources_to_rotate():
                await container.import_store.rotate(source_id)
            cutoff_spec = datetime.now(UTC) - timedelta(
                hours=container.settings.spec_retention_hours
            )
            for ident in await container.spec_jobs.expired(cutoff_spec):
                await container.spec_documents.discard(ident)
                await container.spec_jobs.mark_expired(ident)
            await schedule_index_sync(container)
            last_cleanup = now
            cutoff = datetime.now(UTC) - timedelta(hours=container.settings.staging_retention_hours)
            for path in container.storage.path("staging").glob("*.xlsx"):
                if path.stat().st_mtime < cutoff.timestamp():
                    path.unlink(missing_ok=True)
        await asyncio.sleep(2)


async def run() -> None:
    container = Container(Settings())
    try:
        while True:
            try:
                await container.terms.pin()
                connection = await connect(container.settings)
                async with connection:
                    publisher = await connection.channel()
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(maintain_listings(container))
                        for name in (QUEUE_NAME, PRICING_QUEUE):
                            consumer = await connection.channel()
                            await consumer.set_qos(prefetch_count=1)
                            queue = await consumer.declare_queue(name, durable=True)
                            tasks.create_task(consume(container, queue, tasks))
                        tasks.create_task(dispatch(container, publisher))
                        tasks.create_task(dictionary_jobs(container))
                        tasks.create_task(enrich_catalog(container))
                        tasks.create_task(public_prices(container))
                        tasks.create_task(supplement_vi(container))
                        tasks.create_task(currency_sync(container))
                        tasks.create_task(update_catalog_stats(container))
                    raise ConnectionError("Канал обработчика закрылся")
            except Exception as error:
                logger.warning("Обработчик переподключается, тип ошибки %s", type(error).__name__)
                await asyncio.sleep(5)
    finally:
        container.vi.close()
        await container.engine.dispose()


async def supplement_vi(container: Container):
    """Отдельный цикл не занимает потребителя импорта, аренда фиксируется на одну страницу."""
    while True:
        try:
            await container.terms.pin()
            worked = await container.vi_sync.step(pipeline=True)
        except Exception as exc:
            logger.error("Дополнение ВИ приостановлено (%s)", type(exc).__name__)
            worked = False
        if not worked:
            await asyncio.sleep(3)


async def update_catalog_stats(container: Container) -> None:
    """Срок отсчитываем от начала работы. После рестарта учитываем уже начатый интервал."""
    period = container.settings.catalog_stats_interval_seconds
    clock = asyncio.get_running_loop().time
    while True:
        started = clock()
        delay = period
        try:
            status = await catalog_stats.publish(container.engine, period)
            if status == "early":
                delay = await catalog_stats.remaining(container.engine, period)
            else:
                elapsed = clock() - started
                delay = period - elapsed % period + 0.02
        except Exception as exc:
            logger.warning("Не удалось проверить счётчики каталога (%s)", type(exc).__name__)
        await asyncio.sleep(max(0.1, delay))


async def currency_sync(container: Container):
    """Отдельное обновление локального курса не задерживает очередь и расписание."""
    while True:
        try:
            absent = await currencies.synchronize(
                container.engine, container.settings.http_timeout_seconds
            )
            if absent:
                logger.warning("Ожидается курс ЦБ РФ %s. Статус в cbr status", ", ".join(absent))
        except Exception as exc:
            logger.warning("Отложена проверка курсов ЦБ (%s)", type(exc).__name__)
        await asyncio.sleep(currencies.interval())


async def public_prices(container: Container):
    """Блокировки поисковой выдачи не останавливают импорт и локальный расчёт."""
    while True:
        try:
            worked = await container.online.step()
        except Exception as exc:
            logger.warning("Сбой фоновой проверки сайтов (%s)", type(exc).__name__)
            worked = False
        await asyncio.sleep(0.2 if worked else 3)


async def enrich_catalog(container: Container) -> None:
    """Арендует один зарегистрированный пакет, пропуская вперёд пользовательские задания."""
    while True:
        try:
            await container.terms.pin()
            worked = await container.catalog_enrichment.step()
        except Exception as error:
            logger.error("Ошибка фонового пакета характеристик (%s)", type(error).__name__)
            worked = True
        await asyncio.sleep(container.settings.catalog_vlm_interval if worked else 3)


async def dictionary_jobs(container: Container):
    """Отдельный цикл не задерживает импорт или расчёт. Пустая база не запускает сборку."""
    sync_at = review_at = 0
    while True:
        worked = False
        try:
            d = await container.terms.pin()
            worked = await advance(container.engine)
            now = asyncio.get_running_loop().time()
            if now >= sync_at:
                sync_at = now + 30
                await container.resolve_terms.store.clean()
                state = await container.terms.status()
                if state["build"] or state["collection"] and state["indexed"] < d.revision:
                    await container.term_index.sync()
            if not worked or now >= review_at:
                review_at = now + 10
                worked = await container.resolve_terms.step() or worked
        except Exception as exc:
            logger.warning("Отложена проверка справочника (%s)", type(exc).__name__)
        await asyncio.sleep(0.2 if worked else 5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
