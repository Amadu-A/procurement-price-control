# app/application/catalog_enrichment.py
"""Один пакет существующего worker. Во время вывода модели соединение БД свободно."""

import asyncio
from collections import Counter
from time import monotonic

from app.application.specification_name_matching import SearchUnavailable
from app.domain import catalog_characteristics_extractor as catalog


class CatalogEnrichment:
    def __init__(self, store, models, settings):
        self.store, self.models, self.s = store, models, settings

    async def step(self):
        claim = await self.store.claim()
        if not claim:
            return False
        job, items = claim
        rows, pending, ready = [], {}, {}
        for pid, item in items.items():
            if not item or catalog.current(item):
                ready[pid] = ("skipped", None)
                continue
            row = catalog.catalog_row(len(rows), item["fields"])
            result = catalog.prepare(row, item, getattr(self.s, "spec_vlm_model", None))
            if result is not None:
                ready[pid] = ("enriched" if result["facts"] else "empty", result)
                continue
            pending[len(rows)] = pid
            rows.append(row)
        metrics = {
            "sent": len(rows),
            # Только реально отправляемые строки. Повторы и разные предложения
            # общей карточки учитываются по источнику конкретного предложения.
            "sent_by_source": dict(
                Counter(
                    str(items[pid]["source_id"])
                    for pid in pending.values()
                    if items[pid].get("source_id")
                )
            ),
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "incomplete": 0,
        }
        start = monotonic()
        if rows:
            metrics["requests"] = 1
            try:
                async with asyncio.timeout(self.s.catalog_vlm_timeout):
                    reply = await self.models.extract_catalog(rows)
            except asyncio.CancelledError:
                await self.store.interrupted(job, metrics)
                raise
            except (SearchUnavailable, TimeoutError) as exc:
                await self.store.unavailable(
                    job,
                    str(exc) or "Истекло время запроса к shared VLM",
                    round(monotonic() - start, 3),
                    metrics,
                )
                return True
            usage = reply["usage"]
            metrics.update(
                finish=reply["finish"],
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                response_bytes=len(reply["content"].encode()),
            )
            for row, answer in catalog.answers(rows, reply):
                pid = pending[row["row_id"]]
                if answer is None:
                    ready[pid] = ("retry", "Нет полного однозначного ответа")
                    metrics["incomplete"] += 1
                else:
                    data = catalog.validate(
                        row, items[pid], answer, getattr(self.s, "spec_vlm_model", None)
                    )
                    ready[pid] = ("enriched" if data["facts"] else "empty", data)
        metrics["seconds"] = round(monotonic() - start, 3)
        await self.store.save(job, items, ready, metrics)
        return True
