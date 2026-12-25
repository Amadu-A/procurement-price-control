# app/infrastructure/database/adl_rates.py
"""Курс на московский день оценки. На чтении сети нет."""

import asyncio
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.infrastructure.database.schema import adl_rates, sources
from app.infrastructure.sources.adl.rates import fetch_eur


def today() -> date:
    return datetime.now(ZoneInfo("Europe/Moscow")).date()


async def rate_for(conn, day: date) -> dict | None:
    return await conn.scalar(select(adl_rates.c.rate).where(adl_rates.c.day == day))


async def ensure_rate(engine, timeout: int) -> dict | None:
    day = today()
    async with engine.begin() as conn:
        current = await rate_for(conn, day)
        if current or not await conn.scalar(
            select(sources.c.id)
            .where(
                (sources.c.adapter == "adl") | (sources.c.config["parser"].astext == "gazovik_xlsx")
            )
            .limit(1)
        ):
            return current
        await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext("procurement/adl/eur"))))
        if current := await rate_for(conn, day):
            return current
        amount, effective, url = await asyncio.to_thread(fetch_eur, day, timeout)
        rate = dict(day=day.isoformat(), effective=effective.isoformat(), eur=str(amount), url=url)
        await conn.execute(insert(adl_rates).values(day=day, rate=rate).on_conflict_do_nothing())
        return rate
