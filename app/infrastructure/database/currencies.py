# app/infrastructure/database/currencies.py
"""Общий снимок курсов на московскую дату. Сеть доступна только фоновой синхронизации."""

import asyncio
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.domain.currency import MOSCOW, today
from app.infrastructure.database.schema import currency_rates as rates
from app.infrastructure.database.schema import currency_sync as sync
from app.infrastructure.sources import cbr_rates as cbr

SOURCE = "CBR"


def interval() -> float:
    now = datetime.now(MOSCOW)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return min(60, max(1, (midnight - now).total_seconds()))


async def rate_for(conn, day: date) -> dict | None:
    """Чтение всего дня одним запросом. Денежные значения в снимке — строки."""
    stmt = select(rates).where(rates.c.source == SOURCE, rates.c.day == day)
    table = {}
    for row in (await conn.execute(stmt)).mappings():
        table[row["code"]] = dict(
            unit=str(row["unit_rate"]),
            nominal=row["nominal"],
            raw=str(row["raw_value"]) if row["raw_value"] is not None else None,
            effective=row["effective"].isoformat(),
            url=row["url"],
            received_at=row["received_at"].isoformat(),
            source=SOURCE,
        )
    if not table:
        return None
    data = dict(day=day.isoformat(), rates=table)
    # Старые документы АДЛ и платёжные снимки читают эти три поля.
    if eur := table.get("EUR"):
        data.update(eur=eur["unit"], effective=eur["effective"], url=eur["url"])
    return data


def missing(snapshot: dict | None) -> list[str]:
    return [k for k in cbr.CODES if k not in (snapshot or {}).get("rates", {})]


async def request_day(conn, day: date) -> None:
    """Пробел в архиве заполняет тот же worker. Повтор не сбрасывает задержку."""
    if day > today():
        raise ValueError("Будущий курс не запрашивается")
    await conn.execute(insert(sync).values(day=day).on_conflict_do_nothing())


async def status(engine, day: date, *, request: bool = False) -> dict:
    async with engine.begin() as conn:
        result = await rate_for(conn, day)
        if request and missing(result):
            await request_day(conn, day)
        state = (
            (
                await conn.execute(
                    select(*(c for c in sync.c if c.name != "bulletin")).where(sync.c.day == day)
                )
            )
            .mappings()
            .one_or_none()
        )
        return dict(day=day, missing=missing(result), snapshot=result, sync=dict(state or {}))


async def _store(conn, day: date, bulletin: cbr.Bulletin, received: datetime) -> None:
    for code, quote in bulletin.quotes.items():
        stmt = insert(rates).values(
            source=SOURCE,
            day=day,
            code=code,
            effective=bulletin.effective,
            nominal=quote.nominal,
            raw_value=quote.value,
            unit_rate=quote.unit,
            received_at=received,
            url=bulletin.url,
        )
        # Для перенесённого EUR заполняем отсутствующие поля только при точном совпадении.
        await conn.execute(
            stmt.on_conflict_do_update(
                index_elements=[rates.c.source, rates.c.day, rates.c.code],
                set_=dict(nominal=quote.nominal, raw_value=quote.value),
                where=rates.c.nominal.is_(None)
                & (rates.c.unit_rate == quote.unit)
                & (rates.c.effective == bulletin.effective)
                & (rates.c.url == bulletin.url),
            )
        )


async def _expand_saved(conn, day: date, current: dict) -> dict:
    """Дополняет прежний снимок USD/EUR из того же XML без сетевого запроса."""
    if len(current["rates"]) > len(cbr.CODES):
        return current
    saved = (
        await conn.execute(
            select(sync.c.bulletin, sync.c.digest, sync.c.checked_at).where(sync.c.day == day)
        )
    ).one_or_none()
    if not saved or not saved.bulletin or not saved.checked_at:
        return current
    try:
        doc = cbr.parse(saved.bulletin, day, current["rates"]["USD"]["url"])
    except SourceFormatError:
        return current
    if doc.digest != saved.digest or not (doc.quotes.keys() - current["rates"].keys()):
        return current
    await _store(conn, day, doc, saved.checked_at)
    return await rate_for(conn, day)


async def ensure_rate(engine, timeout: int, day: date | None = None) -> dict | None:
    day = day or today()
    if day > today():
        raise ValueError("Будущий курс не запрашивается")
    async with engine.begin() as conn:
        locked = await conn.scalar(
            select(
                func.pg_try_advisory_xact_lock(func.hashtext("procurement/cbr"), day.toordinal())
            )
        )
        current = await rate_for(conn, day)
        if not locked:
            return current
        key = sync.c.day == day
        if not missing(current):
            await conn.execute(
                update(sync)
                .where(key, sync.c.retry_at.is_not(None))
                .values(retry_at=None, last_error=None)
            )
            return await _expand_saved(conn, day, current)
        await request_day(conn, day)
        state = (await conn.execute(select(sync.c.attempts, sync.c.retry_at).where(key))).one()
        if state.retry_at and state.retry_at > datetime.now(UTC):
            return current
        attempts = state.attempts + 1
        values = dict(attempts=attempts)
        try:
            bulletin = await asyncio.to_thread(cbr.fetch, day, timeout)
            await _store(conn, day, bulletin, datetime.now(UTC))
            values.update(digest=bulletin.digest, bulletin=bulletin.xml)
            current = await rate_for(conn, day)
            absent = missing(current)
            error = "Нет подтверждённого курса " + ", ".join(absent) if absent else None
        except (SourceAccessError, SourceFormatError, OSError, TimeoutError) as exc:
            error = f"ЦБ РФ недоступен или ответ повреждён ({type(exc).__name__})"
        now = datetime.now(UTC)
        # После трёх отложенных повторов — контроль доступности раз в шесть часов.
        delay = (5, 15, 60, 360)[min(attempts - 1, 3)]
        values.update(
            checked_at=now,
            last_error=error,
            retry_at=now + timedelta(minutes=delay) if error else None,
        )
        await conn.execute(update(sync).where(key).values(**values))
        return current


async def synchronize(engine, timeout: int) -> list[str]:
    """Сегодня в приоритете. За один проход обслуживаем не более одного архивного дня."""
    day = today()
    snapshot = await ensure_rate(engine, timeout, day)
    async with engine.connect() as conn:
        due = await conn.scalar(
            select(sync.c.day)
            .where(sync.c.day < day, sync.c.retry_at <= func.now())
            .order_by(sync.c.retry_at, sync.c.day)
            .limit(1)
        )
    if due:
        await ensure_rate(engine, timeout, due)
    return missing(snapshot)
