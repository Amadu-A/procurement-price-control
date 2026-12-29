# app/application/index_validation.py
"""Сверка содержимого товарного индекса по общему исключительному курсору UUID."""

import asyncio
import math
from collections.abc import Iterable
from itertools import batched
from uuid import UUID

from app.application.specification_name_matching import SearchUnavailable

# В одном ответе передаются и payload, и полные векторы. Ограничиваем память
# и объём JSON независимо от размера пакета индексации.
_PAGE = 128
_NUMBERS = {int, float}


def _valid(vector: object, dimension: int) -> bool:
    if not isinstance(vector, list) or len(vector) != dimension:
        return False
    # Для миллиарда координат не создаём дополнительный нормированный вектор.
    # hypot проверит все координаты. Отдельно исключаем bool и строки JSON.
    try:
        if not set(map(type, vector)) <= _NUMBERS:
            return False
        norm = math.hypot(*vector)
        return norm > 0 and math.isfinite(norm)
    except OverflowError:
        return False


def _differences(
    expected: set[str], cards: dict[str, dict], points: dict[str, dict], dimension: int
) -> dict[str, set[str]]:
    broken, vectors = set(), set()
    for key in expected.intersection(cards, points):
        card, point = cards[key], points[key]
        # cards() уже рассчитал fingerprint по данным PostgreSQL. Помимо
        # самого отпечатка сверяем всю карточку, в том числе внутренний UUID.
        if (
            card.get("product_id") != key
            or not card.get("fingerprint")
            or point.get("payload") != card
        ):
            broken.add(key)
        if not _valid(point.get("vector"), dimension):
            vectors.add(key)
    return {
        "отсутствуют точки": expected - points.keys(),
        "лишние точки": points.keys() - expected,
        "нет карточки при чтении": expected - cards.keys(),
        "не совпадает payload или fingerprint": broken,
        "повреждены векторы": vectors,
    }


def _require_match(issues: dict[str, set[str]], deferred: set[str]) -> None:
    failures = [
        f"{label} {', '.join(sorted(ids - deferred))}"
        for label, ids in issues.items()
        if ids - deferred
    ]
    if failures:
        raise SearchUnavailable("Нарушена целостность товарного индекса. " + ". ".join(failures))


async def validate_page(
    catalog,
    vectors,
    target: str,
    generation: UUID,
    dimension: int,
    cursor: str | None,
    limit: int,
) -> tuple[str | None, int]:
    """Доказать один общий диапазон UUID. Последняя страница возвращает None."""
    if limit <= 0 or dimension <= 0:
        raise ValueError("Размер страницы и размерность должны быть положительными")
    size = min(limit, _PAGE)
    keys, (points, more) = await asyncio.gather(
        catalog.page(cursor, size + 1), vectors.scroll(target, cursor, size)
    )
    # Хвост более длинной страницы нельзя считать лишними UUID, пока вторая
    # сторона не дочитана до них. За пределами границы продолжаем со следующей.
    boundaries = []
    if len(keys) > size:
        boundaries.append(keys[size - 1])
    if more:
        boundaries.append(next(reversed(points)))
    boundary = min(boundaries, default=None)
    if boundary:
        points = {k: v for k, v in points.items() if k <= boundary}
    expected = {key for key in keys if boundary is None or key <= boundary}
    cards = await catalog.cards(expected) if expected else {}
    issues = _differences(expected, cards, points, dimension)
    mismatched = set().union(*issues.values())
    if mismatched:
        # Журнал читается последним. Изменения, зафиксированные между
        # запросами, доставляются и проверяются до подтверждения своей версии.
        deferred = await catalog.dirty(mismatched, generation)
        _require_match(issues, deferred)
    return boundary, len(expected - mismatched)


async def validate_written(
    vectors, target: str, ids: Iterable[str], payloads: Iterable[dict], dimension: int
) -> None:
    """Убедиться в успешных upsert и удалениях до подтверждения конкретных версий."""
    keys = set(ids)
    cards = {}
    for card in payloads:
        key = card.get("product_id")
        if key not in keys or key in cards:
            raise SearchUnavailable(f"Неверный UUID записанной карточки {key}")
        cards[key] = card
    for group in batched(sorted(keys), _PAGE):
        points = await vectors.read_points(target, list(group))
        issues = _differences(cards.keys() & set(group), cards, points, dimension)
        _require_match(issues, set())
