# app/infrastructure/database/adl_registration.py
"""Регистрация АДЛ в новой и заполненной базе, в одной транзакции с первым обновлением."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import RowMapping, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.source_schedule import next_check
from app.infrastructure.database.fiztech import _schedule
from app.infrastructure.database.jobs import Conflict, JobRepository, log
from app.infrastructure.database.schema import jobs, sources, suppliers
from app.infrastructure.sources.adl.publication import BASE

INN = "7718625072"
KPP = "771801001"
LEGAL = "ООО «Торговый Дом АДЛ»"
SITE = "https://adl.ru/"
_HOSTS = ["adl.ru", "www.adl.ru"]
_URLS = {f"https://{host}/price{ending}" for host in _HOSTS for ending in ("", "/")}


async def _owner(conn: AsyncConnection) -> UUID:
    has_identifier = or_(sources.c.code == "adl", sources.c.adapter == "adl")
    linked = select(sources.c.supplier_id).where(or_(has_identifier, sources.c.url.in_(_URLS)))
    name_pattern = r"\m(АДЛ|ADL)\M"
    records = (
        (
            await conn.execute(
                select(suppliers)
                .where(
                    or_(
                        suppliers.c.inn == INN,
                        suppliers.c.slug == "adl",
                        suppliers.c.id.in_(linked),
                        suppliers.c.name.op("~*")(name_pattern),
                        suppliers.c.legal_name.op("~*")(name_pattern),
                    )
                )
                .with_for_update()
            )
        )
        .mappings()
        .all()
    )
    if not records:
        sid = uuid4()
        await conn.execute(
            insert(suppliers).values(
                id=sid, slug="adl", name="АДЛ", legal_name=LEGAL, inn=INN, kpp=KPP, website_url=SITE
            )
        )
        return sid
    if len(records) != 1 or records[0]["archived_at"]:
        raise Conflict("Неоднозначная или архивная карточка АДЛ. Проверьте ИНН и источники.")
    row = records[0]
    sid = row["id"]
    if row["inn"] and row["inn"] != INN:
        raise Conflict("ИНН найденного контрагента отличается от ИНН АДЛ")
    if not row["inn"] and not await conn.scalar(
        select(sources.c.id).where(sources.c.supplier_id == sid, has_identifier)
    ):
        raise Conflict("АДЛ найден без идентификатора источника. Требуется подтверждение ИНН.")
    missing = {
        key: value
        for key, value in dict(inn=INN, legal_name=LEGAL, website_url=SITE).items()
        if not row[key]
    }
    if missing:
        await conn.execute(
            update(suppliers).where(suppliers.c.id == sid).values(**missing, updated_at=func.now())
        )
    return sid


async def _existing(conn: AsyncConnection, sid: UUID) -> RowMapping | None:
    rows = (
        (await conn.execute(select(sources).where(sources.c.supplier_id == sid).with_for_update()))
        .mappings()
        .all()
    )
    if not rows:
        return None
    if len(rows) > 1:
        raise Conflict("У АДЛ несколько источников. Уточните привязку прайсов до регистрации.")
    source = rows[0]
    if (
        source["kind"] != "xlsx"
        or source["adapter"] not in {"generic", "adl"}
        or (source["url"] and source["url"] not in _URLS)
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
        or source["config"].get("listing")
        or source["config"].get("parser") not in {None, "generic", "adl"}
    ):
        raise Conflict("Существующий источник несовместим с профилем АДЛ")
    return source


async def register(repository: JobRepository, zone: str) -> UUID:
    """Сохраняет UUID и расписание, повторная регистрация не ставит новое задание."""
    async with repository.engine.begin() as conn:
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/adl"))))
        sid = await _owner(conn)
        current = await _existing(conn, sid)
        if (
            current
            and current["adapter"] == "adl"
            and current["code"] == "adl"
            and current["url"] == BASE
            and current["config"].get("parser") == "adl"
        ):
            return sid
        ident = current["id"] if current else uuid4()
        if current and await conn.scalar(
            select(jobs.c.id).where(
                jobs.c.source_id == ident, jobs.c.status.in_(("queued", "running"))
            )
        ):
            raise Conflict("Дождитесь завершения загрузки АДЛ перед привязкой источника")
        previous = current["config"] if current else {}
        config = {
            **previous,
            "allowed_hosts": _HOSTS,
            "respect_robots_txt": False,
            "robots_exempt_hosts": _HOSTS,
            "parser": "adl",
            "structured_only": True,
            "pricing": {**previous.get("pricing", {}), "purchase_price_field": "retail_price"},
        }
        values = dict(
            code="adl", adapter="adl", kind="xlsx", full_catalog=True, url=BASE, config=config
        )
        # Только у ручного профиля без URL ещё не могло быть расписания.
        if not current or not current["url"]:
            schedule = await _schedule(conn, zone)
            values.update(
                enabled=True,
                **schedule,
                next_refresh_at=next_check(schedule, datetime.now(UTC), zone),
            )
        if current:
            await conn.execute(
                update(sources)
                .where(sources.c.id == ident)
                .values(**values, revision=sources.c.revision + 1, updated_at=func.now())
            )
        else:
            await conn.execute(
                insert(sources).values(id=ident, supplier_id=sid, name="Прайсы АДЛ", **values)
            )
        await log(conn, "source_update", "bootstrap", "succeeded", supplier_id=sid, source_id=ident)
        if values.get("enabled") or current and current["enabled"]:
            await repository.queue_job(conn, uuid4(), ident, "bootstrap")
        return sid
