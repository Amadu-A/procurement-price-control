# app/infrastructure/embedding_compatibility.py
"""Совместимость активного индекса по полным векторам и фактической выдаче."""

import math
from itertools import batched
from uuid import UUID

from app.application.product_indexing import index_text
from app.application.specification_name_matching import SearchUnavailable

_WINDOWS = 16
_BATCH = 16
_DEPTH = 50


def cosine(a: list, b: list, dimension: int) -> float:
    if len(a) != dimension or len(b) != dimension:
        raise SearchUnavailable("Размерность контрольных векторов не совпала")
    norm = math.hypot(*a) * math.hypot(*b)
    if not norm or not math.isfinite(norm):
        raise SearchUnavailable("Некорректная норма контрольного вектора")
    value = sum(x * y for x, y in zip(a, b, strict=True)) / norm
    if not math.isfinite(value):
        raise SearchUnavailable("Некорректное сходство контрольных векторов")
    return value


def _ids(hits: list) -> list:
    ids = [point for point, score in hits if point and math.isfinite(score)]
    if len(hits) != _DEPTH or len(set(ids)) != _DEPTH:
        raise SearchUnavailable("Неполная контрольная выдача товарного индекса")
    return ids


async def _window(index, models, name, dimension, offset, seen):
    result = await index.call(
        "POST",
        f"/collections/{name}/points/scroll",
        dict(offset=offset, limit=_BATCH, with_payload=True, with_vector=True),
    )
    points = result["points"]
    if len(points) != _BATCH:
        raise SearchUnavailable("Недостаточно контрольных точек товарного индекса")
    texts, old, new = [], [], []
    for point in points:
        key, card = point["id"], point["payload"]
        if (
            key in seen
            or not key
            or card["product_id"] != key
            or not card["name"]
            or not card["fingerprint"]
        ):
            raise SearchUnavailable("Нарушена целостность контрольной выборки")
        seen.add(key)
        # В PostgreSQL уже могут быть новые данные, ожидающие доставки в Qdrant.
        texts.append(index_text(card))
        old.append(point["vector"])
    for group in batched(texts, min(_BATCH, models.s.spec_embedding_batch)):
        new.extend(await models.embed(list(group)))
    similarity = [cosine(a, b, dimension) for a, b in zip(old, new, strict=True)]
    if min(similarity) < 0.995:
        raise SearchUnavailable(f"Различаются полные векторы товаров (min={min(similarity):.6f})")
    hits = await index.search(name, old + new, _DEPTH)
    pairs = zip(similarity, hits[:_BATCH], hits[_BATCH:], strict=True)
    for score, first, second in pairs:
        a, b = _ids(first), _ids(second)
        yield (
            score,
            a[0] == b[0],
            len(set(a[:10]).intersection(b[:10])) / 10,
            len(set(a).intersection(b)) / _DEPTH,
        )


async def verify_catalog(index, models, name: str, dimension: int) -> dict:
    """Чтение из 16 частей пространства UUID, без записи в базу или индекс."""
    seen, rows = set(), []
    try:
        for i in range(_WINDOWS):
            start = str(UUID(int=((2 * i + 1) << 127) // _WINDOWS))
            async for row in _window(index, models, name, dimension, start, seen):
                rows.append(row)
    except (KeyError, TypeError, OverflowError, ValueError, IndexError) as exc:
        raise SearchUnavailable("Неверный формат контрольной выборки индекса") from exc
    scores, first, ten, fifty = zip(*rows, strict=True)
    stats = dict(
        checked=len(rows),
        minimum=min(scores),
        mean=sum(scores) / len(rows),
        top1=sum(first) / len(rows),
        top10=sum(ten) / len(rows),
        top50=sum(fifty) / len(rows),
        worst50=min(fifty),
        low=sum(s < 0.999 for s in scores),
    )
    if (
        stats["mean"] < 0.9995
        or stats["low"] > len(rows) * 0.01
        or stats["top1"] < 0.95
        or stats["top10"] < 0.95
        or stats["top50"] < 0.97
        or stats["worst50"] < 0.70
    ):
        raise SearchUnavailable(f"Не подтверждена совместимость поиска по товарам {stats}")
    return stats
