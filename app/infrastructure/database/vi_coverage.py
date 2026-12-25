# app/infrastructure/database/vi_coverage.py
"""Сверка видимых выдач с XML и с зафиксированными предложениями до переключения."""

from uuid import UUID

from sqlalchemy import text


def percent(n, total):
    return round(100 * n / total, 3) if total else None


# Вспомогательные наборы существуют только в транзакции завершения. Один SKU
# из нескольких запросов сначала объединяем, затем считаем реальные пропуски.
_SETS = (
    """CREATE TEMP TABLE root_hits ON COMMIT DROP AS
       SELECT p.term,s.sku,bool_or(p.origin='archive') archived
       FROM vi_pages p CROSS JOIN LATERAL unnest(p.skus) s(sku)
       WHERE p.cycle_id=:cid GROUP BY p.term,s.sku""",
    "CREATE INDEX ON root_hits(sku)",
    "ANALYZE root_hits",
    """CREATE TEMP TABLE root_union ON COMMIT DROP AS
       SELECT sku FROM root_hits GROUP BY sku""",
    "CREATE UNIQUE INDEX ON root_union(sku)",
    "ANALYZE root_union",
    """CREATE TEMP TABLE root_xml ON COMMIT DROP AS
       SELECT i.source_item_key sku, n.node,n.root,n.branch,n.term,n.leaf
       FROM price_list_items i LEFT JOIN vi_root_nodes n
        ON n.cycle_id=:cid AND n.node=i.original_payload->>'categoryId'
       WHERE i.price_list_id=:snap AND i.is_primary""",
    "CREATE UNIQUE INDEX ON root_xml(sku)",
    "ANALYZE root_xml",
    """CREATE TEMP TABLE root_missing ON COMMIT DROP AS
       SELECT b.*,u.sku IS NOT NULL seen,r.outcome,r.disputed
       FROM vi_root_baseline b LEFT JOIN root_union u ON b.sku=u.sku
       LEFT JOIN vi_results r ON r.cycle_id=:cid AND r.sku=b.sku
       WHERE b.cycle_id=:cid""",
    "CREATE UNIQUE INDEX ON root_missing(sku)",
    "ANALYZE root_missing",
)

_BRANCHES = """
WITH measured AS (
 SELECT x.root,count(*) xml,count(u.sku) found_anywhere,count(h.sku) own,
 count(*) FILTER(WHERE u.sku IS NOT NULL AND h.sku IS NULL) via_other,
 count(DISTINCT x.branch)-count(DISTINCT x.branch) FILTER(WHERE u.sku IS NOT NULL) missed_nonempty_children,
 count(DISTINCT x.node) FILTER(WHERE x.leaf)-count(DISTINCT x.node) FILTER(WHERE x.leaf AND u.sku IS NOT NULL) missed_nonempty_leaves,
 min(x.sku) FILTER(WHERE u.sku IS NULL) missing_example
 FROM root_xml x LEFT JOIN root_union u USING(sku)
 LEFT JOIN root_hits h ON h.sku=x.sku AND h.term=x.term GROUP BY x.root
), stats AS (
 SELECT h.term,count(*) skus,count(x.sku) xml_matches,count(m.sku) known_outside,
 count(*) FILTER(WHERE m.confirmed) confirmed_before,
 count(*) FILTER(WHERE r.outcome IN ('attached','created')) new_offers,
 count(*) FILTER(WHERE r.outcome='reactivated') restored
 FROM root_hits h LEFT JOIN root_xml x USING(sku) LEFT JOIN root_missing m USING(sku)
 LEFT JOIN vi_results r ON r.cycle_id=:cid AND r.sku=h.sku AND r.term=h.term GROUP BY h.term
), requests AS (
 SELECT term,count(*) http,count(*) FILTER(WHERE status IS DISTINCT FROM 200) errors
 FROM vi_requests WHERE cycle_id=:cid GROUP BY term
), pages AS (
 SELECT term,count(*) pages,sum(raw_count) raw_rows,count(*) FILTER(WHERE origin='archive') archive,
 count(*) FILTER(WHERE raw_count IS NULL OR cardinality(skus) IS DISTINCT FROM raw_count) unknown,
 min(position) first_page,max(position) last_page,
 count(*) FILTER(WHERE raw_count<:size) short_pages,
 max(position) FILTER(WHERE raw_count<:size) last_short
 FROM vi_pages WHERE cycle_id=:cid GROUP BY term
), roots AS (
 SELECT root,term,count(*)-1 descendants,count(*) FILTER(WHERE leaf) leaves,
 count(DISTINCT branch) children FROM vi_root_nodes WHERE cycle_id=:cid GROUP BY root,term
)
SELECT n.*,q.outcome,q.position,coalesce(m.xml,0) xml,coalesce(m.own,0) own,
 coalesce(m.found_anywhere,0) found_anywhere,coalesce(m.via_other,0) via_other,
 coalesce(m.missed_nonempty_children,0) missed_nonempty_children,
 coalesce(m.missed_nonempty_leaves,0) missed_nonempty_leaves,m.missing_example,
 coalesce(r.http,0) http,coalesce(r.errors,0) errors,coalesce(p.pages,0) pages,
 coalesce(p.raw_rows,0) raw_rows,coalesce(p.archive,0) archive,
 coalesce(s.skus,0) skus,coalesce(s.xml_matches,0)-coalesce(m.own,0) foreign_xml,
 coalesce(s.known_outside,0) known_outside,coalesce(s.confirmed_before,0) confirmed_before,
 coalesce(s.new_offers,0) new_offers,coalesce(s.restored,0) restored,
 coalesce(p.first_page=0 AND p.last_page=(p.pages-1)*:size AND p.unknown=0 AND
 p.pages=q.requests AND p.short_pages=1 AND p.last_short=p.last_page AND
 p.last_page=q.position,false) contiguous
 FROM roots n JOIN vi_queries q ON q.plan_id=:cid AND q.term=n.term
 LEFT JOIN stats s ON s.term=n.term LEFT JOIN measured m ON m.root=n.root
 LEFT JOIN requests r ON r.term=n.term LEFT JOIN pages p ON p.term=n.term ORDER BY n.root
"""

_TOTAL = """
SELECT (SELECT count(*) FROM root_union) skus,
 (SELECT count(*) FROM root_xml) xml,
 (SELECT count(*) FROM root_xml WHERE root IS NULL) unlinked,
 (SELECT count(*) FROM root_xml JOIN root_union USING(sku)) xml_hits,
 (SELECT count(*) FROM root_union JOIN root_missing USING(sku)) known_outside,
 (SELECT count(*) FROM vi_pages WHERE cycle_id=:cid) pages,
 (SELECT count(*) FROM vi_pages WHERE cycle_id=:cid AND origin='archive') archive,
 (SELECT sum(raw_count) FROM vi_pages WHERE cycle_id=:cid) raw_rows,
 (SELECT sum(write_ms) FROM vi_pages WHERE cycle_id=:cid) write_ms,
 (SELECT count(*) FROM vi_results WHERE cycle_id=:cid AND outcome IN ('created','attached')) new_offers,
 (SELECT count(*) FROM vi_results WHERE cycle_id=:cid AND outcome='reactivated') restored,
 (SELECT count(*) FROM vi_requests r WHERE cycle_id=:cid AND NOT EXISTS
    (SELECT FROM vi_queries q WHERE q.plan_id=:cid AND q.term=r.term)) unexpected_http,
 count(*) FILTER(WHERE active) active,
 count(*) FILTER(WHERE active AND NOT confirmed) already_unconfirmed,
 count(*) FILTER(WHERE confirmed) confirmed,
 count(*) FILTER(WHERE confirmed AND seen) found,
 count(*) FILTER(WHERE confirmed AND NOT seen) missing,
 count(*) FILTER(WHERE confirmed AND NOT logged) no_current_record,
 count(*) FILTER(WHERE confirmed AND NOT seen AND NOT logged) missing_without_record,
 count(*) FILTER(WHERE confirmed AND NOT seen AND logged) missing_logged,
 min(sku) FILTER(WHERE confirmed AND NOT seen AND logged) missing_example,
 count(*) FILTER(WHERE confirmed AND outcome='unavailable' AND NOT disputed) withdrawn,
 count(*) FILTER(WHERE confirmed AND seen AND
   (outcome IS NULL OR outcome NOT IN ('rechecked','unavailable') OR disputed)) inconclusive
 FROM root_missing
"""

_LEAVES = """
WITH logged AS (
 SELECT DISTINCT p.term,s.sku FROM vi_pages p CROSS JOIN LATERAL unnest(p.skus) s(sku)
 WHERE p.cycle_id=:base
), matched AS (
 SELECT l.term,l.sku,m.seen FROM logged l JOIN root_missing m ON m.sku=l.sku
 WHERE m.confirmed
), needed AS (
 SELECT DISTINCT term FROM matched WHERE NOT seen
), cost AS (
 SELECT count(*) terms,coalesce(sum(q.requests),0) recorded_pages,
 count(*) FILTER(WHERE q.outcome IS DISTINCT FROM 'checked') open_terms
 FROM needed n JOIN vi_queries q ON q.plan_id=:base AND q.term=n.term
)
SELECT count(DISTINCT sku) leaf_extras,count(DISTINCT sku) FILTER(WHERE seen) leaf_found,
 count(DISTINCT sku) FILTER(WHERE NOT seen) leaf_missed,
 (SELECT count(*) FROM vi_pages WHERE cycle_id=:base AND skus IS NULL) pages_without_trace,
 (SELECT terms FROM cost) terms,(SELECT recorded_pages FROM cost) recorded_pages,
 (SELECT open_terms FROM cost) open_terms,
 (SELECT count(*) FROM vi_pages WHERE cycle_id=:base) logged_pages
FROM matched
"""

_CONTROLS = """
WITH targets AS (
 SELECT DISTINCT s.sku,'phrase' AS sample FROM vi_pages p
 CROSS JOIN LATERAL unnest(p.skus) s(sku) WHERE cycle_id=:base AND term=:phrase
 UNION ALL SELECT unnest(CAST(:controls AS text[])),'sample'
)
SELECT CASE WHEN sample='phrase' THEN :phrase ELSE t.sku END name,
 count(*) checked,count(u.sku) found,count(m.sku) FILTER(WHERE m.confirmed) outside
FROM targets t LEFT JOIN root_union u ON u.sku=t.sku LEFT JOIN root_missing m ON m.sku=t.sku
GROUP BY 1
"""


async def compare_roots(conn, cycle, stats):
    ctx = dict(
        cid=cycle["id"],
        base=UUID(stats["fallback"]),
        snap=cycle["snapshot"],
        size=stats["page_size"],
        phrase="Компенсаторы гидроудара",
        controls=["38892766", "20233492"],
    )
    for query in _SETS:
        await conn.execute(text(query), ctx)
    branches = [dict(x) for x in (await conn.execute(text(_BRANCHES), ctx)).mappings()]
    for row in branches:
        row.update(
            own_pct=percent(row["own"], row["xml"]),
            union_pct=percent(row["found_anywhere"], row["xml"]),
            duplicates=row["raw_rows"] - row["skus"],
        )
    totals = dict((await conn.execute(text(_TOTAL), ctx)).mappings().one())
    totals["raw_rows"] = totals["raw_rows"] or 0
    totals.update(
        duplicates=totals["raw_rows"] - totals["skus"],
        http=stats["requests"],
        outside_pct=percent(totals["found"], totals["confirmed"]),
        xml_pct=percent(totals["xml_hits"], totals["xml"]),
    )
    old = dict((await conn.execute(text(_LEAVES), ctx)).mappings().one())
    rate = stats.get("rpm_60") or 0
    if stats.get("sweep_seconds") and stats["requests"]:
        rate = 60 * stats["requests"] / stats["sweep_seconds"]
    old["estimated_minutes"] = round(old["recorded_pages"] / rate, 1) if rate else None
    controls = [dict(x) for x in (await conn.execute(text(_CONTROLS), ctx)).mappings()]
    reasons = []
    complete = (
        len(branches) == stats["roots"]
        and len({r["term"] for r in branches}) == stats["planned"]["category"]
        and not stats["incomplete"]
        and all(r["contiguous"] and r["outcome"] in ("checked", "empty") for r in branches)
    )
    if not complete:
        reasons.append("Неполная выдача или разрыв смещений")
    if (
        totals["unlinked"]
        or totals["unexpected_http"]
        or stats.get("invalid")
        or stats.get("disputed")
        or stats.get("ambiguous")
    ):
        reasons.append("Есть несверенные данные")
    if not totals["confirmed"] or totals["inconclusive"]:
        reasons.append("Недостаточно данных для подтверждения предложений")
    if totals["missing"]:
        reasons.append("В объединении ответов нет ранее доступных товаров вне XML")
    totals["proven_missed"] = totals["missing_logged"] if complete else 0
    totals["not_verified"] = totals["missing"] - totals["proven_missed"]
    stats.update(
        coverage=dict(
            branches=branches, totals=totals, prior_leaves=old, controls=controls, reasons=reasons
        ),
        decision="leaves" if reasons else "roots",
        unique_skus=totals["skus"],
        xml=totals["xml_hits"],
        duplicates=totals["duplicates"],
    )
    return not reasons


async def prepare_paths(conn, cid):
    """Материализуем уникальные пути один раз на уровень с собственной статистикой.

    До фиксации цикла у таблицы ветвей ещё нет статистики новой выборки.
    Оценка HAVING count(*)=1 в одну строку приводит к перебору всего дерева для каждого SKU.
    """
    await conn.execute(text("SET LOCAL work_mem='48MB'"))
    await conn.execute(text("SET LOCAL jit=off"))
    await conn.execute(
        text("""CREATE TEMP TABLE vi_paths ON COMMIT DROP AS
      SELECT array_to_string(path,' / ') full_path,min(node) node FROM vi_branches
      WHERE cycle_id=:cid GROUP BY 1 HAVING count(*)=1"""),
        dict(cid=cid),
    )
    await conn.execute(text("ANALYZE vi_paths"))


async def adaptive_coverage(conn, cycle, stats):
    """Транзакционные таблицы живут одну сверку, их объём пропорционален выдаче."""
    ctx = dict(
        cid=cycle["id"],
        sid=cycle["source_id"],
        ids=[cycle["id"], *(UUID(i) for i in stats["archives"])],
    )
    await conn.execute(
        text("""CREATE TEMP TABLE vi_hits ON COMMIT DROP AS
      SELECT DISTINCT term,direction,unnest(skus) sku FROM vi_pages
      WHERE cycle_id=:cid AND skus IS NOT NULL"""),
        ctx,
    )
    await conn.execute(text("ANALYZE vi_hits"))
    await conn.execute(text("ANALYZE vi_scope"))
    # Для предложения без XML путь должен однозначно соответствовать целой цепочке ID.
    await conn.execute(
        text("""WITH extra AS (
      SELECT DISTINCT sku FROM vi_hits h WHERE NOT EXISTS(
        SELECT FROM vi_scope s WHERE s.cycle_id=:cid AND s.sku=h.sku)
    ) INSERT INTO vi_scope SELECT :cid,e.sku,p.node,false,false FROM extra e
      LEFT JOIN supplier_offers o ON o.source_id=:sid AND o.source_item_key=e.sku
      LEFT JOIN vi_paths p ON p.full_path=o.source_group_path ON CONFLICT DO NOTHING"""),
        ctx,
    )
    # При отсутствии карточки (например, явный ноль) можно использовать
    # только уникальный полный путь, подтверждённый всеми ответами для SKU.
    await conn.execute(
        text("""WITH paths AS MATERIALIZED (
       SELECT DISTINCT p.skus[i] sku,array_to_string(ARRAY(SELECT jsonb_array_elements_text(p.branches->(i-1))),' / ') full_path
       FROM vi_pages p CROSS JOIN LATERAL generate_subscripts(p.skus,1) i
       JOIN vi_scope s ON s.cycle_id=:cid AND s.sku=p.skus[i] AND NOT s.xml AND s.node IS NULL
       WHERE p.cycle_id=:cid AND jsonb_typeof(p.branches->(i-1))='array'
    ), mapped AS (
       SELECT sku,min(node) node FROM paths LEFT JOIN vi_paths USING(full_path) WHERE full_path<>''
       GROUP BY sku HAVING count(node)=count(*) AND count(DISTINCT node)=1
    ) UPDATE vi_scope s SET node=m.node FROM mapped m WHERE s.cycle_id=:cid AND s.sku=m.sku AND s.node IS NULL"""),
        ctx,
    )
    await conn.execute(
        text("""CREATE TEMP TABLE vi_union ON COMMIT DROP AS
      WITH latest AS (
       SELECT DISTINCT ON (sku) sku,outcome,disputed FROM vi_results
       WHERE cycle_id=ANY(CAST(:ids AS uuid[])) ORDER BY sku,observed_at DESC
      ), seen AS (SELECT DISTINCT sku FROM vi_hits)
      SELECT s.sku,s.xml,s.active,s.node,h.sku IS NOT NULL seen,l.outcome,
       coalesce(h.sku IS NOT NULL AND NOT l.disputed AND l.outcome IN
         ('created','attached','reactivated','rechecked','unavailable'),false) confirmed
      FROM vi_scope s LEFT JOIN seen h USING(sku) LEFT JOIN latest l ON l.sku=s.sku
      WHERE s.cycle_id=:cid"""),
        ctx,
    )
    await conn.execute(text("ANALYZE vi_union"))
    direct = {}
    for row in (
        await conn.execute(
            text("""SELECT node,
        count(*) FILTER(WHERE xml) xml,count(*) FILTER(WHERE xml AND NOT seen) missing,
        count(*) FILTER(WHERE active) active,count(*) FILTER(WHERE active AND NOT confirmed) lost,
        count(*) FILTER(WHERE active AND NOT seen) absent,
        count(*) FILTER(WHERE active AND seen AND NOT confirmed) unknown,
        count(*) FILTER(WHERE active AND confirmed AND outcome='unavailable') unavailable,
        count(*) FILTER(WHERE seen) seen,count(*) FILTER(WHERE seen AND NOT xml) outside
        FROM vi_union GROUP BY node""")
        )
    ).mappings():
        direct[row["node"]] = {k: v for k, v in row.items() if k != "node"}
    for k in ("active", "lost", "unavailable", "absent", "unknown", "outside", "seen", "missing"):
        stats[k] = sum(r[k] for r in direct.values())
    stats["unlinked"] = direct.get(None, {})
    hits = (
        await conn.execute(
            text("""SELECT term,u.node,count(DISTINCT h.sku) FROM vi_hits h
         JOIN vi_union u USING(sku) GROUP BY term,u.node""")
        )
    ).all()
    stats["coverage_xml_pct"] = percent(
        sum(r["xml"] - r["missing"] for r in direct.values()),
        sum(r["xml"] for r in direct.values()),
    )
    stats["coverage_extra_pct"] = percent(stats["active"] - stats["lost"], stats["active"])
    return direct, hits
