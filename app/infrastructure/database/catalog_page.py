# app/infrastructure/database/catalog_page.py
"""Номер страницы из URL и переход от соседнего ключа в том же составе каталога."""

from collections import OrderedDict
from uuid import UUID

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection

from app.infrastructure.database.catalog_stats import GLOBAL, live
from app.infrastructure.database.schema import sources


def _last(total: int, size: int) -> int:
    return max(1, (total + size - 1) // size)


def _remember(cache: OrderedDict, key, value):
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > 256:
        cache.popitem(last=False)


class CatalogPages:
    """Номер поколения читается в одной транзакции REPEATABLE READ со страницей."""

    def __init__(self) -> None:
        self.edges = OrderedDict()
        self.sizes = OrderedDict()

    async def select_ids(
        self,
        conn: AsyncConnection,
        matches,
        supplier: UUID | None,
        maker: UUID | None,
        source: UUID | None,
        multi: bool,
        page: int,
        size: int,
        clamp: bool,
    ) -> tuple[list[UUID], int, int]:
        filters = []
        scopes = []
        if source:
            filters.append(live.c.sources.contains([source]))
            scopes.append(("source", source))
            if supplier:
                # Серия должна принадлежать выбранному продавцу. Повторный подсчёт
                # всей серии для совпавшей пары фильтров не нужен.
                owner = await conn.scalar(
                    select(sources.c.supplier_id).where(sources.c.id == source)
                )
                if owner != supplier:
                    return [], 0, 1 if clamp else page
        elif supplier:
            filters.append(live.c.sellers.contains([supplier]))
            scopes.append(("seller", supplier))
        if maker:
            filters.append(live.c.maker == maker)
            scopes.append(("maker", maker))
        if multi:
            filters.append(live.c.shared)
            scopes.append(("multi", GLOBAL))
        if matches is not None:
            # Строка поиска может измениться и без смены состава (код, модель, 1С).
            # Один проход одновременно для отобранных ключей и их точного числа.
            filters.append(live.c.id.in_(matches))
            return await self._text(conn, filters, page, size, clamp)
        scope, key = scopes[0] if scopes else ("all", GLOBAL)
        generation, total = (
            await conn.execute(
                text("""
            SELECT generation,coalesce((SELECT products FROM catalog_sizes
                WHERE scope=:scope AND key=:key),0) FROM catalog_generation WHERE ready
        """),
                dict(scope=scope, key=key),
            )
        ).one()
        group = (generation, supplier, maker, source, multi)
        if len(scopes) > 1:
            total = self.sizes.get(group)
            if total is None:
                total = await conn.scalar(select(func.count()).select_from(live).where(*filters))
                _remember(self.sizes, group, total)
        if not clamp and page > _last(total, size):
            return [], total, page
        page = min(page, _last(total, size))
        edge = self.edges.get((group, size, page))
        skip = (page - 1) * size
        length = min(size, total - skip)
        reverse = skip > total // 2
        if edge:
            name, ident, reverse = edge
            pair = tuple_(live.c.name, live.c.id)
            bound = tuple_(name, ident)
            filters.append(pair < bound if reverse else pair > bound)
            skip = 0
        elif reverse:
            skip = total - skip - length
        order = (live.c.name, live.c.id)
        stmt = select(*order).where(*filters)
        if (source or supplier) and total < 100_000:
            # При редком продавце индекс порядка пропускал до 650 тысяч чужих
            # карточек ради первой страницы. Сначала выбираем его ключи через GIN.
            subset = stmt.cte("subset").prefix_with("MATERIALIZED")
            order = (subset.c.name, subset.c.id)
            stmt = select(*order)
        stmt = (
            stmt.order_by(*(col.desc() if reverse else col for col in order))
            .offset(skip)
            .limit(length)
        )
        rows = (await conn.execute(stmt)).all()
        if reverse:
            rows.reverse()
        if rows and page > 1:
            _remember(self.edges, (group, size, page - 1), (*rows[0], True))
        if rows and page < _last(total, size):
            _remember(self.edges, (group, size, page + 1), (*rows[-1], False))
        return [r.id for r in rows], total, page

    @staticmethod
    async def _text(conn, filters, page, size, clamp):
        stmt = (
            select(live.c.id, func.count().over())
            .where(*filters)
            .order_by(live.c.name, live.c.id)
            .limit(size)
        )
        rows = (await conn.execute(stmt.offset((page - 1) * size))).all()
        if rows:
            return [r.id for r in rows], rows[0][1], page
        if page == 1:
            return [], 0, 1
        total = await conn.scalar(select(func.count()).select_from(live).where(*filters))
        if not clamp:
            return [], total, page
        page = _last(total, size)
        ids = await conn.scalars(stmt.offset((page - 1) * size)) if total else []
        return list(ids), total, page
