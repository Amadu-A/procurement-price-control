# app/infrastructure/database/vi_publish.py
"""Атомарная публикация только отсутствующих в принятом XML строк products."""

import json
from collections import Counter

from sqlalchemy import insert, select, text, update

from app.application.source_ports import SourceFormatError
from app.application.vi_openapi import MOSCOW
from app.application.vi_products import read_product
from app.domain.catalog import fingerprint, normalized
from app.domain.product_identity import known
from app.infrastructure.database.characteristics import refresh_products
from app.infrastructure.database.enrichment_jobs import enqueue_observations
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.product_identity import catalog_lock
from app.infrastructure.database.schema import observations, offers


def incompatible(old, values):
    # Код организации не переносим между различными исполнениями по одному результату поиска.
    return any(
        old[a] and values.get(b) and normalized(old[a]) != normalized(values[b])
        for a, b in (("supplier_article", "article"), ("original_brand", "brand"))
    )


def commercial_key(product):
    if not product:
        return None
    return fingerprint(
        [
            product.get(k)
            for k in (
                "name",
                "brandName",
                "productCode",
                "unit",
                "siteUrl",
                "prices",
                "stock",
                "deliveryDates",
            )
        ]
    )


async def publish_page(
    conn,
    publisher,
    source,
    cycle,
    term,
    found,
    observed,
    *,
    manual=False,
    conflicts=None,
    adaptive=False,
):
    sid = source["id"]
    existing = {
        r["source_item_key"]: r
        for r in (
            await conn.execute(
                select(offers)
                .where(offers.c.source_id == sid, offers.c.source_item_key.in_(list(found)))
                .with_for_update()
            )
        ).mappings()
    }
    # При неполном первом ответе повторный SKU учитываем в пересечениях,
    # но сохраняем шанс подтвердить предложение из другой рубрики.
    known_results = {
        r.sku: r
        for r in (
            await conn.execute(
                text("""SELECT sku,outcome IN
              ('created','attached','reactivated','rechecked','xml','unavailable','newer') confirmed,
              signature,disputed,outcome,observed_at FROM vi_results WHERE cycle_id=:cycle
              AND sku=ANY(CAST(:keys AS text[])) AND outcome NOT IN ('no_exact','truncated','repeated')"""),
                dict(cycle=cycle, keys=list(found)),
            )
        ).all()
    }
    records = {}
    rows = []
    incoming = []
    targets = {}
    stats = Counter()
    changed = set()
    for sku, raw in found.items():
        prior = known_results.get(sku)
        if prior:
            stats["duplicates"] += 1
        else:
            stats["unique_skus"] += 1
        update_prior = bool(
            adaptive
            and prior
            and prior.confirmed
            and prior.outcome not in ("xml", "newer")
            and observed > prior.observed_at
            and raw
            and prior.signature != commercial_key(raw)
        )
        if prior and prior.confirmed and not update_prior:
            if adaptive and observed < prior.observed_at:
                continue
            if conflicts is not None and prior.outcome != "xml":
                code = commercial_key(raw)
                if prior.signature and prior.signature != code:
                    conflicts[sku] = raw
                    if not prior.disputed:
                        await conn.execute(
                            text("""UPDATE vi_results SET disputed=true
                           WHERE cycle_id=:cid AND sku=:sku"""),
                            dict(cid=cycle, sku=sku),
                        )
                        stats["disputed"] += 1
                elif not prior.signature and code:
                    await conn.execute(
                        text("""UPDATE vi_results SET signature=:sig WHERE
                        cycle_id=:cid AND sku=:sku"""),
                        dict(cid=cycle, sku=sku, sig=code),
                    )
            if (
                existing.get(sku)
                and existing[sku]["vi_state"] is None
                and existing[sku]["is_available_in_source"]
            ):
                stats["xml_repeats"] += 1
            continue
        old = existing.get(sku)
        prev = (old or {}).get("vi_state") or {}
        result = records[sku] = dict(
            cycle=cycle,
            sku=sku,
            term=term,
            observed=observed,
            offer=old["id"] if old else None,
            product=old["product_id"] if old else None,
            previous=None,
            signature=None,
            supply=None,
            outcome="ambiguous",
            adaptive=adaptive,
        )
        if old and old["vi_state"] is None and old["is_available_in_source"]:
            result["outcome"] = "xml"
            continue
        if not raw:
            continue
        result["signature"] = commercial_key(raw)
        try:
            values, state = read_product(raw, source["config"].get("region_id", MOSCOW), observed)
            facts = known(values)
            state["fingerprint"] = fingerprint(
                [facts, raw.get("technicalSpecifications"), raw.get("weightAndDimensions")]
            )
        except (SourceFormatError, ValueError, TypeError, AttributeError):
            result["outcome"] = "invalid"
            continue
        if old and old["updated_at"] > observed:
            result["outcome"] = "newer"
            continue
        if old and incompatible(old, values):
            continue
        supply = state["status"]
        result["supply"] = supply
        if update_prior and supply == "unknown":
            result["outcome"] = "unconfirmed"
            continue
        if supply in ("zero", "unknown"):
            result["outcome"] = "unavailable" if supply == "zero" else "unconfirmed"
            if old:
                result["previous"] = json.dumps(dict(old), ensure_ascii=False, default=str)
                patch = {"vi_state": {**prev, "last_check": state}, "updated_at": observed}
                if supply == "zero":
                    patch.update(vi_state=state, is_available_in_source=False)
                    if old["is_available_in_source"]:
                        changed.add(old["product_id"])
                await conn.execute(update(offers).where(offers.c.id == old["id"]).values(**patch))
            continue
        if not old and not values["brand"]:
            result["outcome"] = "invalid"
            continue
        if old:
            targets[sid, sku] = old["product_id"]
            result["previous"] = json.dumps(dict(old), ensure_ascii=False, default=str)
            result["outcome"] = "rechecked" if old["is_available_in_source"] else "reactivated"
            for a, b in (
                ("article", "supplier_article"),
                ("brand", "original_brand"),
                ("mpn", "mpn_raw"),
                ("info_url", "product_url"),
            ):
                if not values.get(a):
                    values[a] = old[b]
            if prev.get("fingerprint") != state["fingerprint"] or not old["is_available_in_source"]:
                changed.add(old["product_id"])
        else:
            incoming.append(((sid, sku), values, {}))
        rows.append(
            dict(
                source_key=sku,
                values=values,
                vi_state=state,
                raw={
                    "products": raw,
                    "quote_region_id": state["region"],
                    "quote_observed_at": observed.isoformat(),
                    "_identity": known(values),
                    "_groups": values["category_path"],
                },
            )
        )
    if incoming:
        # Используем индексный отбор кандидатов и штатный режим дополнения без переноса чужих связей.
        plan, cards = await publisher.identity.plan(conn, incoming, dict(source, recovery=True))
        if plan.moves or plan.redirects or plan.replaced:
            raise SourceFormatError("Предложение ВИ требует отдельного решения по связям")
        plan.cards = {k: v for k, v in plan.cards.items() if k not in cards}
        await publisher.identity.apply(conn, plan, cards, "vi_products")
        targets.update(plan.targets)
        added = set()
        for key, _, _ in incoming:
            pid = targets[key]
            changed.add(pid)
            records[key[1]]["outcome"] = "attached" if pid in cards or pid in added else "created"
            added.add(pid)
    if rows:
        links = {}
        totals = Counter()
        await publisher.apply_batch(conn, source, rows, links, totals, targets, None, {}, set())
        stats["new_versions"] += totals["new_versions"]
        items = []
        for row in rows:
            sku = row["source_key"]
            oid, vid = links[sku]
            records[sku].update(offer=oid, product=targets[sid, sku])
            if row["values"]["price_flags"]["price"] == "missing":
                stats["without_price"] += 1
            items.append(
                dict(
                    source_id=sid,
                    offer_id=oid,
                    offer_version_id=vid,
                    source_item_key=sku,
                    external_id=f"{cycle}:{sku}:{observed.isoformat()}"
                    if adaptive
                    else f"{cycle}:{sku}",
                    is_primary=True,
                    price_list_id=None,
                    observed_at=observed,
                    source_url=source["url"] + "/v1/products",
                    original_payload=row["raw"],
                )
            )
        await conn.execute(insert(observations), items)
    if manual:
        if not rows and not any(r["outcome"] == "unavailable" for r in records.values()):
            raise SourceFormatError("Доступность или данные дополнения ВИ не подтверждены")
    elif records:
        await conn.execute(
            text("""INSERT INTO vi_results(cycle_id,sku,term,outcome,supply,offer_id,product_id,observed_at,previous,signature)
            VALUES(:cycle,:sku,:term,:outcome,:supply,:offer,:product,:observed,CAST(:previous AS jsonb),:signature)
            ON CONFLICT(cycle_id,sku) DO UPDATE SET term=excluded.term,observed_at=excluded.observed_at,
            outcome=excluded.outcome,supply=excluded.supply,offer_id=excluded.offer_id,
            product_id=excluded.product_id,previous=CASE WHEN vi_results.outcome IN ('created','attached') THEN NULL ELSE coalesce(vi_results.previous,excluded.previous) END,signature=excluded.signature,disputed=false
            WHERE (vi_results.outcome IN ('no_exact','truncated','repeated','unconfirmed','invalid','ambiguous')
                 OR (:adaptive AND excluded.observed_at>vi_results.observed_at AND excluded.outcome IN ('rechecked','reactivated','unavailable')
                   AND vi_results.outcome NOT IN ('xml','newer')))
              AND excluded.observed_at >= vi_results.observed_at"""),
            list(records.values()),
        )
        for r in records.values():
            stats[r["outcome"]] += 1
            if r["supply"] in ("stock", "order"):
                stats[r["supply"]] += 1
    if changed:
        await refresh_products(conn, list(changed))
        await enqueue_observations(conn, list(changed))
    return stats


async def rollback(conn, sid, cycle, skus):
    """Отменяет только видимость и текущую версию конкретных SKU без удаления наблюдений."""
    if not cycle or not skus or len(skus) > 100:
        raise Conflict("Укажите --cycle и от 1 до 100 точных --sku")
    await catalog_lock(conn)
    affected = set()
    for sku in set(skus):
        restored = await conn.scalar(
            text("""WITH target AS (
             UPDATE supplier_offers o SET vi_state=m.previous,updated_at=clock_timestamp()
             FROM vi_confirmation_changes m JOIN vi_cycles c ON c.id=m.cycle_id
             WHERE o.source_id=:sid AND o.source_item_key=:sku AND m.cycle_id=:cid
             AND c.source_id=o.source_id AND c.status NOT IN ('running','queued')
             AND m.offer_id=o.id AND m.changed_at=o.updated_at AND m.restored_at IS NULL
             RETURNING o.id)
             UPDATE vi_confirmation_changes SET restored_at=clock_timestamp()
             WHERE cycle_id=:cid AND offer_id IN (SELECT id FROM target) RETURNING offer_id"""),
            dict(sid=sid, cid=cycle, sku=sku),
        )
        if restored:
            continue
        row = (
            (
                await conn.execute(
                    text("""SELECT r.previous,o.id,o.product_id,o.updated_at,r.observed_at,
              c.status,o.vi_state FROM vi_results r JOIN vi_cycles c ON r.cycle_id=c.id
              JOIN supplier_offers o ON o.id=r.offer_id AND r.product_id=o.product_id
              WHERE r.cycle_id=:cid AND r.sku=:sku AND o.source_id=:sid AND c.source_id=:sid
              AND r.outcome IN ('created','attached','reactivated','rechecked','unavailable')
              AND o.vi_state IS NOT NULL AND NOT EXISTS (
                 SELECT 1 FROM price_list_items p WHERE p.offer_id=o.id AND p.observed_at>r.observed_at)
              FOR UPDATE OF o,c,r"""),
                    dict(cid=cycle, sku=sku, sid=sid),
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            not row
            or row["status"] in ("running", "queued")
            or row["vi_state"].get("checked_at") != row["observed_at"].isoformat()
            or row["vi_state"].get("last_check")
        ):
            raise Conflict("Остановите цикл и проверьте, что нет более свежих данных по SKU " + sku)
        if row["previous"]:
            await conn.execute(
                text("""UPDATE supplier_offers o SET (
              supplier_article,mpn_raw,original_name,original_manufacturer,original_brand,
              source_group_path,product_url,current_version_id,vi_state,is_available_in_source,last_seen_at,updated_at)
              = (p.supplier_article,p.mpn_raw,p.original_name,p.original_manufacturer,p.original_brand,
              p.source_group_path,p.product_url,p.current_version_id,p.vi_state,p.is_available_in_source,p.last_seen_at,now())
              FROM jsonb_populate_record(NULL::supplier_offers,CAST(:prev AS jsonb)) p WHERE o.id=:oid"""),
                dict(prev=json.dumps(row["previous"]), oid=row["id"]),
            )
        else:
            await conn.execute(
                update(offers)
                .where(offers.c.id == row["id"])
                .values(
                    is_available_in_source=False,
                    updated_at=text("now()"),
                    vi_state=dict(status="withdrawn", effective_quantity="0", source="products"),
                )
            )
        await conn.execute(
            text("UPDATE vi_results SET outcome='withdrawn' WHERE cycle_id=:cid AND sku=:sku"),
            dict(cid=cycle, sku=sku),
        )
        affected.add(row["product_id"])
    await refresh_products(conn, list(affected))
    await enqueue_observations(conn, list(affected))
    return dict(withdrawn=len(set(skus)), cycle=cycle)
