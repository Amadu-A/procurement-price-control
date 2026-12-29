# app/infrastructure/index_scroll.py
"""Чтение полных точек Qdrant для сверки с PostgreSQL."""

from uuid import UUID

from app.application.specification_name_matching import SearchUnavailable


def _id(value: object) -> str:
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    if isinstance(value, int):
        raise SearchUnavailable(f"В Qdrant посторонняя числовая точка {value}")
    raise SearchUnavailable("В Qdrant некорректный UUID товарной точки")


def _points(rows: object, limit: int, *, ordered: bool = False, after: str = "") -> dict[str, dict]:
    if not isinstance(rows, list) or len(rows) > limit:
        raise SearchUnavailable("Некорректная страница товарных точек Qdrant")
    points = {}
    for row in rows:
        key = _id(row.get("id") if isinstance(row, dict) else None)
        if key in points or (ordered and key <= after):
            raise SearchUnavailable(f"Повтор UUID или нарушение порядка Qdrant у {key}")
        points[key] = row
        after = key
    return points


class IndexScroll:
    async def scroll(
        self, name: str, after: str | None, limit: int
    ) -> tuple[dict[str, dict], bool]:
        """Курсор PostgreSQL исключительный, а offset Qdrant включительный."""
        body = dict(limit=limit, with_payload=True, with_vector=True)
        if after is not None:
            start = UUID(_id(after)).int + 1
            if start == 1 << 128:
                return {}, False
            body["offset"] = str(UUID(int=start))
        result = await self.call("POST", f"/collections/{name}/points/scroll", body)
        if not isinstance(result, dict):
            raise SearchUnavailable("Некорректный ответ Qdrant при сверке товаров")
        points = _points(result.get("points"), limit, ordered=True, after=after or "")
        following = result.get("next_page_offset")
        if following is not None and (not points or _id(following) <= next(reversed(points))):
            raise SearchUnavailable("Не продвинулся курсор сверки Qdrant")
        # Если сервер опустил поле конца выдачи, проверим границу полной страницы.
        more = following is not None or ("next_page_offset" not in result and len(points) == limit)
        return points, more

    async def read_points(self, name: str, ids: list[str]) -> dict[str, dict]:
        rows = await self.call(
            "POST",
            f"/collections/{name}/points",
            dict(ids=ids, with_payload=True, with_vector=True),
        )
        return _points(rows, len(ids))
