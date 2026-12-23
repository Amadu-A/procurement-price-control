# app/infrastructure/database/active_offers.py
"""Единая видимость опубликованных предложений. История и импорт её не применяют."""

from functools import cache
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import FromClause, Join

from app.application.vi_openapi import INN, KPP
from app.infrastructure.database.schema import offers, products, sources, suppliers


def current_source(src: FromClause = sources, s: FromClause = suppliers) -> ColumnElement[bool]:
    """NULL в реквизитах других продавцов не делает их прайсы историческими."""
    return and_(src.c.code == "vi-xlsx", s.c.inn == INN, s.c.kpp == KPP).is_not(True)


def offer_tables() -> Join:
    return (
        offers.join(products, products.c.id == offers.c.product_id)
        .join(suppliers, suppliers.c.id == offers.c.supplier_id)
        .join(sources, sources.c.id == offers.c.source_id)
    )


def active_offer(
    p: FromClause = products,
    o: FromClause = offers,
    s: FromClause = suppliers,
    src: FromClause = sources,
    *,
    joined: bool = True,
) -> ColumnElement[bool]:
    """Публикация атомарно закрепляет версию и признак присутствия.

    При частичном обновлении предложение может быть из предыдущей ревизии.
    Расписание, остаток, числовое значение и дата последней проверки независимы.
    """
    published = and_(
        o.c.is_available_in_source.is_(True),
        o.c.current_version_id.is_not(None),
        or_(o.c.vi_until.is_(None), o.c.vi_until > func.statement_timestamp()),
    )
    seller = and_(s.c.archived_at.is_(None), current_source(src, s))
    card = p.c.archived_at.is_(None)
    if not joined:
        # В массовом агрегате исключаем малые наборы по PK. Принадлежность
        # гарантируют NOT NULL и FK product_id, (source_id, supplier_id).
        excluded = select(src.c.id).join_from(src, s, src.c.supplier_id == s.c.id).where(~seller)
        return and_(
            published,
            o.c.source_id.not_in(excluded),
            o.c.product_id.not_in(select(p.c.id).where(~card)),
        )
    return and_(
        o.c.product_id == p.c.id,
        o.c.supplier_id == s.c.id,
        o.c.source_id == src.c.id,
        src.c.supplier_id == s.c.id,
        card,
        seller,
        published,
    )


def has_active_offer(
    product_id: ColumnElement[UUID], *conditions: ColumnElement[bool]
) -> ColumnElement[bool]:
    """Проверка до LIMIT для внешней строки products, без умножения карточек."""
    return (
        select(1)
        .select_from(offers)
        .join(suppliers, suppliers.c.id == offers.c.supplier_id)
        .join(sources, sources.c.id == offers.c.source_id)
        .where(offers.c.product_id == product_id, active_offer(), *conditions)
        .correlate(products)
        .exists()
    )


@cache
def active_offer_sql() -> str:
    """Тот же предикат для статических SQL с псевдонимами p, o, s, src."""
    clause = active_offer(
        products.alias("p"), offers.alias("o"), suppliers.alias("s"), sources.alias("src")
    )
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
