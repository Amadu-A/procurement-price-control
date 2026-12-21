# app/infrastructure/database/fiztech.py
"""Отбор действующих исполнений ФИЗТЕХ в локальном каталоге."""

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, insert, or_, select, update

from app.domain.source_schedule import next_check
from app.infrastructure.database.active_offers import active_offer
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    offers,
    price_lists,
    products,
    sources,
    suppliers,
    versions,
)


def named_products(text: str) -> Select | None:
    """Слова одного обозначения могут разделяться уточнениями из шапки таблицы."""
    words = re.findall(r"[\wØø]+(?:[-‐‑–—−][а-яА-Яa-zA-Z0-9]+)*", text)
    if not 2 <= len(words) <= 16 or not any(
        re.search(r"[а-яё]|^dn", w, re.I) and re.search(r"\d", w) for w in words
    ):
        return None
    # Выполняем регулярные выражения только по трём сериям, не по всем предложениям БД.
    items = (
        select(offers.c.product_id, offers.c.original_name)
        .select_from(
            offers.join(sources, sources.c.id == offers.c.source_id)
            .join(suppliers, suppliers.c.id == offers.c.supplier_id)
            .join(products, products.c.id == offers.c.product_id)
        )
        .where(
            sources.c.adapter == "fiztech",
            sources.c.code != "fiztech-thermometers",
            active_offer(),
        )
        .cte()
        .prefix_with("MATERIALIZED")
    )
    tests = []
    for word in words:
        # Каждый предикат ищет целое слово. Штатный поиск по подстроке остаётся отдельным.
        pattern = re.sub(r"[-‐‑–—−]", r"[-‐‑–—−]", word)
        if re.fullmatch(r"\d+[-‐‑–—−]\d+", word):
            pattern = pattern.replace("[-‐‑–—−]", " *[-‐‑–—−] *")
        tests.append(items.c.original_name.op("~*")(rf"\m{pattern}\M"))
    return select(items.c.product_id).where(*tests)


def thermometer_products(query: dict) -> Select:
    """Проекция идентификаторов карточек. Уточнение опций и сносок выполняется в расчёте."""
    data = versions.c.source_terms["thermo"]
    fields = ("model", "ip", "diameter_mm", "axis", "stem", "orientation", "sleeve_material")
    requested = {k: query[k] for k in fields if k in query}
    stmt = (
        select(offers.c.product_id)
        .select_from(
            offers.join(sources, sources.c.id == offers.c.source_id)
            .join(suppliers, suppliers.c.id == offers.c.supplier_id)
            .join(products, products.c.id == offers.c.product_id)
            .join(versions, versions.c.id == offers.c.current_version_id)
        )
        .where(
            sources.c.adapter == "fiztech",
            sources.c.code == "fiztech-thermometers",
            active_offer(),
            data.contains(requested),
        )
        .correlate(None)
    )
    if (length := query.get("length_mm")) is not None:
        stmt = stmt.where(
            data["length_min_mm"].as_integer() <= length,
            data["length_max_mm"].as_integer() >= length,
        )
    return stmt


INN = "7017262078"
LEGAL = "Акционерное общество «Производственное объединение Физтех»"
SITE = "https://www.fiztech.ru/"
SERIES = {
    "fiztech-gauges": "Манометры ФТ",
    "fiztech-thermometers": "Термометры ФТ",
    "fiztech-equipment": "Дополнительное оборудование ФТ",
    "fiztech-spares": "ЗИП ФТ",
}


async def _schedule(conn, zone: str) -> dict:
    reference = (
        (
            await conn.execute(
                select(
                    sources.c.refresh_interval_hours,
                    sources.c.refresh_time,
                    sources.c.refresh_weekday,
                )
                .join(suppliers)
                .where(
                    suppliers.c.slug == "santech",
                    sources.c.code == "main",
                    sources.c.enabled,
                    sources.c.refresh_interval_hours > 0,
                )
            )
        )
        .mappings()
        .first()
    )
    if reference:
        return dict(reference)
    today = datetime.now(UTC)
    saturday = (today + timedelta(days=(5 - today.weekday()) % 7)).replace(hour=5, minute=0)
    local = saturday.astimezone(ZoneInfo(zone))
    return dict(
        refresh_interval_hours=168,
        refresh_time=local.strftime("%H:%M"),
        refresh_weekday=local.weekday(),
    )


async def register(repository, zone: str) -> UUID:
    """Регистрация и постановка новых серий в очередь в одной транзакции."""
    async with repository.engine.begin() as conn:
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/fiztech"))))
        known = (
            (
                await conn.execute(
                    select(sources)
                    .where(or_(sources.c.code.in_(SERIES), sources.c.adapter == "fiztech"))
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        candidates = (
            (
                await conn.execute(
                    select(suppliers)
                    .where(
                        or_(
                            suppliers.c.inn == INN,
                            suppliers.c.slug == "fiztech",
                            suppliers.c.name.ilike("%физтех%"),
                            suppliers.c.legal_name.ilike("%физтех%"),
                            suppliers.c.id.in_([r["supplier_id"] for r in known]),
                        )
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        if len(candidates) > 1 or any(
            r["inn"] not in (INN, None, "") or r["archived_at"] for r in candidates
        ):
            raise Conflict("Конфликт поставщиков ФИЗТЕХ. Проверьте ИНН, привязки и архив.")
        if candidates:
            current = candidates[0]
            sid = current["id"]
            if current["inn"] != INN and not known:
                raise Conflict("ФИЗТЕХ найден только по названию. Уточните ИНН перед подключением.")
            if not current["inn"] or not current["legal_name"] or not current["website_url"]:
                await conn.execute(
                    update(suppliers)
                    .where(suppliers.c.id == sid)
                    .values(
                        inn=INN,
                        legal_name=current["legal_name"] or LEGAL,
                        website_url=current["website_url"] or SITE,
                    )
                )
        else:
            sid = uuid4()
            await conn.execute(
                insert(suppliers).values(
                    id=sid,
                    slug="fiztech",
                    name="ФИЗТЕХ",
                    inn=INN,
                    kpp="701701001",
                    legal_name=LEGAL,
                    website_url=SITE,
                )
            )
        existing = {r["code"]: r for r in known}
        if existing.keys() - SERIES.keys():
            raise Conflict("Неизвестный ключ серии ФИЗТЕХ")
        schedule = await _schedule(conn, zone)
        for code, name in SERIES.items():
            previous = existing.get(code)
            if previous and previous["adapter"] == "fiztech":
                continue
            if previous and (
                previous["adapter"] != "generic"
                or previous["kind"] != "xlsx"
                or previous["url"] not in (None, SITE + "price/")
                or previous["auth_required"]
            ):
                raise Conflict(f"Несовместимый профиль серии {code}")
            hosts = ["fiztech.ru", "www.fiztech.ru"]
            config = {
                "allowed_hosts": hosts,
                "respect_robots_txt": False,
                "robots_exempt_hosts": hosts,
                **(previous["config"] if previous else {}),
                "parser": "fiztech_pdf",
                "fiztech_series": code.removeprefix("fiztech-"),
                "structured_only": True,
                "pricing": {"purchase_price_field": "retail_price"},
            }
            values = dict(adapter="fiztech", url=SITE + "price/", config=config, full_catalog=True)
            if previous:
                await conn.execute(
                    update(sources)
                    .where(sources.c.id == previous["id"])
                    .values(**values, revision=sources.c.revision + 1)
                )
                continue
            ident = uuid4()
            await conn.execute(
                insert(sources).values(
                    id=ident,
                    supplier_id=sid,
                    code=code,
                    name=name,
                    kind="xlsx",
                    enabled=True,
                    **values,
                    **schedule,
                    next_refresh_at=next_check(schedule, datetime.now(UTC), zone),
                )
            )
            await repository.queue_job(conn, uuid4(), ident, "bootstrap")
        return sid


async def saved(conn, source_id: UUID, rollback: bool):
    current = (
        select(price_lists.c.sha256)
        .where(price_lists.c.source_id == source_id, price_lists.c.is_current)
        .scalar_subquery()
    )
    stmt = select(price_lists).where(
        price_lists.c.source_id == source_id, price_lists.c.path.is_not(None)
    )
    stmt = stmt.where(price_lists.c.sha256 != current if rollback else price_lists.c.is_current)
    return (
        (await conn.execute(stmt.order_by(price_lists.c.accepted_at.desc()).limit(1)))
        .mappings()
        .first()
    )


async def replay(container, code: str, action: str) -> UUID:
    """Только доверенная CLI может выбрать для отката предыдущий сохранённый PDF."""
    if code not in SERIES or action not in {"rollback", "reparse"}:
        raise Conflict("Неизвестная операция ФИЗТЕХ")
    async with container.jobs.engine.connect() as conn:
        source_id = await conn.scalar(
            select(sources.c.id).where(sources.c.adapter == "fiztech", sources.c.code == code)
        )
        record = await saved(conn, source_id, action == "rollback")
    if not record:
        raise Conflict("Запрошенный оригинал серии ещё не сохранён")
    ident = uuid4()
    path = container.storage.staging(ident)
    try:
        if not await container.import_store.restore_file(record, path):
            raise Conflict("Не подтверждена контрольная сумма оригинала")
        return await container.jobs.enqueue(
            source_id,
            "fiztech-" + action,
            job_id=ident,
            filename=record["filename"],
            request_sha256=record["sha256"],
            received_at=record["received_at"],
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
