# migrations/env.py
"""Применение миграций через настройки проекта."""

import asyncio

from alembic import context

from app.infrastructure.database.connection import database
from app.infrastructure.database.schema import metadata
from app.settings import Settings


def run(connection):
    context.configure(connection=connection, target_metadata=metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def online() -> None:
    engine = database(Settings())
    try:
        async with engine.connect() as conn:
            await conn.run_sync(run)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
