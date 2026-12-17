# app/application/term_resolution.py
"""Пакетная проверка нераспознанных имён. Решение модели не подтверждает пригодность товара."""

import asyncio
import json
import logging
import re
from collections import Counter

from app.domain.characteristics import dictionary, key

logger = logging.getLogger(__name__)
GUARDS = (
    ("рабоч", "номиналь"),
    ("нагруз", "утеч"),
    ("высот", "ширин", "глубин", "длин", "толщин", "диаметр", "радиус"),
    ("вход", "выход"),
    ("створ", "двер"),
    ("рам", "стал"),
    ("материал", "покрыт", "толщин", "длин", "ширин", "высот", "глубин", "диаметр", "радиус"),
    ("изготовител", "бренд"),
    ("производител", "бренд"),
    ("переменн", "постоянн"),
    ("минималь", "максималь"),
)
SYMBOLS = re.compile(r"\b(?:ac|dc|н[оз]|min|max|без|не|[0-9]+)\b")


def version(settings):
    return "/".join(
        map(
            str,
            (
                settings.spec_embedding_model,
                settings.spec_vlm_model,
                2,
                settings.characteristic_low,
                settings.characteristic_high,
                settings.characteristic_gap,
                settings.characteristic_auto,
            ),
        )
    )


def incompatible(row, t):
    left = key(row["name"])
    right = key(t.name)
    if t.area and t.area != row["area"]:
        return "Другая область"
    if t.relation == "general":
        return "Это группировка"
    if row["scope"] and t.scope and key(t.scope) != row["scope"]:
        return "Другой объект"
    if row["role"] and t.role and key(t.role) != row["role"]:
        return "Разные роли"
    if set(SYMBOLS.findall(left)) != set(SYMBOLS.findall(right)):
        return "Разные индексы или ограничения"
    for group in GUARDS:

        def features(label, group=group):
            return {part for part in group if re.search(r"\b" + part, label)}

        if features(left) and features(right) and features(left) != features(right):
            return "Разные величины или объекты"
    d = dictionary()
    spec = d.definitions[t.name]
    if row["family"] and row["family"] not in {d.unit(u)[1] for u in spec["units"]}:
        return "Не подтверждены единицы"
    if row.get("examples"):
        value = row["examples"][0]["value"].strip()
        if spec["value_type"] in ("integer", "number", "measurement", "range") and not re.search(
            r"\d", value
        ):
            return "Разные типы значений"
    return None


def candidates(row, hits):
    d = dictionary()
    found = {}
    for hit in sorted(hits, key=lambda h: -h["score"]):
        t = d.index.points.get(hit["id"])
        data = hit["payload"]
        if not t or t.id != data["definition_id"] or data.get("revision", 0) > d.revision:
            raise ValueError("Устаревшая точка")
        if t.id in found:
            continue
        found[t.id] = dict(
            id=t.id,
            name=t.name,
            score=hit["score"],
            alias_id=t.alias_id,
            reject=incompatible(row, t),
            role=t.role,
            scope=t.scope,
        )
        if len(found) == 5:
            break
    return list(found.values())


def evaluate(row, hits, s):
    options = candidates(row, hits)
    score = options[0]["score"] if options else 0
    gap = score - options[1]["score"] if len(options) > 1 else 0
    result = dict(candidates=options, score=score, gap=gap, method="vector", candidate_id=None)
    if score < s.characteristic_low:
        return dict(result, decision="no_match", reason="Нет близкого имени")
    if not any(not o["reject"] and o["score"] >= s.characteristic_low for o in options):
        return dict(
            result, decision="ambiguous", reason="Кандидаты не прошли проверку совместимости"
        )
    best = options[0]
    if score >= s.characteristic_high and gap >= s.characteristic_gap and not best["reject"]:
        return dict(
            result,
            decision="match",
            candidate_id=best["id"],
            target=best["name"],
            automatic=s.characteristic_auto,
            reason="Высокое сходство, требуется проверка"
            if not s.characteristic_auto
            else "Только для текстового поиска",
        )
    return dict(result, decision="ask", reason="Близкие варианты")


def validated(requests, response):
    items = json.loads(response["content"])["items"]
    if not isinstance(items, list):
        raise ValueError("Неверная структура ответа")
    counts = Counter(
        x["field_id"] for x in items if isinstance(x, dict) and isinstance(x.get("field_id"), str)
    )
    expected = {q["field_id"]: q for q in requests}
    valid = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            "row_id",
            "field_id",
            "decision",
            "candidate_id",
            "reason",
        }:
            continue
        ident, choice, target = item["field_id"], item["decision"], item["candidate_id"]
        if not isinstance(ident, str) or counts[ident] != 1 or not (q := expected.get(ident)):
            continue
        if (
            type(item["row_id"]) is not int
            or item["row_id"] != q["row_id"]
            or not isinstance(item["reason"], str)
        ):
            continue
        if choice not in ("match", "ambiguous", "no_match"):
            continue
        selected = next((x for x in q["options"] if x["id"] == target and not x["reject"]), None)
        if (choice == "match" and not selected) or (choice != "match" and target is not None):
            continue
        valid[ident] = dict(
            decision=choice,
            candidate_id=target,
            method="vlm",
            reason=item["reason"][:250],
            target=selected["name"] if selected else None,
        )
    return valid


class Resolution:
    def __init__(self, store, index, models, settings):
        self.store, self.index, self.models, self.s = store, index, models, settings

    async def document(self, job, features):
        if not self.index.registry.cached:
            return
        refs = await self.store.document(job, features)
        # Не переносим вывод прошлой попытки при возобновлении расчёта.
        for group in refs.values():
            for f in group:
                f.pop("suggestion", None)
                f.pop("search_hint", None)
        if not refs:
            return
        for group in refs.values():
            for f in group:
                f["review"] = "deferred"
        try:
            async with asyncio.timeout(self.s.characteristic_budget):
                for ident, decision in (await self.store.current(refs)).items():
                    if decision.get("version") != version(self.s):
                        continue
                    for f in refs[ident]:
                        f.update(review=decision["decision"], suggestion=decision.get("target"))
                        if self.s.characteristic_auto and decision.get("automatic"):
                            f["search_hint"] = decision["target"]
        except TimeoutError:
            logger.info("Уточнение имён продолжит обработчик")

    async def step(self):
        batch = await self.store.take(min(self.s.characteristic_batch, 12))
        if not batch:
            return False
        d = dictionary()
        known = []
        pending = []
        for row in batch:
            t = d.find(row["name"], area=row["area"])
            if t:
                known.append((row, dict(decision="exact", candidate_id=t.id)))
            else:
                pending.append(row)
        if known:
            await self.store.complete(*zip(*known, strict=True))
        if pending:
            async with asyncio.timeout(self.s.characteristic_timeout):
                await self.resolve(pending)
        return True

    async def resolve(self, batch):
        names = list(dict.fromkeys(r["norm"] for r in batch))
        lookup = dict(zip(names, await self.index.nearest(names), strict=True))
        answers = []
        requests = []
        for i, row in enumerate(batch):
            answer = evaluate(row, lookup[row["norm"]], self.s)
            answers.append(answer)
            if answer["decision"] == "ask":
                requests.append(
                    dict(
                        row_id=i,
                        field_id=str(row["id"]),
                        name=row["name"],
                        area=row["area"],
                        role=row["role"],
                        scope=row["scope"],
                        family=row["family"],
                        options=answer["candidates"],
                    )
                )
        if requests:
            valid = validated(requests, await self.models.resolve_terms(requests))
            for q in requests:
                answer = answers[q["row_id"]]
                if v := valid.get(q["field_id"]):
                    answer.update(v)
                else:
                    answer.update(decision="ambiguous", reason="Модель не подтвердила вариант")
        await self.store.complete(batch, answers)
