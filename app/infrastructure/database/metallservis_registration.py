# app/infrastructure/database/metallservis_registration.py
"""Регистрация реестра прайсов АО «МЕТАЛЛСЕРВИС» и единого календаря проверок."""

from uuid import UUID, uuid4

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.metallservis import BASE, INN, KPP
from app.domain.source_schedule import MOSCOW_TIMEZONE, next_check, schedule_timezone
from app.infrastructure.database.jobs import Conflict, JobRepository, log, now
from app.infrastructure.database.schema import price_lists, sources, suppliers
from app.infrastructure.sources.metallservis.publication import HOSTS

DETAILS = dict(
    legal_name="Акционерное общество «МЕТАЛЛСЕРВИС»",
    website_url="https://mc.ru/",
    phone="+7 (495) 925-11-55",
    email="contact@mc.ru",
    notes=(
        f"ОГРН 1027700013659. 109428, г. Москва, ул. Стахановская, д. 19. Московский общий прайс {BASE}. "
        "Инженерные системы — +7 (499) 173-11-88, san@mc.ru. Ответственный по реестру от "
        "04.12.2026 — Вячеслав Тимошенко. В архиве отсутствует ИНН продавца. Перед договорной "
        "привязкой сверить юрлицо с действующим контрагентом."
    ),
)


async def _owner(conn: AsyncConnection) -> UUID:
    # Совпадение имени или сайта не доказывает тождество с продавцом из реестра.
    query = select(suppliers).where(
        or_(
            suppliers.c.inn == INN,
            suppliers.c.slug == "metallservis",
            suppliers.c.name.ilike("%металлсервис%"),
            suppliers.c.legal_name.ilike("%металлсервис%"),
            suppliers.c.website_url.op("~*")(r"^https?://(www\.)?mc\.ru/?([/?#]|$)"),
        )
    )
    candidates = (await conn.execute(query.with_for_update())).mappings().all()
    records = [r for r in candidates if r["inn"] == INN or r["slug"] == "metallservis"]
    if not records and any(not r["inn"] and not r["archived_at"] for r in candidates):
        raise Conflict("Уточните ИНН действующей карточки МЕТАЛЛСЕРВИС")
    if not records:
        sid = uuid4()
        await conn.execute(
            insert(suppliers).values(
                id=sid, name="МЕТАЛЛСЕРВИС", slug="metallservis", inn=INN, kpp=KPP, **DETAILS
            )
        )
        return sid
    if len(records) != 1 or records[0]["archived_at"]:
        raise Conflict("Уточните владельца slug metallservis и активную карточку АО «МЕТАЛЛСЕРВИС»")
    seller = records[0]
    if (seller["inn"], seller["kpp"]) != (INN, KPP):
        raise Conflict("Требуется сверка ИНН и КПП продавца АО «МЕТАЛЛСЕРВИС»")
    missing = {key: value for key, value in DETAILS.items() if not seller[key]}
    if missing:
        await conn.execute(
            update(suppliers).where(suppliers.c.id == seller["id"]).values(**missing)
        )
    return seller["id"]


def source_values(sid: UUID, source_id: UUID, zone: str) -> dict:
    clock = schedule_timezone({"adapter": "metallservis"}, zone)
    values = dict(
        id=source_id,
        supplier_id=sid,
        name="Прайсы МЕТАЛЛСЕРВИС",
        code="metallservis",
        adapter="metallservis",
        kind="xlsx",
        url=BASE,
        enabled=True,
        full_catalog=True,
        config=dict(
            parser="metallservis",
            structured_only=True,
            region="Москва",
            schedule_timezone=clock,
            allowed_hosts=list(HOSTS),
            respect_robots_txt=True,
            pricing=dict(purchase_price_field="listed_price"),
        ),
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="07:00" if clock == MOSCOW_TIMEZONE else "04:00",
    )
    values["next_refresh_at"] = next_check(values, now(), zone)
    return values


async def _existing(conn: AsyncConnection, sid: UUID) -> UUID | None:
    query = select(sources).where(
        or_(
            sources.c.supplier_id == sid,
            sources.c.code == "metallservis",
            sources.c.adapter == "metallservis",
            sources.c.config["parser"].astext == "metallservis",
            sources.c.url.op("~*")(
                r"^https?://(www\.)?mc\.ru/(price/msk|prices/metserv\.zip)/?([?#]|$)"
            ),
        )
    )
    rows = (await conn.execute(query.with_for_update())).mappings().all()
    if not rows:
        return None
    source = rows[0]
    if (
        len(rows) != 1
        or source["supplier_id"] != sid
        or source["adapter"] != "metallservis"
        or source["code"] != "metallservis"
        or source["url"] != BASE
        or source["kind"] != "xlsx"
        or not source["full_catalog"]
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
        or source["config"].get("parser") != "metallservis"
    ):
        raise Conflict("Проверьте владельца и назначение имеющихся источников МЕТАЛЛСЕРВИС")
    return source["id"]


async def register(repository: JobRepository, zone: str) -> dict:
    """Первое задание создаётся атомарно с источником. Повтор не меняет расписание."""
    async with repository.engine.begin() as conn:
        await conn.execute(
            select(func.pg_advisory_xact_lock(func.hashtext("procurement/metallservis")))
        )
        sid = await _owner(conn)
        source_id = await _existing(conn, sid)
        job_id = None
        if source_id is None:
            source_id, job_id = uuid4(), uuid4()
            await conn.execute(insert(sources).values(**source_values(sid, source_id, zone)))
            await log(
                conn,
                "source_update",
                "bootstrap",
                "succeeded",
                supplier_id=sid,
                source_id=source_id,
            )
            await repository.queue_job(conn, job_id, source_id, "bootstrap")
        return dict(supplier_id=sid, source_id=source_id, job_id=job_id)


async def status(repository: JobRepository) -> list[dict]:
    query = (
        select(
            sources.c.id,
            sources.c.code,
            sources.c.supplier_id,
            sources.c.last_attempt_at,
            sources.c.last_checked_at,
            sources.c.next_refresh_at,
            sources.c.last_error,
            sources.c.config["metallservis_status"].label("series"),
            price_lists.c.accepted_at,
            price_lists.c.summary,
        )
        .outerjoin(
            price_lists, (price_lists.c.source_id == sources.c.id) & price_lists.c.is_current
        )
        .where(sources.c.adapter == "metallservis")
    )
    async with repository.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(query)).mappings()]
