# app/application/specification_name_matching.py
"""Извлечение структурированных параметров и проверка кандидатов по предложениям."""

import json
from collections import defaultdict
from time import monotonic

from app.application.timing import timed
from app.domain.metallservis_matching import tube_filter
from app.domain.specification_candidates import search_terms
from app.domain.specification_grounding import grounded, valid_shape
from app.domain.specification_inputs import prepare
from app.domain.specification_profiles import plan
from app.domain.specification_strategies import expansion
from app.domain.specification_technical import technical_plan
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
            structural = (
                not isinstance(props, list)
                or len(props) > 80
                or any(not valid_shape(p) for p in props)
            )
            facts, errors = grounded(
                row, props if isinstance(props, list) and len(props) <= 80 else []
            )
            if structural and not errors:
                errors.append("Нарушена структура списка характеристик")
        results[i] = {
            "raw": entries,
            "proposals": facts,
            "errors": errors,
            "unexpected_ids": extra,
            "structural": structural,
        }
    return results


def reuse_extraction(rows: list[dict], previous: dict, cache: dict) -> None:
    """Повторно проверяем только ответы модели, без кандидатов и решений прежнего задания."""
    for row in rows:
        key = str(row["row_id"])
        saved = previous.get(key, {})
        attempts = saved.get("attempts", [])
        if (
            key in cache
            or saved.get("status") != "extracted"
            or len(attempts) != 1
            or attempts[0].get("finish") != "stop"
        ):
            continue
        result = check_response({"items": attempts[0].get("raw")}, [row])[row["row_id"]]
        if result["structural"] or result["unexpected_ids"] or not result["proposals"]:
            continue
        prepared = prepare(row, result["proposals"])
        cache[key] = {
            **prepared,
            "attempts": [
                dict(
                    batch=[row["row_id"]],
                    finish="stop",
                    seconds=0,
                    usage={},
                    raw=result["raw"],
                    errors=result["errors"],
                    category="validation" if result["errors"] else "ok",
                    cached=True,
                )
            ],
            "status": "extracted" if prepared["characteristics"] else "empty",
        }


def validate_features(content, expected):
    return {i: v for i, v in check_response(content, expected).items() if not v["errors"]}


def query_text(row: dict, feature: dict) -> str:
    """Условия без строгой типизации участвуют в текстовом канале."""
    terms = [row["name"][:4096], (row.get("brand") or "")[:512]]
    terms.extend(f["original_name"] + " " + f["display_value"] for f in feature["characteristics"])
    terms.extend(f["search_hint"] for f in feature["characteristics"] if f.get("search_hint"))
    terms.extend(
        f["name"]
        for f in feature["characteristics"]
        if f.get("alias_id") and f.get("resolution") != "general"
    )
    return " ".join(dict.fromkeys(terms)).strip()[:6144]


def search_plans(row: dict, feature: dict) -> dict:
    words = search_terms(row, feature["verified"])
    if geometry := tube_filter(row):
        words[1]["metallservis_tube"] = geometry
    # Для свободного текста не нужен отдельный запрос и не требуется расширять выборку.
    hints = words[1]["hints"]
    for fact in feature["characteristics"]:
        if "comparison" not in fact["usage"]:
            for term in (fact["value"], fact["evidence"]):
                if 2 <= len(term) <= 128 and term not in hints:
                    hints.append(term)
    plans = {"": words}
    if feature["profile"]:
        plans = {"": plan(row, feature["profile"]), ":words": words}
    if kind := feature["family"]:
        plans[":technical"] = technical_plan(row, kind, feature["requirements"])
    if row.get("explicit_article"):
        # Модель из C — текстовая опора, не ещё один запрос к индексу артикулов.
        return {key: ([], params) for key, (_, params) in plans.items()}
    return plans


class SpecificationNames:
    def __init__(self, models, index, catalog, settings):
        self.models, self.index, self.catalog, self.settings = models, index, catalog, settings

    @timed
    async def extract(self, rows, cache, save):
        """Вызывается на представителях уникальных входов. В кеше только завершённые строки."""
        pending = [row for row in rows if str(row["row_id"]) not in cache]
        partial = {}

        async def part(batch, correction=None):
            request_rows = [dict(r, correction=correction) for r in batch] if correction else batch
            start = monotonic()
            try:
                response = await self.models.extract([model_row(r) for r in request_rows])
            except (SearchUnavailable, TimeoutError):
                response = {"finish": "unavailable", "message": "Сервис извлечения недоступен"}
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
                facts = result["proposals"]
                attempt = {
                    "batch": [r["row_id"] for r in batch],
                    "finish": response.get("finish"),
                    "seconds": elapsed,
                    "usage": response.get("usage", {}),
                    "raw": result["raw"],
                    "errors": result["errors"],
                    "failure": "service"
                    if unavailable
                    else "structure"
                    if content is None
                    else "row_id"
                    if len(result["raw"]) != 1
                    else "structure"
                    if structural
                    else None,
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
                previous, history = partial.pop(k, ([], []))
                history.append(attempt)
                if structural and not unavailable and not correction:
                    partial[k] = (facts, history)
                    failed.append(row)
                    continue
                prepared = prepare(row, previous + facts)
                cache[k] = {
                    **prepared,
                    "attempts": history,
                    "status": "error"
                    if structural
                    else "extracted"
                    if prepared["characteristics"]
                    else "empty",
                }
            await save()
            if failed:
                # Сохраняем завершённые строки, а причину единственного повтора меняем явно.
                for i in range(0, len(failed), max(1, len(batch) // 2)):
                    await part(
                        failed[i : i + max(1, len(batch) // 2)],
                        "В предыдущем ответе отсутствовала строка, нарушена структура или ответ оборван. Верни все перечисленные row_id и массив объектов characteristics.",
                    )

        size = self.settings.spec_vlm_batch
        for i in range(0, len(pending), size):
            await part(pending[i : i + size])

    async def _active_vectors(
        self,
        collection: str,
        vectors: list[list[float]],
        cards: dict[str, dict],
        ranked: list[list[tuple[str, float]]],
    ) -> None:
        """Добираем соседей только для неполных строк, сохраняя порядок и оценки Qdrant."""
        limit = self.settings.spec_top_k
        pending = list(range(len(vectors)))
        offset, size = 0, limit
        seen = [set() for _ in vectors]
        while pending:
            pages = await self.index.search(
                collection, [vectors[i] for i in pending], size, offset=offset
            )
            # В индексе допустимы ещё не обновлённые точки. Проверка всегда в PostgreSQL.
            ids = {pid for page in pages for pid, _ in page} - cards.keys()
            if ids:
                cards.update(await self.catalog.cards(ids, structured=True))
            refill = []
            for i, page in zip(pending, pages, strict=True):
                previous = len(seen[i])
                for pid, score in page:
                    if pid in seen[i]:
                        continue
                    seen[i].add(pid)
                    if pid in cards:
                        ranked[i].append((pid, score))
                        if len(ranked[i]) == limit:
                            break
                if len(ranked[i]) < limit and len(page) == size and len(seen[i]) > previous:
                    refill.append(i)
            pending = refill
            offset += size
            size = min(size * 2, 512)

    @timed
    async def match(self, rows, features, collection):
        results = {}
        batch = self.settings.spec_embedding_batch
        for i in range(0, len(rows), batch):
            selected = [r for r in rows[i : i + batch] if str(r["row_id"]) in features]
            if not selected:
                continue
            plans, texts = {}, []
            for row in selected:
                k = str(row["row_id"])
                feature = features[k]
                if "characteristics" not in feature:
                    feature.update(prepare(row, []))
                text = query_text(row, feature)
                texts.append(text)
                branches = search_plans(row, feature)
                plans.update({k + suffix: branch for suffix, branch in branches.items()})
                feature["query"] = {
                    **feature.get("query", {}),
                    "embedding": text if collection else None,
                    "branches": {
                        suffix.lstrip(":") or "primary": {"codes": codes, **params}
                        for suffix, (codes, params) in branches.items()
                    },
                }
            ranked = [[] for _ in selected]
            cards = {}
            if collection:
                try:
                    vectors = await self.models.embed(texts)
                    await self._active_vectors(collection, vectors, cards, ranked)
                except (SearchUnavailable, TimeoutError):
                    # Отказ на дозагрузке не должен оставлять случайную часть top-k
                    # в ранжировании, которое теперь опирается на локальный каталог.
                    ranked = [[] for _ in selected]
                    collection = None
                    for row in selected:
                        features[str(row["row_id"])]["vector_error"] = True
            try:
                found = await self.catalog.additional_candidates(plans)
            except (SearchUnavailable, TimeoutError):
                if not any(ranked):
                    raise
                found = {}
                for row in selected:
                    features[str(row["row_id"])]["catalog_error"] = True
            additional = {}
            for row, vec in zip(selected, ranked, strict=True):
                k = str(row["row_id"])
                channels = {
                    suffix: found.get(k + suffix, []) for suffix in ("", ":words", ":technical")
                }
                if hints := features[k].get("hint_products"):
                    channels[":punctuation"] = hints
                additional[k] = list(dict.fromkeys(pid for ids in channels.values() for pid in ids))
                features[k]["channels"] = {
                    "vector": len(vec),
                    "primary": len(channels[""]),
                    "words": len(channels[":words"]),
                    "technical": len(channels[":technical"]),
                }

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
                    pool = candidates if previous else fresh
                    choice, report = evaluate(
                        row, features[k], [pair for pair in pool if pair[0] in cards], cards
                    )
                    features[k]["candidates"] = report
                    features[k]["searched"] = True
                    if attempt and not choice:
                        results.pop(k, None)
                    if choice:
                        results[k] = choice
                    if (
                        not attempt
                        and not features[k]["profile"]
                        and (strategy := expansion(row, features[k]["verified"]))
                    ):
                        retry[k] = ([], strategy)
                        features[k]["query"]["branches"]["expanded"] = strategy
                        features[k]["expanded_groups"] = strategy["groups"]
                try:
                    additional = await self.catalog.additional_candidates(retry) if retry else {}
                except (SearchUnavailable, TimeoutError):
                    for k in retry:
                        features[k]["catalog_error"] = True
                    break
        return results


def model_row(row):
    """Предел касается только текста запроса, исходный документ сохраняется целиком."""
    return {
        **row,
        **{
            k: (row.get(k) or "")[:limit]
            for k, limit in (("name", 4096), ("article", 512), ("brand", 512), ("note", 1024))
            if k in row
        },
    }


def search_key(row):
    # Даже различие знака или исходной цитаты существенно. Количество на извлечение не влияет.
    return tuple(
        row.get(k) or "" for k in ("name", "unit", "brand", "article", "note", "article_warning")
    )
