# app/application/catalog_enrichment.py
"""Один пакет существующего worker. Во время вывода модели соединение БД свободно."""

import asyncio
from collections import Counter
from time import monotonic

from app.application.specification_name_matching import SearchUnavailable
from app.domain.catalog_enrichment import model_row, read_answer, validate_catalog_row
from app.domain.santech_facts import reconcile
from app.domain.santech_response import supplier_row
from app.domain.specification_grounding import valid_shape
from app.domain.zenon_facts import zenon_facts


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
            if (
                not item
                or (item.get("previous") or {}).get("hash") == item["hash"]
                and "stale" not in item["previous"]
                and not item["previous"].get("incomplete")
            ):
                ready[pid] = ("skipped", None)
                continue
            idx = len(rows)
            build = supplier_row if item.get("santech") else model_row
            rows.append(build(idx, item["fields"]))
            pending[idx] = pid
        metrics = {
            "sent": len(rows),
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
                await self.store.interrupted(job)
                raise
            except (SearchUnavailable, TimeoutError) as exc:
                await self.store.unavailable(
                    job,
                    str(exc) or "Истекло время запроса к shared VLM",
                    round(monotonic() - start, 3),
                )
                return True
            entries = read_answer(reply["content"])
            mapped = {}
            counts = Counter()
            for entry in entries:
                if isinstance(entry, dict) and type(entry.get("row_id")) is int:
                    idx = entry["row_id"]
                    if idx in pending:
                        mapped[idx] = entry
                        counts[idx] += 1
            usage = reply["usage"]
            metrics.update(
                finish=reply["finish"],
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                response_bytes=len(reply["content"].encode()),
            )
            for row in rows:
                idx = row["row_id"]
                proposals = mapped.get(idx, {}).get("characteristics")
                if counts[idx] != 1 or not isinstance(proposals, list) or len(proposals) > 80:
                    ready[pending[idx]] = ("retry", "Отсутствует полная уникальная позиция ответа")
                    metrics["incomplete"] += 1
                    continue
                if row.get("santech"):
                    if reply["finish"] not in ("length", "stop") or (
                        proposals and not any(valid_shape(v) for v in proposals)
                    ):
                        ready[pending[idx]] = ("retry", "Повреждён ответ по предложению")
                        metrics["incomplete"] += 1
                        continue
                    facts, issues = reconcile(row, proposals, items[pending[idx]])
                elif items[pending[idx]].get("zenon"):
                    facts, issues = zenon_facts(row, proposals, items[pending[idx]])
                else:
                    facts, issues = validate_catalog_row(row, proposals)
                # Сохраняем подтверждённые поля при частичной ошибке, повтор только при повреждении структуры.
                broken = any(
                    e.get("category") == "structure" for e in issues if isinstance(e, dict)
                )
                state = "retry" if broken else "enriched" if facts else "empty"
                ready[pending[idx]] = (state, dict(facts=facts, issues=issues))
                metrics["incomplete"] += int(broken)
        metrics["seconds"] = round(monotonic() - start, 3)
        await self.store.save(job, items, ready, metrics)
        return True
