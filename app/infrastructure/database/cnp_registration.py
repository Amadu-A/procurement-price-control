# app/infrastructure/database/cnp_registration.py
"""Регистрация двух серий CNP Russia с одним календарём."""

from uuid import UUID, uuid4

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.domain.cnp import BASE, INN, KPP, RETAIL, SPARES, TITLES
from app.domain.source_schedule import next_check, schedule_timezone
from app.infrastructure.database.jobs import Conflict, JobRepository, log, now
from app.infrastructure.database.schema import price_lists, sources, suppliers
from app.infrastructure.sources.cnp.publication import HOSTS

DETAILS = dict(
    legal_name="Общество с ограниченной ответственностью «СИЭНПИ РУС»",
    website_url="https://www.cnprussia.ru/",
    phone="+7 (499) 703-35-23",
    email="cnp@cnprussia.ru",
    notes=(
        "ОГРН 5157746005324. ОКПО 11312872. Юридический адрес — 125252, Россия, г. Москва, "
        "вн.тер.г. муниципальный округ Хорошевский, ул. Авиаконструктора Микояна, д. 12, "
        "помещ. 24/1. Дополнительный телефон +7 (800) 333-10-74. Прайсы " + BASE
    ),
)


async def _owner(conn: AsyncConnection) -> UUID:
    site = r"^https?://(www\.)?cnprussia\.ru(/|$)"
    linked = select(sources.c.supplier_id).where(
        or_(
            sources.c.code.in_(TITLES.keys()),
            sources.c.adapter == "cnp",
            sources.c.url.op("~*")(site),
        )
    )
    query = select(suppliers).where(
        or_(
            suppliers.c.inn == INN,
            suppliers.c.slug == "cnp-russia",
            suppliers.c.id.in_(linked),
            suppliers.c.website_url.op("~*")(site),
            suppliers.c.name.op("~*")(r"сиэнпи|cnp\s*(russia|руссия)"),
            suppliers.c.legal_name.ilike("%сиэнпи%"),
        )
    )
    records = (await conn.execute(query.with_for_update())).mappings().all()
    if not records:
        sid = uuid4()
        await conn.execute(
            insert(suppliers).values(
                id=sid, name="CNP Russia", slug="cnp-russia", inn=INN, kpp=KPP, **DETAILS
            )
        )
        return sid
    if len(records) != 1 or records[0]["archived_at"]:
        raise Conflict("Неоднозначная или архивная карточка CNP Russia")
    row = records[0]
    if (row["inn"], row["kpp"]) != (INN, KPP):
        raise Conflict("Требуется сверка ИНН и КПП продавца CNP Russia")
    missing = {key: value for key, value in DETAILS.items() if not row[key]}
    if missing:
        await conn.execute(update(suppliers).where(suppliers.c.id == row["id"]).values(**missing))
    return row["id"]


async def register(repository: JobRepository, zone: str) -> dict:
    """Повтор не включает отключённый календарь и не запрашивает файлы повторно."""
    async with repository.engine.begin() as conn:
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/cnp"))))
        sid = await _owner(conn)
        current = (
            (
                await conn.execute(
                    select(sources).where(sources.c.supplier_id == sid).with_for_update()
                )
            )
            .mappings()
            .all()
        )
        ids = {}
        for source in current:
            if (
                source["adapter"] != "cnp"
                or source["url"] != BASE
                or source["code"] not in TITLES
                or source["kind"] != "xlsx"
                or source["auth_required"]
                or source["auth_credentials_encrypted"]
                or source["config"].get("parser") != "cnp"
            ):
                raise Conflict("Проверьте назначение имеющихся источников CNP Russia")
            ids[source["code"]] = source["id"]
        if current and set(ids) != TITLES.keys():
            raise Conflict("У CNP Russia неполный комплект источников")
        job_id = None
        if not current:
            clock = schedule_timezone({"adapter": "cnp"}, zone)
            for code, title in TITLES.items():
                ids[code] = uuid4()
                values = dict(
                    id=ids[code],
                    supplier_id=sid,
                    name="CNP · " + title,
                    code=code,
                    adapter="cnp",
                    kind="xlsx",
                    url=BASE,
                    enabled=True,
                    full_catalog=True,
                    config=dict(
                        parser="cnp",
                        structured_only=True,
                        schedule_timezone=clock,
                        allowed_hosts=list(HOSTS),
                        respect_robots_txt=False,
                        robots_exempt_hosts=["www.cnprussia.ru"],
                        pricing=dict(purchase_price_field="retail_price"),
                    ),
                    refresh_interval_hours=168 if code == RETAIL else 0,
                    refresh_weekday=5,
                    refresh_time="03:00" if clock == "Europe/Moscow" else "00:00",
                )
                values["next_refresh_at"] = next_check(values, now(), zone)
                await conn.execute(insert(sources).values(**values))
                await log(
                    conn,
                    "source_update",
                    "bootstrap",
                    "succeeded",
                    supplier_id=sid,
                    source_id=ids[code],
                )
            job_id = uuid4()
            await repository.queue_job(conn, job_id, ids[RETAIL], "bootstrap")
        return dict(supplier_id=sid, source_id=ids[RETAIL], spares_id=ids[SPARES], job_id=job_id)


async def status(repository: JobRepository) -> list[dict]:
    query = (
        select(
            sources.c.id,
            sources.c.code,
            sources.c.supplier_id,
            sources.c.last_checked_at,
            sources.c.next_refresh_at,
            sources.c.last_error,
            sources.c.config["cnp_status"].label("series"),
            price_lists.c.price_date,
            price_lists.c.accepted_at,
            price_lists.c.summary,
        )
        .outerjoin(
            price_lists, (price_lists.c.source_id == sources.c.id) & price_lists.c.is_current
        )
        .where(sources.c.adapter == "cnp")
        .order_by(sources.c.code)
    )
    async with repository.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(query)).mappings()]
