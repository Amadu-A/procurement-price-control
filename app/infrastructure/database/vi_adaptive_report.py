# app/infrastructure/database/vi_adaptive_report.py
"""Сверка принадлежности, доступности и фактической стоимости на сервере."""

import csv
import json
from io import StringIO
from uuid import UUID

from sqlalchemy import text


def folder(storage, cid):
    path = storage.path(f".tmp/reports/vi-adaptive-{cid}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_file(d, name, content):
    buf = d / (name + ".tmp")
    buf.write_text(content, encoding="utf-8")
    buf.chmod(0o600)
    buf.replace(d / name)


async def controls(conn, ctx, d):
    sample = d / "controls.csv"
    checks = {}
    if sample.exists():
        records = [
            {k: v or None for k, v in row.items()}
            for row in csv.DictReader(StringIO(sample.read_text(encoding="utf-8-sig")))
        ]
        checks = dict(
            (
                await conn.execute(
                    text("""WITH q AS (
          SELECT * FROM jsonb_to_recordset(CAST(:records AS jsonb)) r(sku text,id uuid,product_id uuid,
          wholesale_price numeric,retail_price numeric,available_quantity numeric,listed_price numeric))
          SELECT count(*) quotes,count(q.available_quantity) quantities,
          count(*) FILTER(WHERE o.id IS NULL OR o.product_id<>q.product_id OR o.source_item_key<>q.sku) broken_links,
          count(*) FILTER(WHERE q.listed_price IS DISTINCT FROM v.listed_price) changed_xml,
          count(*) FILTER(WHERE q.available_quantity IS NOT NULL AND v.available_quantity IS NULL) missing_stock,
          count(*) FILTER(WHERE q.available_quantity IS DISTINCT FROM v.available_quantity) changed_quantity,
          count(*) FILTER(WHERE q.wholesale_price IS DISTINCT FROM v.wholesale_price OR
            q.retail_price IS DISTINCT FROM v.retail_price) changed_prices,
          count(*) FILTER(WHERE (q.wholesale_price IS NOT NULL AND v.wholesale_price IS NULL)
            OR (q.retail_price IS NOT NULL AND v.retail_price IS NULL)) lost_quotes
          FROM q LEFT JOIN supplier_offers o ON o.id=q.id AND o.source_id=:sid
          LEFT JOIN offer_versions v ON v.id=o.current_version_id"""),
                    dict(ctx, records=json.dumps(records)),
                )
            )
            .mappings()
            .one()
        )
    checks["examples"] = [
        dict(r)
        for r in (
            await conn.execute(
                text("""SELECT o.source_item_key,o.id,o.product_id,
        o.is_available_in_source,v.listed_price,v.retail_price,v.wholesale_price,v.available_quantity,
        o.vi_state->>'checked_at' AS checked_at, r.outcome FROM supplier_offers o JOIN offer_versions v
        ON o.current_version_id=v.id LEFT JOIN vi_results r ON r.cycle_id=:cid AND r.sku=o.source_item_key
        WHERE o.source_id=:sid AND o.source_item_key IN ('38892766','20233492')"""),
                ctx,
            )
        ).mappings()
    ]
    return checks


async def savings(conn, ctx):
    # Сравниваем только завершённые контроли с полными списками SKU на том же снимке.
    return [
        dict(r)
        for r in (
            await conn.execute(
                text("""WITH RECURSIVE tree(root,node,term) AS (
        SELECT b.node,b.node,b.term FROM vi_branches b WHERE cycle_id=:cid AND state='verified'
        AND NOT EXISTS(SELECT FROM vi_queries q WHERE q.plan_id=:cid AND q.term=b.term AND direction='desc')
        UNION ALL SELECT t.root,b.node,t.term FROM tree t JOIN vi_branches b
          ON b.cycle_id=:cid AND b.parent=t.node
      ), covered AS (
        SELECT DISTINCT t.root node,t.term,l.term child FROM tree t JOIN vi_leaves l
          ON l.cycle_id=:base AND l.node=t.node AND t.root<>t.node
        WHERE NOT EXISTS(SELECT FROM vi_leaves s WHERE s.cycle_id=:base AND s.term=l.term AND s.node<>l.node)
      ), costs AS (
        SELECT c.node,c.term,count(DISTINCT c.child) leaves,count(*) old_pages
        FROM covered c JOIN vi_queries q ON q.plan_id=:base AND q.term=c.child
        JOIN vi_pages v ON v.cycle_id=:base AND v.term=c.child
        GROUP BY c.node,c.term HAVING bool_and(v.skus IS NOT NULL AND q.outcome='checked')
        AND count(DISTINCT c.child)=(SELECT count(DISTINCT t.child) FROM covered t WHERE t.node=c.node)
      ), sample AS (
        SELECT DISTINCT c.node,c.term,unnest(v.skus) sku FROM covered c JOIN costs k USING(node)
        JOIN vi_pages v ON v.cycle_id=:base AND v.term=c.child
      ), delta AS (
        SELECT s.node,count(*) controls,count(*) FILTER(WHERE h.sku IS NULL) missed FROM sample s
        LEFT JOIN vi_hits h ON h.term=s.term AND h.direction='asc' AND h.sku=s.sku GROUP BY s.node
      ) SELECT k.*,delta.controls,delta.missed,
        (SELECT count(*) FROM vi_pages v WHERE v.cycle_id=:cid AND v.term=k.term) new_pages
        FROM costs k JOIN delta USING(node) ORDER BY k.node"""),
                ctx,
            )
        ).mappings()
    ]


async def checkpoint(conn, cycle, stats, storage, *, finished=False):
    ctx = dict(cid=cycle["id"], sid=cycle["source_id"], base=UUID(stats["fallback"]))
    d = folder(storage, cycle["id"])
    if not (d / "probes.csv").exists():
        write_file(d, "probes.csv", "term,sort,offset,http\n")
    stats["plan_seconds"] = await conn.scalar(
        text(
            """SELECT round(extract(epoch from clock_timestamp()-created_at))::int FROM vi_cycles WHERE id=:cid"""
        ),
        ctx,
    )
    stats["checks"] = await controls(conn, ctx, d)
    stats["checks"] = json.loads(json.dumps(stats["checks"], default=str))
    if not finished:
        if stats["archives"] and (stats["expanded"] or "common" not in stats):
            # Одна контрольная совокупность для старых и новых планов. Страницы без списка исключены.
            stats["common"] = [
                dict(r)
                for r in (
                    await conn.execute(
                        text("""WITH sample AS (
              SELECT DISTINCT p.cycle_id,unnest(p.skus) sku FROM vi_pages p
              WHERE p.cycle_id=ANY(CAST(:ids AS uuid[])) AND p.skus IS NOT NULL AND p.direction='asc'
            ) SELECT sample.cycle_id::text plan,count(*) archived,count(*) FILTER(WHERE u.seen) retained,
              count(*) FILTER(WHERE u.active) baseline_extra,
              count(*) FILTER(WHERE u.active AND u.confirmed) confirmed_extra,
              (SELECT count(*) FROM vi_requests r WHERE r.cycle_id=sample.cycle_id) measured_http
              FROM sample LEFT JOIN vi_union u USING(sku) GROUP BY sample.cycle_id"""),
                        dict(ids=[UUID(v) for v in stats["archives"]]),
                    )
                ).mappings()
            ]
        stats["comparison"] = [
            dict(r)
            for r in (
                await conn.execute(
                    text("""WITH paired AS (
            SELECT term,sku,bool_or(direction='asc') a,bool_or(direction='desc') b FROM vi_hits
            WHERE term IN (SELECT term FROM vi_queries WHERE plan_id=:cid AND direction='desc')
            GROUP BY term,sku)
            SELECT p.term,count(*) FILTER(WHERE a) asc_sku,count(*) FILTER(WHERE b) desc_sku,
            count(*) FILTER(WHERE a AND b) overlap,count(*) FILTER(WHERE b AND NOT a) gain,
            count(*) FILTER(WHERE b AND NOT a AND NOT u.xml) extra_gain,
            count(*) FILTER(WHERE b AND NOT a AND r.outcome IN ('created','attached','reactivated') AND r.term=p.term) available_gain,
            (SELECT count(*) FROM vi_requests h WHERE h.cycle_id=:cid AND h.term=p.term AND h.direction='desc') http_desc
            FROM paired p JOIN vi_union u USING(sku) LEFT JOIN vi_results r ON r.cycle_id=:cid AND r.sku=p.sku
            GROUP BY p.term ORDER BY p.term"""),
                    ctx,
                )
            ).mappings()
        ]
        for item in stats["comparison"]:
            if item["desc_sku"]:
                await conn.execute(
                    text("""UPDATE vi_branches SET metrics=metrics||jsonb_build_object('gain',CAST(:gain AS int))
                    WHERE cycle_id=:cid AND term=:term"""),
                    dict(ctx, **item),
                )
        stats["gain"] = sum(r["gain"] for r in stats["comparison"])
        if stats["expanded"]:
            stats["savings"] = await savings(conn, ctx)
            rows = stats["savings"]
            stats["saved_pages"] = sum(r["old_pages"] - r["new_pages"] for r in rows)
            stats["comparable"] = bool(
                rows and stats["saved_pages"] > 0 and not any(r["missed"] for r in rows)
            )
    stats.update(
        (
            await conn.execute(
                text("""SELECT
         (SELECT count(*) FROM vi_requests WHERE cycle_id=:cid) requests,
         (SELECT coalesce(sum(network_ms),0) FROM vi_requests WHERE cycle_id=:cid) network_ms,
         (SELECT coalesce(sum(write_ms),0) FROM vi_pages WHERE cycle_id=:cid) write_ms,
         (SELECT count(*) FROM vi_pages WHERE cycle_id=:base) leaf_pages,
         (SELECT count(*) FROM vi_pages WHERE cycle_id=:base AND skus IS NULL) leaf_unproven,
         (SELECT count(*) FROM vi_requests WHERE cycle_id=ANY(CAST(:older AS uuid[]))) archive_http"""),
                dict(ctx, older=[UUID(v) for v in stats["archives"]]),
            )
        )
        .mappings()
        .one()
    )
    branches = (
        (
            await conn.execute(
                text("""SELECT node,parent,term,path,direct_skus,subtree,state,reason,metrics
        FROM vi_branches WHERE cycle_id=:cid ORDER BY path,node"""),
                ctx,
            )
        )
        .mappings()
        .all()
    )
    buf = StringIO()
    columns = [
        "depth",
        "asc",
        "desc",
        "gain",
        "own",
        "foreign",
        "other",
        "empty_children",
        "seen",
        "outside",
        "missing",
        "active",
        "lost",
        "unknown",
        "absent",
        "unavailable",
        "direct_missing",
    ]
    writer = csv.writer(buf)
    writer.writerow([*list(branches[0])[:-1], *columns])
    for b in branches:
        writer.writerow([*list(b.values())[:-1], *(b["metrics"].get(k) for k in columns)])
    write_file(d, "branches.csv", buf.getvalue())
    foreign = sum(b["metrics"].get("foreign", 0) for b in branches)
    total = foreign + sum(b["metrics"].get("own", 0) for b in branches)
    stats["foreign_pct"] = round(100 * foreign / total, 2) if total else None
    if finished:
        bad = any(
            stats["checks"].get(k)
            for k in ("broken_links", "missing_stock", "lost_quotes", "changed_xml")
        )
        proof = not (
            bad
            or stats["lost"]
            or stats["missing"]
            or stats.get("disputed")
            or stats.get("invalid")
            or any(t["retained"] != t["archived"] for t in stats.get("common", ()))
            or any(stats["branches"].get(k) for k in ("partial", "empty", "pending", "split"))
        )
        stats["decision"] = "adaptive" if proof and stats.get("comparable") else "leaves"
        stats["complete"] = proof
    write_file(
        d,
        "comparison.json",
        json.dumps(
            dict(cycle=str(cycle["id"]), **stats), ensure_ascii=False, indent=2, default=str
        ),
    )
    title = "Сверка завершена" if finished else "Предварительный результат"
    lines = [
        f"# ВИ · Москва · {title}",
        f"Цикл `{cycle['id']}` · XML `{stats['sha256']}`.",
        f"От запуска плана {stats['plan_seconds']} с. Покрытие XML {stats['coverage_xml_pct']}%, сверено активных вне XML {stats['coverage_extra_pct']}%.",
        f"Ветви {stats['branches']}. HTTP {stats['requests']}, архивные страницы {stats['carried_pages']}.",
        f"Уникальных SKU {stats['seen']}, вне XML {stats['outside']}, пропущено в XML {stats['missing']}.",
        f"Ранее активных вне XML {stats['active']}, не найдены {stats['absent']}, без сведений {stats['unknown']}, подтверждённое выбытие {stats['unavailable']}.",
        f"Чужие попадания по узлам {stats['foreign_pct']}%. Прирост desc по фразам {stats['gain']}.",
        f"Создано {stats['created'] + stats['attached']}, восстановлено {stats['reactivated']}, проверено повторно {stats['rechecked']}, повторы {stats.get('duplicates', 0)}.",
        f"Сеть {stats['network_ms']} мс, запись {stats['write_ms']} мс. Листья {stats['leaf_pages']} страниц, без списка SKU {stats['leaf_unproven']}.",
        "Дети пропускаются после сверки контрольных SKU и подтверждения ветвей. Конец списка и две сортировки не гарантируют полноту каталога.",
        f"Сопоставимые полные поддеревья, разница измеренных страниц {stats.get('saved_pages', 'проверяется')}. Возможная экономия на следующем проходе расчётная.",
        f"Четверг 05:00 МСК · {stats.get('decision', 'листья до принятия решения')}. Для смены режима требуются сохранность выборки, полное покрытие и измеренная экономия.",
        f"Время обхода без XML {stats.get('sweep_seconds', 0)} с, XML {stats['xml_seconds']} с. Цель 5–6 ч оценивается только по завершённому проходу.",
        "Контрольные пары, проверки цен, остатков и разрез по сортировкам приведены в comparison.json. Причины по каждому ID приведены в branches.csv.",
    ]
    for old in stats.get("common", []):
        lines.append(
            f"- Контроль {old['plan']} · HTTP {old['measured_http']} · совпало {old['retained']} из {old['archived']} известных SKU · подтверждено вне XML {old['confirmed_extra']} из {old['baseline_extra']}. Включены совместимые страницы этого снимка."
        )
    avoided = [b for b in branches if b["state"] == "covered" and not b["metrics"].get("asc")]
    lines.append(
        f"Без отдельного запроса по данным старших ветвей {len(set(b['term'] for b in avoided))} фраз. Это оценка числа пропущенных стартовых страниц."
    )
    for b in avoided[:5]:
        lines.append(
            f"- Узел {b['node']} · {b['term']} · подтверждено {b['metrics']['seen']} SKU, пропусков в контроле нет."
        )
    if stats.get("checks", {}).get("quotes"):
        check = stats["checks"]
        lines.append(
            f"Контроль котировок {check['quotes']}, остатков {check['quantities']}. Разрывов UUID {check['broken_links']}, утрачено тарифов {check['lost_quotes']}, остатков {check['missing_stock']}."
        )
    for item in stats["comparison"]:
        if item["term"] in stats.get("probes", {}):
            lines.append(
                f"- {item['term']} · asc {item['asc_sku']}, desc {item['desc_sku']}, общих {item['overlap']}, дополнительно вне XML {item['extra_gain']}, доступных новых или восстановленных {item['available_gain']}, HTTP desc {item['http_desc']}."
            )
    for row in stats.get("savings", [])[:20]:
        lines.append(
            f"- {row['term']} · {row['old_pages']} → {row['new_pages']} стр., пропущено {row['missed']} из {row['controls']}."
        )
    write_file(d, "RESULT.md", "\n\n".join(lines) + "\n")
