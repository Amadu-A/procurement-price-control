# app/application/offer_quote.py
"""Выборочная проверка цен существующего предложения через официальный API."""

import asyncio
from datetime import UTC, datetime


class RefreshOfferQuote:
    def __init__(self, store, get_quote) -> None:
        self.store = store
        self.get_quote = get_quote

    async def execute(self, job: dict, source: dict, progress) -> None:
        sku = await self.store.sku(source["id"], job["offer_id"])
        await progress(job, stage="Получение оптовой и розничной цен", sku=sku)
        product = await asyncio.to_thread(self.get_quote, source, sku)
        observed_at = datetime.now(UTC)
        await self.store.save(job, source, sku, product, observed_at)
