# app/infrastructure/database/connection.py
"""Пул и общие типы доступа к PostgreSQL."""

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.settings import Settings


def database(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=3,
        connect_args={"timeout": 8, "command_timeout": settings.job_timeout_seconds},
    )


async def ping(connection: AsyncConnection) -> None:
    await connection.exec_driver_sql("SELECT 1")
