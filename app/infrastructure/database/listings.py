# app/infrastructure/database/listings.py
"""Регистрация управляемых источников и промежуточное хранение страниц до публикации."""

from collections import defaultdict
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from sqlalchemy import delete, func, insert, or_, select, text, update

from app.domain.source_schedule import PETROVICH, current_listing, expired_checkpoint, next_check
from app.infrastructure.database.jobs import (
    LISTING_LEASE,
    Conflict,
    NotFound,
    log,
    now,
    petrovich_ready,
)
from app.infrastructure.database.schema import (
    index_changes,
    jobs,
    listing_pages,
    offers,
    outbox,
    price_lists,
    sources,
    suppliers,
)


class Listings:
    def __init__(self, queue):
        self.queue = queue
        self.engine = queue.engine

    async def configured(self, key):
        async with self.engine.connect() as conn:
            return bool(
                await conn.scalar(select(sources.c.id).where(sources.c.adapter == key).limit(1))
            )

    async def register(self, slug, title, site, profile):
        """Не сдвигает уже установленный срок, в том числе пропущенный при простое."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "listing:" + slug}
            )
            existing = (
                (
                    await conn.execute(
                        select(suppliers)
                        .where(
                            or_(
                                suppliers.c.slug == slug,
                                func.lower(suppliers.c.name) == title.lower(),
                                func.rtrim(func.lower(suppliers.c.website_url), "/")
                                == site.rstrip("/"),
                                suppliers.c.id.in_(
                                    select(sources.c.supplier_id).where(
                                        sources.c.adapter == profile["adapter"]
                                    )
                                ),
                            )
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .all()
            )
            if len(existing) > 1 or existing and existing[0]["archived_at"]:
                raise Conflict("Неоднозначный или архивный поставщик каталога")
            if existing:
                supplier = existing[0]["id"]
            else:
                supplier = uuid4()
                await conn.execute(
                    insert(suppliers).values(id=supplier, slug=slug, name=title, website_url=site)
                )
            old = (
                (
                    await conn.execute(
                        select(sources)
                        .where(
                            sources.c.supplier_id == supplier,
                            or_(
                                sources.c.code == profile["code"],
                                sources.c.adapter == profile["adapter"],
                            ),
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if profile["adapter"] == PETROVICH:
                # Маркер принадлежит этой серии. Шаблон и прежний срок не активируют план.
                activated = bool(
                    old
                    and old["config"].get("listing_activated") is True
                    and old["config"].get("parser_version")
                    == profile["config"].get("parser_version")
                )
                profile = {
                    **profile,
                    "refresh_interval_hours": 168 if activated else 0,
                    "config": {**profile["config"], "listing_activated": activated},
                }
            if old:
                if (
                    old["adapter"] != profile["adapter"]
                    or old["code"] != profile["code"]
                    or old["full_catalog"]
                ):
                    raise Conflict("Ключ серии уже занят другим профилем")
                if old["config"].get("price_region") != profile["config"]["price_region"]:
                    raise Conflict(
                        "Изменение региона действующей серии требует отдельной сверки остатков"
                    )
                changes = {}
                if old["config"] != profile["config"]:
                    changes.update(config=profile["config"], revision=old["revision"] + 1)
                if profile["adapter"] == PETROVICH:
                    if old["refresh_interval_hours"] != profile["refresh_interval_hours"]:
                        changes.update(
                            refresh_interval_hours=profile["refresh_interval_hours"],
                            next_refresh_at=next_check(profile, now(), self.queue.timezone),
                        )
                if changes:
                    active = (
                        (
                            await conn.execute(
                                select(jobs)
                                .where(
                                    jobs.c.source_id == old["id"],
                                    jobs.c.status.in_(("running", "queued")),
                                )
                                .with_for_update()
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if active:
                        expired = active["lease_until"] and active["lease_until"] < now()
                        legacy_plan = (
                            active["status"] == "queued" and active["actor"] == "scheduler"
                        )
                        if not (
                            expired or legacy_plan
                        ) or not await self.queue.discard_obsolete_listing(conn, old, active):
                            raise Conflict("Реестр изменился во время обхода")
                    await conn.execute(
                        update(sources).where(sources.c.id == old["id"]).values(**changes)
                    )
                return old["id"]
            ident = uuid4()
            await conn.execute(
                insert(sources).values(
                    id=ident,
                    supplier_id=supplier,
                    **profile,
                    next_refresh_at=next_check(profile, now(), self.queue.timezone),
                )
            )
            await log(
                conn,
                "source_create",
                "bootstrap",
                "succeeded",
                supplier_id=supplier,
                source_id=ident,
            )
            return ident

    async def checkpoints(self, job):
        """При восстановлении перечитываем раздел целиком, если устарела хоть одна страница."""
        async with self.engine.begin() as conn:
            history = defaultdict(list)
            for key, entry in await conn.execute(
                select(listing_pages.c.category, listing_pages.c.checkpoint)
                .where(listing_pages.c.job_id == job["id"])
                .order_by(listing_pages.c.category, listing_pages.c.number)
            ):
                history[key].append(entry)
            if job.get("parameters", {}).get("registry_sha256"):
                moment = now()
                expired = [
                    key
                    for key, entries in history.items()
                    if any(expired_checkpoint(mark, moment) for mark in entries)
                ]
                if expired:
                    await self.queue.lock_active(conn, job)
                    await conn.execute(
                        delete(listing_pages).where(
                            listing_pages.c.job_id == job["id"],
                            listing_pages.c.category.in_(expired),
                        )
                    )
                    for key in expired:
                        del history[key]
            return history

    @asynccontextmanager
    async def exclusive(self, job):
        """Блокировка на сеанс PostgreSQL. Навигация не удерживает транзакцию или строки."""
        key = func.hashtextextended(f"procurement:listing:{job['source_id']}", 0)
        async with self.engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            try:
                acquired = await conn.scalar(select(func.pg_try_advisory_lock(key)))
            except BaseException:
                await conn.invalidate()
                raise
            if not acquired:
                raise Conflict("У источника уже открыт сеанс обхода")
            try:
                await self._renew(conn, job)
                yield lambda: self._renew(conn, job)
            finally:
                try:
                    await conn.scalar(select(func.pg_advisory_unlock(key)))
                except BaseException:
                    await conn.invalidate()
                    raise

    async def _lease(self, job_id, lease_token, *, cleanup):
        query = (
            select(
                (jobs.c.status == "running")
                & (jobs.c.lease_token == lease_token)
                & (jobs.c.lease_until > func.clock_timestamp())
            )
            .join(sources, sources.c.id == jobs.c.source_id)
            .where(
                jobs.c.id == job_id,
                jobs.c.kind == "refresh",
                jobs.c.parameters["listing"].as_boolean(),
                sources.c.config["listing"].as_boolean(),
            )
        )
        if cleanup:
            # Длительная публикация могла уже взять задание под блокировку и ожидать commit.
            query = query.with_for_update(of=jobs, skip_locked=True)
        async with self.engine.connect() as conn:
            value = await conn.scalar(query)
        return value is False if cleanup else value is True

    async def active_lease(self, job_id: UUID, lease_token: UUID) -> bool:
        return await self._lease(job_id, lease_token, cleanup=False)

    async def orphaned(self, job_id: UUID, lease_token: UUID) -> bool:
        """Чужие задания и неизвестные идентификаторы никогда не разрешают очистку."""
        return await self._lease(job_id, lease_token, cleanup=True)

    async def save(self, job, category, checkpoint, items, progress):
        async with self.engine.begin() as conn:
            await self.queue.lock_active(conn, job)
            await conn.execute(
                insert(listing_pages).values(
                    job_id=job["id"],
                    category=category,
                    number=checkpoint["number"],
                    checkpoint=checkpoint,
                    records=items,
                )
            )
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    progress=progress,
                    updated_at=func.now(),
                    lease_until=func.clock_timestamp() + LISTING_LEASE,
                )
            )
            if checkpoint.get("error"):
                await log(
                    conn,
                    "listing_page",
                    job["actor"],
                    "failed",
                    job_id=job["id"],
                    source_id=job["source_id"],
                    details=checkpoint,
                )

    async def heartbeat(self, job):
        async with self.engine.begin() as conn:
            await self._renew(conn, job)

    @staticmethod
    async def _renew(conn, job):
        renewed = await conn.scalar(
            update(jobs)
            .where(
                jobs.c.id == job["id"],
                jobs.c.status == "running",
                jobs.c.lease_token == job["lease_token"],
                jobs.c.lease_until > func.clock_timestamp(),
            )
            .values(lease_until=func.clock_timestamp() + LISTING_LEASE)
            .returning(jobs.c.id)
        )
        if not renewed:
            raise Conflict("Обход отменён или передан другому обработчику")

    async def blocked(self, job, error, metrics):
        async with self.engine.begin() as conn:
            await self.queue.lock_source(conn, job["source_id"])
            await self.queue.lock_active(conn, job)
            # Stop передаёт срок самого ответа, без задержки на закрытие Chromium и IPC.
            until = error.retry_at
            elapsed = max(0, int((now() - job["started_at"]).total_seconds()))
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(
                    retry_at=until,
                    progress=jobs.c.progress.concat(
                        dict(
                            stage="Обход остановлен",
                            elapsed_seconds=elapsed,
                            blocked=True,
                            incomplete=True,
                            network=dict(metrics),
                            http_status=error.http_status,
                            access_denied=error.denied,
                            observed_at=error.observed_at.isoformat(),
                            response_id=error.response_id,
                            retry_after_kind=error.retry_after_kind,
                            supplier_retry_at=until.isoformat() if until else None,
                            retry_at=until.isoformat() if until else None,
                            reason=str(error),
                        )
                    ),
                )
            )
            # Отказ и освобождение аренды неделимы. После аварии recover не повторит отказ.
            await self.queue.finish(conn, job, error=str(error))

    async def grouped(self, job_id):
        """Внешняя сортировка PostgreSQL. В Python хранится только один код с его вхождениями."""
        query = text("""
            WITH complete AS (
                SELECT category FROM listing_pages WHERE job_id=:job GROUP BY category
                HAVING bool_and(checkpoint->>'state'<>'error') AND count(*)=max(number)
                AND max(number)=max(number) FILTER (WHERE checkpoint->>'next' IS NULL)
            )
            SELECT r.value FROM listing_pages p JOIN complete USING (category)
              CROSS JOIN LATERAL jsonb_array_elements(p.records)
              WITH ORDINALITY AS r(value,pos) WHERE job_id=:job
            ORDER BY r.value->>'code', r.value->>'observed_at', p.category,p.number,r.pos
        """)
        async with self.engine.connect() as conn:
            async with conn.stream_scalars(query, {"job": job_id}) as cursor:
                records = []
                async for record in cursor:
                    if records and record["code"] != records[0]["code"]:
                        yield records
                        records = []
                    records.append(record)
                if records:
                    yield records

    @staticmethod
    async def _resumable(conn, last) -> list[str]:
        """Проверяем те же сроки и непрерывность, что при восстановлении, без чтения товаров."""
        partial = last["status"] == "succeeded" and last["progress"].get("incomplete")
        if (
            partial
            and last["progress"].get("coverage") == "control"
            and not last["progress"].get("pending_cards")
        ):
            return []
        if not partial and last["status"] not in ("failed", "cancelled"):
            return []
        page = listing_pages.c
        if last["parameters"].get("coverage") == "registry":
            if last["status"] == "succeeded":
                return []
            plan = await conn.scalar(
                select(page.checkpoint).where(
                    page.job_id == last["id"], page.category == "@plan", page.number == 1
                )
            )
            return ["@plan"] if plan and plan.get("state") == "plan" else []
        mark = page.checkpoint
        query = (
            select(
                page.category,
                page.number,
                mark["state"].astext,
                mark["observed_at"].astext,
                mark["next"].astext,
            )
            .where(page.job_id == last["id"])
            .order_by(page.category, page.number)
        )
        moment = now()
        counts = defaultdict(int)
        invalid = set()
        closed = set()
        for key, number, state, stamp, following in await conn.execute(query):
            if state == "error" and not partial:
                # При возобновлении отказавшая страница удаляется, успешное начало остаётся.
                continue
            counts[key] += 1
            if (
                state not in ("products", "mixed", "children", "empty")
                or number != counts[key]
                or key in closed
                or expired_checkpoint({"observed_at": stamp}, moment)
            ):
                invalid.add(key)
            if not following:
                closed.add(key)
        if last["progress"].get("coverage") == "control" and (
            "control-plan" not in closed or "control-plan" in invalid
        ):
            return []
        return [key for key in counts if key not in invalid and (not partial or key in closed)]

    @staticmethod
    async def _early_denial(conn, last) -> bool:
        """Распознаём также отказ старой версии, не меняя сохранённый журнал."""
        progress = last["progress"]
        denied = progress.get("access_denied", progress.get("http_status") in (401, 403, 429))
        if (
            last["status"] != "failed"
            or not denied
            or not progress.get("blocked")
            or progress.get("pages")
            or progress.get("current_category")
            or progress.get("price_list_id")
            or progress.get("unchanged_file")
        ):
            return False
        return not await conn.scalar(
            select(
                select(listing_pages.c.job_id).where(listing_pages.c.job_id == last["id"]).exists()
                | select(price_lists.c.id).where(price_lists.c.job_id == last["id"]).exists()
            )
        )

    async def latest(self, source_id):
        async with self.engine.connect() as conn:
            source = (
                (await conn.execute(select(sources).where(sources.c.id == source_id)))
                .mappings()
                .one()
            )
            last = (
                (
                    await conn.execute(
                        select(jobs)
                        .where(jobs.c.source_id == source_id)
                        .order_by(jobs.c.created_at.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not last or not current_listing(source, last):
                return None
            progress = dict(last["progress"])
            if last["status"] == "succeeded" and source["adapter"] == PETROVICH:
                # Считаем всю очередь активной серии, в том числе после сбоя Qdrant.
                progress["index_pending"] = await conn.scalar(
                    select(func.count(func.distinct(index_changes.c.product_id)))
                    .select_from(index_changes)
                    .join(offers, offers.c.product_id == index_changes.c.product_id)
                    .where(offers.c.source_id == source_id)
                )
            visible = (
                "id",
                "source_id",
                "filename",
                "status",
                "error",
                "created_at",
                "started_at",
                "updated_at",
                "finished_at",
            )
            return {
                **{key: last[key] for key in visible},
                "progress": progress,
                "can_resume": bool(await self._resumable(conn, last)),
                "access_denied_before_catalog": await self._early_denial(conn, last),
            }

    async def _continue_partial(self, conn, source, last, actor, categories):
        """У частично принятого прайса уже занят job_id. Переносим только завершённые разделы."""
        ident = uuid4()
        await self.queue.queue_job(conn, ident, source["id"], actor, source=source)
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(parameters=jobs.c.parameters.concat({"resumed_from": str(last["id"])}))
        )
        await conn.execute(
            update(listing_pages)
            .where(listing_pages.c.job_id == last["id"], listing_pages.c.category.in_(categories))
            .values(job_id=ident)
        )
        await log(
            conn,
            "listing_resume",
            actor,
            "succeeded",
            job_id=ident,
            source_id=source["id"],
            details={"previous_job_id": str(last["id"])},
        )
        return ident

    async def control(self, ident, actor, resume):
        async with self.engine.begin() as conn:
            source_id = await conn.scalar(select(jobs.c.source_id).where(jobs.c.id == ident))
            if not source_id:
                raise NotFound("Обход не найден")
            source = (
                (
                    await conn.execute(
                        select(sources).where(sources.c.id == source_id).with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            last = (
                (
                    await conn.execute(
                        select(jobs)
                        .where(jobs.c.source_id == source_id)
                        .order_by(jobs.c.created_at.desc())
                        .limit(1)
                        .with_for_update()
                    )
                )
                .mappings()
                .one()
            )
            if (
                resume
                and last["status"] in ("queued", "running")
                and current_listing(source, last)
                and (last["id"] == ident or last["parameters"].get("resumed_from") == str(ident))
            ):
                return last["id"]
            if last["id"] != ident or not current_listing(source, last):
                raise Conflict("Можно управлять только последним совместимым обходом")
            if resume:
                if not source["enabled"] or not source["url"]:
                    raise Conflict("Обновление для источника не подключено")
                if reason := self.queue.registry_restriction(source):
                    raise Conflict(reason)
                if source["adapter"] == PETROVICH:
                    await petrovich_ready(conn, source_id)
                elif last["retry_at"] and last["retry_at"] > now():
                    raise Conflict("Срок ожидания поставщика ещё не истёк")
                categories = await self._resumable(conn, last)
                if not categories:
                    raise Conflict("Нет пригодных страниц для продолжения. Начните новый обход")
                if last["status"] == "succeeded":
                    return await self._continue_partial(conn, source, last, actor, categories)
                await self.queue.resume_listing(conn, last, actor)
                return ident
            if last["status"] not in ("running", "queued"):
                raise Conflict("Обход уже завершён")
            if (
                source["adapter"] == PETROVICH
                and source["next_refresh_at"]
                and source["next_refresh_at"] <= now()
            ):
                # Пропущенный срок не должен немедленно возобновить отменённый проход.
                await conn.execute(
                    update(sources)
                    .where(sources.c.id == source_id)
                    .values(next_refresh_at=next_check(source, now(), self.queue.timezone))
                )
            progress = {
                **last["progress"],
                "stage": "Остановлено оператором",
                "incomplete": True,
            }
            await conn.execute(
                update(jobs)
                .where(jobs.c.id == ident)
                .values(
                    status="cancelled",
                    lease_until=None,
                    lease_token=None,
                    finished_at=now(),
                    updated_at=func.clock_timestamp(),
                    progress=progress,
                )
            )
            await conn.execute(update(outbox).where(outbox.c.job_id == ident).values(sent_at=now()))
            await log(
                conn,
                "listing_cancel",
                actor,
                "succeeded",
                job_id=ident,
                source_id=source_id,
                details=progress,
            )
            return ident
