# app/infrastructure/database/rosma_matching.py
"""Адресная сверка РОСМА с действующими продавцами, без новой публикации цен."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import combinations
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.application.timing import timed
from app.domain.catalog import fingerprint, normalized
from app.domain.product_identity import Evidence, decision, known
from app.domain.rosma_identity import (
    resolve_rosma_article,
    rosma_brand,
    rosma_code,
    rosma_conflict,
    title_codes,
)
from app.infrastructure.database.active_offers import active_offer, active_offer_sql, offer_tables
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import Plan, ProductIdentityRepository
from app.infrastructure.database.schema import mappings, offers, sources


async def resolve_santech_articles(conn: AsyncConnection, rows: Iterable[dict]) -> None:
    """Сохраняет происхождение восстановленного артикула, исходные ячейки не меняет."""
    registry = set(
        await conn.scalars(
            select(offers.c.supplier_article)
            .select_from(offer_tables())
            .where(
                active_offer(),
                sources.c.config["parser"].astext == "rosma_xls",
                offers.c.supplier_article == offers.c.mpn_raw,
            )
        )
    )
    if registry:
        for row in rows:
            values = row["values"]
            article, reason = resolve_rosma_article(
                values.get("name"), values.get("brand"), values.get("article"), registry
            )
            if reason:
                row["raw"]["rosma_article_issue"] = reason
            elif article and not values.get("article"):
                values["article"] = article
                row["raw"]["rosma_article_from_name"] = article


@dataclass(slots=True)
class RosmaMatches:
    """Решения по каждому предложению и ограниченный план штатного переноса."""

    rows: list[dict]
    conflicts: list[dict]
    summary: dict
    plan: Plan
    digest: str
    catalog: dict


@dataclass(slots=True)
class _Row:
    """Одна строка источника без полей других продавцов на той же карточке."""

    id: UUID
    pid: UUID
    supplier: UUID
    seller: str
    source: UUID
    key: str
    version: UUID | None
    active: bool
    sku: str | None
    values: dict
    facts: list[dict]

    def codes(self, registry: set[str]) -> set[str]:
        """Код продавца даёт кандидата для отчёта, а не разрешение на перенос."""
        candidates = title_codes(self.values["name"])
        for value in (self.values.get("article"), self.values.get("mpn"), self.sku):
            if code := rosma_code(value):
                candidates.add(code)
        return candidates & registry


async def _load(conn: AsyncConnection, ids: set[UUID], preview: dict) -> list[_Row]:
    """Загружает все составные предложения и помечает неактивных участников старой группы."""
    if not ids:
        return []
    query = text(f"""
        SELECT o.id, o.product_id, o.supplier_id, s.name AS seller, o.source_id, o.source_item_key,
               o.current_version_id, o.sku, o.original_name, o.original_brand, o.original_manufacturer,
               o.supplier_article, o.mpn_raw, src.config->>'parser' AS parser,
               ({active_offer_sql()}) AS active, raw.fields, raw.params,
               CASE WHEN NOT (o.characteristic_extraction ? 'stale')
                    THEN o.characteristic_extraction->'facts' END AS extraction
        FROM supplier_offers o JOIN products p ON p.id=o.product_id
        JOIN suppliers s ON s.id=o.supplier_id JOIN supplier_sources src ON src.id=o.source_id
        LEFT JOIN LATERAL (
          SELECT original_payload->'_identity' AS fields, original_payload->'param' AS params
          FROM price_list_items WHERE offer_id=o.id AND source_id=o.source_id
            AND id>=o.identity_from_item AND is_primary AND price_list_id IS NOT NULL
          ORDER BY id DESC LIMIT 1
        ) raw ON true
        WHERE o.product_id=ANY(CAST(:ids AS uuid[])) ORDER BY o.id
    """)
    result = []
    for row in await conn.execute(query, {"ids": list(ids)}):
        patch = preview.get(row.id, {})
        fields = {
            **(row.fields or {}),
            "name": row.original_name,
            "brand": row.original_brand,
            "manufacturer": row.original_manufacturer,
            "article": row.supplier_article,
            "mpn": row.mpn_raw,
            **patch,
        }
        params = patch.get("param", row.params) or []
        if not isinstance(params, list):
            params = []
        extraction = patch.get("extraction", row.extraction) or []
        result.append(
            _Row(
                row.id,
                row.product_id,
                row.supplier_id,
                row.seller,
                row.source_id,
                row.source_item_key,
                row.current_version_id,
                row.active,
                row.sku,
                known(fields),
                [*params, *extraction],
            )
        )
    return result


async def _candidate_ids(conn: AsyncConnection, supplier: UUID, registry: set[str]) -> set[UUID]:
    """Индексы spec_article дополняет один проход по названиям и кодам заказа."""
    query = text(f"""
        WITH hits AS (
            SELECT id FROM supplier_offers WHERE supplier_article IS NOT NULL
                AND spec_article(supplier_article)=ANY(CAST(:codes AS text[]))
            UNION SELECT id FROM supplier_offers WHERE mpn_raw IS NOT NULL
                AND spec_article(mpn_raw)=ANY(CAST(:codes AS text[]))
            UNION SELECT id FROM supplier_offers WHERE sku=ANY(CAST(:raw AS text[]))
                OR original_brand ~* '(росма|rosma)' OR original_name ~* '(росма|rosma)'
        )
        SELECT DISTINCT o.product_id FROM hits h JOIN supplier_offers o ON o.id=h.id
        JOIN products p ON p.id=o.product_id JOIN suppliers s ON s.id=o.supplier_id
        JOIN supplier_sources src ON src.id=o.source_id
        WHERE o.supplier_id<>:supplier AND {active_offer_sql()}
    """)
    return set(
        await conn.scalars(
            query,
            {
                "supplier": supplier,
                "raw": list(registry),
                "codes": [normalized(c) for c in registry],
            },
        )
    )


def _registry(rows: list[_Row], supplier: UUID) -> dict[str, _Row]:
    """До применения сверяет именно новую редакцию кода, не угадывает потерянные нули."""
    by_code = {}
    for row in rows:
        if not row.active or row.supplier != supplier:
            continue
        code = rosma_code(row.values.get("article"))
        if (
            not code
            or code != rosma_code(row.values.get("mpn"))
            or not rosma_brand(row.values.get("brand"))
            or (row.sku and row.sku != code)
        ):
            raise Conflict(f"Непроверенный артикул РОСМА у предложения {row.id}")
        if code in by_code:
            raise Conflict(f"Повтор кода РОСМА {code}")
        by_code[code] = row
    if not by_code:
        raise Conflict("Отсутствуют действующие строки РОСМА")
    return by_code


def _check(group: list[_Row], code: str) -> str | None:
    """Проверяет все пары, исключая мост через неполное описание и перенос истории."""
    if len(group) > 96:
        return "frequent_code"
    if any(not r.active for r in group):
        return "historical_member"
    for a, b in combinations(group, 2):
        left = Evidence.from_values(a.values, a.source)
        right = Evidence.from_values(b.values, b.source)
        reason = decision(left, right, normalized(code), strong=True)
        if reason != "match":
            return reason
        if reason := rosma_conflict(left.values, right.values, code, a.facts, b.facts):
            return reason
    return None


def _issue(source: _Row, other: _Row, code: str, reason: str) -> dict:
    """В журнале сохраняются обе стороны, включая рискованные старые связи."""
    return dict(
        offer_id=str(source.id),
        article=code,
        product_id=str(source.pid),
        candidate_id=str(other.id),
        candidate_product_id=str(other.pid),
        supplier=other.seller,
        old_link=source.pid == other.pid,
        reason=reason,
        name=source.values["name"],
        candidate_name=other.values["name"],
        candidate_article=other.values.get("article"),
        candidate_mpn=other.values.get("mpn"),
    )


async def _compatible(
    conn: AsyncConnection,
    by_code: dict[str, _Row],
    cards: dict[UUID, list[_Row]],
    hits: dict[str, set[UUID]],
    issues: list[dict],
) -> dict[str, set[UUID]]:
    """Не допускает спорные присоединения и несовместимые привязки 1С."""
    associations = defaultdict(set)
    touched = {pid for ids in hits.values() for pid in ids}
    touched.update(r.pid for c, r in by_code.items() if hits.get(c) or len(cards[r.pid]) > 1)
    if touched:
        for pid, guid, characteristic, mapper in await conn.execute(
            select(
                mappings.c.product_id,
                mappings.c.onec_guid,
                mappings.c.onec_characteristic_guid,
                mappings.c.mapper_catalog_guid,
            ).where(mappings.c.revoked_at.is_(None), mappings.c.product_id.in_(touched))
        ):
            associations[pid].add((guid, characteristic, mapper))
    safe = {}
    for code, row in by_code.items():
        existing = cards[row.pid]
        if reason := _check(existing, code):
            issues.extend(_issue(row, r, code, reason) for r in existing if r.id != row.id)
            continue
        ids = {row.pid}
        for pid in sorted(hits.get(code, set()) - ids):
            group = cards[pid]
            if reason := _check(existing + group, code):
                issues.extend(_issue(row, r, code, reason) for r in group)
            else:
                ids.add(pid)
        if len(ids) == 1:
            continue
        group = [r for pid in sorted(ids) for r in cards[pid]]
        reason = _check(group, code)
        if len({frozenset(associations[pid]) for pid in ids if associations[pid]}) > 1:
            reason = "onec_conflict"
        if reason:
            issues.extend(_issue(row, r, code, reason) for r in group if r.pid != row.pid)
        else:
            safe[code] = ids
    return safe


async def _restricted_plan(
    conn: AsyncConnection,
    safe: dict[str, set[UUID]],
    by_code: dict[str, _Row],
    cards: dict[UUID, list[_Row]],
    issues: list[dict],
) -> tuple[Plan, dict]:
    """Принимает только целые группы, подтверждённые также штатным планировщиком."""
    scope = set().union(*safe.values())
    plan = Plan()
    if not scope:
        return plan, {}
    evidence = {r.id: r.values for pid in scope for r in cards[pid]}
    identity = ProductIdentityRepository(conn.engine, 500)
    proposal, catalog = await identity.plan(conn, product_ids=scope, preview_identity=evidence)
    members = defaultdict(set)
    for pid in scope:
        for record in cards[pid]:
            members[proposal.targets[record.source, record.key]].add(pid)
    for code, ids in safe.items():
        row = by_code[code]
        group = [r for pid in sorted(ids) for r in cards[pid]]
        target = proposal.targets[row.source, row.key]
        if (
            target not in ids
            or members[target] != ids
            or any(proposal.targets[r.source, r.key] != target for r in group)
            or any(proposal.redirects.get(pid) != target for pid in ids - {target})
        ):
            issues.extend(
                _issue(row, r, code, "identity_protected_or_ambiguous")
                for r in group
                if r.pid != row.pid
            )
            continue
        old = catalog[target]
        card = proposal.cards.get(target) or {
            k: old[k] for k in ("name", "mpn", "unit", "manufacturer", "attributes")
        }
        attrs = {**card["attributes"], "brand": row.values["brand"]}
        for key in ("model", "series"):
            if row.values.get(key):
                attrs[key] = row.values[key]
        plan.cards[target] = dict(card, name=row.values["name"], mpn=code, attributes=attrs)
        for r in group:
            plan.targets[r.source, r.key] = target
            if r.pid != target:
                plan.moves[r.id] = target
                plan.previous[r.id] = r.pid
                plan.redirects[r.pid] = target
    return plan, catalog


def _report(
    by_code: dict[str, _Row],
    cards: dict[UUID, list[_Row]],
    hits: dict[str, set[UUID]],
    issues: list[dict],
    plan: Plan,
) -> tuple[list[dict], dict]:
    """Считает взаимоисключающие итоги по строкам производителя, пересечения по продавцам."""
    after = defaultdict(list)
    for pid, group in cards.items():
        for r in group:
            if r.active:
                after[plan.moves.get(r.id, pid)].append(r)
    refusals = defaultdict(set)
    for issue in issues:
        refusals[issue["article"]].add(issue["reason"])
    insufficient = {
        "insufficient_evidence",
        "historical_member",
        "rosma_unconfirmed_brand",
        "rosma_unconfirmed_code",
        "rosma_unconfirmed_kind",
        "rosma_model_only",
    }
    rows = []
    before_counts, after_counts = Counter(), Counter()
    for code, row in sorted(by_code.items()):
        target = plan.moves.get(row.id, row.pid)
        before = {r.seller for r in cards[row.pid] if r.active and r.supplier != row.supplier}
        projected = {r.seller for r in after[target] if r.supplier != row.supplier}
        before_counts.update(before)
        after_counts.update(projected)
        if before:
            status = "already" if projected else "lost"
        elif projected:
            status = "new"
        elif not hits.get(code) and not refusals[code]:
            status = "no_candidates"
        elif refusals[code] - insufficient:
            status = "conflict"
        else:
            status = "insufficient"
        rows.append(
            dict(
                offer_id=str(row.id),
                article=code,
                name=row.values["name"],
                product_id_before=str(row.pid),
                product_id_after=str(target),
                version_id=str(row.version),
                status=status,
                reason=" | ".join(sorted(refusals[code])),
                candidates=len(hits.get(code, set())),
                suppliers_before=" | ".join(sorted(before)),
                suppliers_after=" | ".join(sorted(projected)),
            )
        )
    counts = Counter(r["status"] for r in rows)
    return rows, dict(
        offers=len(rows),
        status={
            k: counts[k]
            for k in ("already", "new", "no_candidates", "conflict", "insufficient", "lost")
        },
        cards_before=len({r["product_id_before"] for r in rows}),
        cards_after=len({r["product_id_after"] for r in rows}),
        suppliers_before=dict(before_counts),
        suppliers_after=dict(after_counts),
        shared_before=sum(bool(r["suppliers_before"]) for r in rows),
        shared_after=sum(bool(r["suppliers_after"]) for r in rows),
        redirects=len(plan.redirects),
        moved_offers=len(plan.moves),
        confirmed_groups=len(set(plan.redirects.values())),
        refusal_reasons=dict(Counter(r["reason"] for r in issues)),
    )


@timed
async def plan_rosma_matches(
    conn: AsyncConnection,
    supplier_id: UUID,
    *,
    preview: dict[UUID, dict] | None = None,
) -> RosmaMatches:
    """Рассчитывает связи из опубликованных строк либо новой проекции без записи."""
    preview = preview or {}
    own = set(
        await conn.scalars(
            select(offers.c.product_id)
            .select_from(offer_tables())
            .where(
                active_offer(),
                offers.c.supplier_id == supplier_id,
                sources.c.config["parser"].astext == "rosma_xls",
            )
        )
    )
    base = await _load(conn, own, preview)
    by_code = _registry(base, supplier_id)
    registry = set(by_code)
    ids = await _candidate_ids(conn, supplier_id, registry)
    all_rows = base + await _load(conn, ids - own, preview)
    cards = defaultdict(list)
    hits = defaultdict(set)
    for row in all_rows:
        cards[row.pid].append(row)
        if row.active and row.supplier != supplier_id:
            for code in row.codes(registry):
                if row.pid != by_code[code].pid:
                    hits[code].add(row.pid)
    conflicts = []
    safe = await _compatible(conn, by_code, cards, hits, conflicts)
    plan, catalog = await _restricted_plan(conn, safe, by_code, cards, conflicts)
    rows, summary = _report(by_code, cards, hits, conflicts, plan)
    digest = fingerprint(
        {
            "rows": rows,
            "conflicts": conflicts,
            "inputs": [
                (r.id, r.pid, r.version, r.values, r.facts, r.active)
                for r in sorted(all_rows, key=lambda r: r.id)
            ],
            "moves": sorted(plan.moves.items()),
            "redirects": sorted(plan.redirects.items()),
        }
    )
    return RosmaMatches(rows, conflicts, summary, plan, digest, catalog)


async def _apply_checked(conn: AsyncConnection, result: RosmaMatches) -> None:
    """Применяет ранее проверенный под блокировкой план, контролирует UUID версий."""
    plan = result.plan
    scope = set(plan.redirects) | set(plan.redirects.values())

    async def links():
        return {
            oid: (pid, version)
            for oid, pid, version in await conn.execute(
                select(offers.c.id, offers.c.product_id, offers.c.current_version_id).where(
                    offers.c.product_id.in_(scope)
                )
            )
        }

    before = await links()
    identity = ProductIdentityRepository(conn.engine, 500)
    await identity.apply(conn, plan, result.catalog, "rosma-santech")
    expected = {oid: (plan.moves.get(oid, pid), vid) for oid, (pid, vid) in before.items()}
    if expected != await links() or any(pid in plan.redirects for pid, _ in expected.values()):
        raise Conflict("После объединения изменились ссылки или ценовые версии предложений")
