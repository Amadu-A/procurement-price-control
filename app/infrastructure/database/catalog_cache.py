# app/infrastructure/database/catalog_cache.py
"""Малый процессный кэш справочников. Ревизия меняется в транзакции записи PostgreSQL."""

import asyncio
from time import monotonic

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


class CatalogCache:
    def __init__(self, engine):
        self.engine = engine
        self.entries = {}
        self.locks = {}

    async def get(self, key, ttl, load):
        # Ключи фиксированы в репозитории, пользовательские параметры сюда не поступают.
        async with self.locks.setdefault(key, asyncio.Lock()):
            try:
                async with self.engine.connect() as conn:
                    revision = await conn.scalar(
                        text("SELECT revision FROM catalog_cache_revision WHERE singleton")
                    )
            except SQLAlchemyError:
                return await load()
            entry = self.entries.get(key)
            if entry and entry[0] == revision and entry[1] > monotonic():
                return entry[2]
            data = await load()
            self.entries[key] = (revision, monotonic() + ttl, data)
            return data
