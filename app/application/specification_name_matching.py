# app/application/specification_name_matching.py
"""Извлечение структурированных параметров и проверка кандидатов по предложениям."""

import json
import re
from collections import defaultdict
from time import monotonic

from app.application.timing import timed
from app.domain.characteristics import dictionary
from app.domain.energy_request import request as energy_request
from app.domain.kpsr_request import request as valve_request
from app.domain.specification_candidates import search_terms
from app.domain.specification_characteristic_matching import canonical
from app.domain.specification_evidence import validate_row
from app.domain.specification_profiles import plan, profile
from app.domain.specification_strategies import expansion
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
            structural = True
            facts, errors = [], ["Пропущен, повторён или некорректен row_id"]
        else:
            props = entries[0]["characteristics"]
            structural = not isinstance(props, list) or (
                isinstance(props, list) and any(not isinstance(p, dict) for p in props)
            )
            facts, errors = validate_row(row, props)
        results[i] = {
            "raw": entries,
            "verified": facts,
            "errors": errors,
            "unexpected_ids": extra,
            "structural": structural,
        }
    return results


def validate_features(content, expected):
    return {i: v for i, v in check_response(content, expected).items() if not v["errors"]}


def fully_described(row, facts):
    """Пропускает VLM, когда грамматики покрыли всю существенную часть исходного текста."""
    if row.get("article") or row.get("brand") or not facts:
        return False
    covered = row["name"]
    for fact in sorted(facts, key=lambda f: -len(f["evidence"])):
        covered = covered.replace(fact["evidence"], " ")
    # Тип установки кабеля сам по себе не меняет явно заданную конструкцию.
    roles = {dictionary().definitions[f["name"]].get("role") for f in facts}
    if {"cable_mark", "cores", "section"} <= roles:
        covered = re.sub(
            r"\((?:питание|датчики (?:температуры|расхода и давления))\)", " ", covered, flags=re.I
        )
    return (
        len(roles) > 1
        and not re.search(r"\w", covered)
        and row.get("note", "").strip().casefold() in {"", "уточнить при монтаже"}
    )


class SpecificationNames:
    def __init__(self, models, index, catalog, settings):
        self.models, self.index, self.catalog, self.settings = models, index, catalog, settings

    @timed
    async def extract(self, rows, cache, save):
        pending = []
        for row in rows:
            k = str(row["row_id"])
            if k in cache:
                continue
            if explicit := valve_request(row) or energy_request(row):
                cache[k] = {"verified": explicit[1], "attempts": [], "status": "extracted"}
                continue
            facts, _ = validate_row(row, [])
            if profile(row) or fully_described(row, facts):
                cache[k] = {
                    "verified": facts,
                    "attempts": [],
                    "status": "extracted",
                    "profile": profile(row),
                }
            else:
                pending.append(row)
        await save()

        async def part(batch, correction=None):
            request_rows = [dict(r, correction=correction) for r in batch] if correction else batch
            start = monotonic()
            try:
                response = await self.models.extract(request_rows)
            except SearchUnavailable as exc:
                response = {"finish": "unavailable", "message": str(exc)}
            try:
                content = (
                    json.loads(response["content"]) if response.get("finish") == "stop" else None
                )
            except (KeyError, ValueError, TypeError):
                content = None
            elapsed = round(monotonic() - start, 3)
            results = check_response(content, batch)
            failed = []
            for row in batch:
                k = str(row["row_id"])
                result = results[row["row_id"]]
                structural = result["structural"]
                unavailable = response.get("finish") == "unavailable"
                facts = result["verified"]
                if structural:
                    fallback, _ = validate_row(row, [])
                    facts = list(
                        {(f["name"], f["value"], f["unit"]): f for f in fallback + facts}.values()
                    )
                if correction:
                    combined = cache.get(k, {}).get("verified", []) + facts
                    facts = list({(f["name"], f["value"], f["unit"]): f for f in combined}.values())
                attempt = {
                    "batch": [r["row_id"] for r in batch],
                    "finish": response.get("finish"),
                    "seconds": elapsed,
                    "usage": response.get("usage", {}),
                    "raw": result["raw"],
                    "errors": result["errors"],
                    "unexpected_ids": result["unexpected_ids"],
                    "category": "service"
                    if unavailable
                    else "structure"
                    if structural
                    else "validation"
                    if result["errors"]
                    else "ok"
                    if facts
                    else "incomplete",
                    "retry": bool(correction),
                }
                if unavailable:
                    attempt["error"] = response["message"]
                elif content is None:
                    attempt["invalid_response"] = str(response.get("content", ""))[:65536]
                history = cache.get(k, {}).get("attempts", [])
                cache[k] = {
                    "verified": facts,
                    "attempts": [*history, attempt],
                    "status": "extracted" if facts else "error" if result["errors"] else "empty",
                }
                if structural and not unavailable and not correction:
                    failed.append(row)
            if failed:
                # Сохраняем завершённые строки, а причину единственного повтора меняем явно.
                for i in range(0, len(failed), max(1, len(batch) // 2)):
                    await part(
                        failed[i : i + max(1, len(batch) // 2)],
                        "В предыдущем ответе отсутствовала строка, нарушена структура или ответ оборван. Верни все перечисленные row_id и массив объектов characteristics.",
                    )
            await save()

        size = self.settings.spec_vlm_batch
        for i in range(0, len(pending), size):
            await part(pending[i : i + size])

    @timed
    async def match(self, rows, features, collection):
        results = {}
        batch = self.settings.spec_embedding_batch
        for i in range(0, len(rows), batch):
            selected = [r for r in rows[i : i + batch] if str(r["row_id"]) in features]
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
            plans = {
                str(r["row_id"]): plan(r, p)
                if (p := profile(r))
                else search_terms(r, features[str(r["row_id"])]["verified"])
                for r in selected
            }
            additional = await self.catalog.additional_candidates(plans)
            cards = {}
            for attempt in range(2):
                if not additional:
                    break
                active = []
                for row, candidates in zip(selected, ranked, strict=True):
                    k = str(row["row_id"])
                    if k not in additional:
                        continue
                    seen = {pid for pid, _ in candidates}
                    more = [(pid, None) for pid in additional[k] if pid not in seen]
                    candidates.extend(more)
                    if not attempt or more:
                        active.append((row, k, candidates, more if attempt else candidates))
                ids = {pid for *_, group in active for pid, _ in group} - cards.keys()
                if ids:
                    cards.update(await self.catalog.cards(ids, structured=True))
                retry = {}
                for row, k, candidates, fresh in active:
                    previous = features[k].get("candidates", []) if attempt else []
                    # Не разрешаем расширению скрыть неоднозначность первой выдачи.
                    choice, report = evaluate(
                        row, features[k], candidates if previous else fresh, cards
                    )
                    features[k]["candidates"] = report
                    features[k]["searched"] = True
                    if attempt and not choice:
                        results.pop(k, None)
                    if choice:
                        results[k] = choice
                    if (
                        not attempt
                        and not profile(row)
                        and (strategy := expansion(row, features[k]["verified"]))
                    ):
                        retry[k] = ([], strategy)
                        features[k]["expanded_groups"] = strategy["groups"]
                additional = await self.catalog.additional_candidates(retry) if retry else {}
        return results


def search_key(row):
    return tuple(canonical(row[k]) for k in ("name", "unit", "brand", "article", "note"))
