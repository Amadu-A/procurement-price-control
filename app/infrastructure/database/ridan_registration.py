# app/infrastructure/database/ridan_registration.py
"""Регистрация реестра прайсов ООО «Ридан Трейд» и единого календаря проверок."""

from uuid import UUID, uuid4

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.ridan import BASE, INN, KPP
from app.domain.source_schedule import MOSCOW_TIMEZONE, next_check, schedule_timezone
from app.infrastructure.database.jobs import Conflict, JobRepository, log, now
from app.infrastructure.database.schema import price_lists, sources, suppliers
from app.infrastructure.sources.ridan.publication import HOSTS

DETAILS = dict(
    legal_name="Общество с ограниченной ответственностью «Ридан Трейд»",
    website_url="https://ridan.ru/",
    phone="+7 (495) 792-57-57",
    email="call@ridan.ru",
    notes=(
        "ОГРН 1235000051076. ОКПО 51824620. Юридический адрес — 143581, Московская область, "
        "м.о. Истра, д. Лешково, д. 217. Дополнительный телефон 8 (800) 700-88-85. "
        f"Прайсы {BASE}. Ответственная по реестру от 04.12.2026 — Марина Панкова."
    ),
)


async def _owner(conn: AsyncConnection) -> UUID:
    # Юрлица продавца и производителя могут использовать один сайт и адрес.
    query = select(suppliers).where(or_(suppliers.c.inn == INN, suppliers.c.slug == "ridan"))
    records = (await conn.execute(query.with_for_update())).mappings().all()
    if not records:
        sid = uuid4()
        await conn.execute(
            insert(suppliers).values(
                id=sid, name="Ридан", slug="ridan", inn=INN, kpp=KPP, **DETAILS
            )
        )
        return sid
    if len(records) != 1 or records[0]["archived_at"]:
        raise Conflict("Уточните владельца slug ridan и активную карточку ООО «Ридан Трейд»")
    seller = records[0]
    if (seller["inn"], seller["kpp"]) != (INN, KPP):
        raise Conflict("Требуется сверка ИНН и КПП продавца ООО «Ридан Трейд»")
    missing = {key: value for key, value in DETAILS.items() if not seller[key]}
    if missing:
        await conn.execute(
            update(suppliers).where(suppliers.c.id == seller["id"]).values(**missing)
        )
    return seller["id"]


def source_values(sid: UUID, source_id: UUID, zone: str) -> dict:
    clock = schedule_timezone({"adapter": "ridan"}, zone)
    values = dict(
        id=source_id,
        supplier_id=sid,
        name="Прайсы Ридан",
        code="ridan",
        adapter="ridan",
        kind="xlsx",
        url=BASE,
        enabled=True,
        full_catalog=True,
        config=dict(
            parser="ridan",
            structured_only=True,
            schedule_timezone=clock,
            allowed_hosts=list(HOSTS),
            respect_robots_txt=True,
            pricing=dict(purchase_price_field="listed_price"),
        ),
        refresh_interval_hours=168,
        refresh_weekday=5,
        refresh_time="06:00" if clock == MOSCOW_TIMEZONE else "03:00",
    )
    values["next_refresh_at"] = next_check(values, now(), zone)
    return values


async def _existing(conn: AsyncConnection, sid: UUID) -> UUID | None:
    query = select(sources).where(
        or_(
            sources.c.supplier_id == sid,
            sources.c.code == "ridan",
            sources.c.adapter == "ridan",
            sources.c.config["parser"].astext == "ridan",
            sources.c.url.op("~*")(r"^https?://(www\.)?ridan\.ru/price-lists/?([?#]|$)"),
        )
    )
    rows = (await conn.execute(query.with_for_update())).mappings().all()
    if not rows:
        return None
    source = rows[0]
    if (
        len(rows) != 1
        or source["supplier_id"] != sid
        or source["adapter"] != "ridan"
        or source["code"] != "ridan"
        or source["url"] != BASE
        or source["kind"] != "xlsx"
        or not source["full_catalog"]
        or source["auth_required"]
        or source["auth_credentials_encrypted"]
        or source["config"].get("parser") != "ridan"
    ):
        raise Conflict("Проверьте владельца и назначение имеющихся источников Ридан")
    return source["id"]


async def register(repository: JobRepository, zone: str) -> dict:
    """Первое задание создаётся атомарно с источником. Повтор не меняет расписание."""
    async with repository.engine.begin() as conn:
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/ridan"))))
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
            sources.c.config["ridan_status"].label("series"),
            price_lists.c.accepted_at,
            price_lists.c.summary,
        )
        .outerjoin(
            price_lists, (price_lists.c.source_id == sources.c.id) & price_lists.c.is_current
        )
        .where(sources.c.adapter == "ridan")
    )
    async with repository.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(query)).mappings()]
