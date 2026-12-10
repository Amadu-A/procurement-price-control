# app/application/specification_name_matching.py
"""Извлечение структурированных параметров и проверка кандидатов по предложениям."""

import json
from collections import defaultdict
from time import monotonic

from app.application.timing import timed
from app.domain.specification_characteristic_matching import canonical
from app.domain.specification_evidence import validate_row
from app.domain.structured_matching import evaluate


class SearchUnavailable(RuntimeError):
    """Поисковая зависимость временно недоступна или несовместима."""


def check_response(content, expected):
    src = {r["row_id"]: r for r in expected}
    by_id = defaultdict(list)
    if (
        isinstance(content, dict)
        and set(content) == {"items"}
        and isinstance(content["items"], list)
    ):
        for entry in content["items"]:
            if isinstance(entry, dict) and type(entry.get("row_id")) is int:
                by_id[entry["row_id"]].append(entry)
    extra = sorted(by_id.keys() - src.keys())
    results = {}
    for i, row in src.items():
        entries = by_id[i]
        if len(entries) != 1 or set(entries[0]) != {"row_id", "characteristics"}:
            facts, errors = [], ["Пропущен, повторён или некорректен row_id"]
        else:
            facts, errors = validate_row(row, entries[0]["characteristics"])
        results[i] = {"raw": entries, "verified": facts, "errors": errors, "unexpected_ids": extra}
    return results


def validate_features(content, expected):
    return {i: v for i, v in check_response(content, expected).items() if not v["errors"]}


class SpecificationNames:
    def __init__(self, models, index, catalog, settings):
        self.models, self.index, self.catalog, self.settings = models, index, catalog, settings

    @timed
    async def extract(self, rows, cache, save):
        history = defaultdict(list)

        async def part(batch, retry=False):
            start = monotonic()
            response = await self.models.extract(batch)
            try:
                content = json.loads(response["content"]) if response["finish"] == "stop" else None
            except (KeyError, ValueError, TypeError):
                content = None
            checked = check_response(content, batch)
            failed = []
            for row in batch:
                i = row["row_id"]
                result = checked[i]
                history[i].append(
                    {
                        "raw": result["raw"],
                        "errors": result["errors"],
                        "unexpected_ids": result["unexpected_ids"],
                        "finish": response.get("finish"),
                        "usage": response.get("usage", {}),
                        "seconds": round(monotonic() - start, 3),
                        "batch": [r["row_id"] for r in batch],
                        **(
                            {"invalid_response": str(response.get("content", ""))[:65536]}
                            if content is None
                            else {}
                        ),
                    }
                )
                if result["errors"] and (len(batch) > 1 or not retry):
                    failed.append(row)
                    continue
                verified = result["verified"]
                cache[str(i)] = {
                    "verified": verified,
                    "attempts": history[i],
                    "status": "extracted" if verified else "error" if result["errors"] else "empty",
                }
            await save()
            if failed:
                size = max(1, min(len(failed), len(batch) // 2))
                for off in range(0, len(failed), size):
                    await part(failed[off : off + size], True)

        pending = [r for r in rows if str(r["row_id"]) not in cache]
        size = self.settings.spec_vlm_batch
        for i in range(0, len(pending), size):
            await part(pending[i : i + size])

    @timed
    async def match(self, rows, features, collection):
        results = {}
        batch = self.settings.spec_embedding_batch
        for i in range(0, len(rows), batch):
            selected = [
                r for r in rows[i : i + batch] if features.get(str(r["row_id"]), {}).get("verified")
            ]
            if not selected:
                continue
            texts = [
                " ".join(
                    dict.fromkeys(
                        [
                            r["name"],
                            r["brand"],
                            *(f["evidence"] for f in features[str(r["row_id"])]["verified"]),
                        ]
                    )
                ).strip()
                for r in selected
            ]
            vectors = await self.models.embed(texts)
            ranked = await self.index.search(collection, vectors, self.settings.spec_top_k)
            cards = await self.catalog.cards(
                {k for result in ranked for k, _ in result}, structured=True
            )
            for row, candidates in zip(selected, ranked, strict=True):
                k = str(row["row_id"])
                choice, report = evaluate(row, features[k], candidates, cards)
                features[k]["candidates"] = report
                if choice:
                    results[k] = choice
        return results


def search_key(row):
    return tuple(canonical(row[k]) for k in ("name", "unit", "brand", "article", "note"))
