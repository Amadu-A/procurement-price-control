# app/infrastructure/database/rashwork_offers.py
"""Сверка двух частичных серий одного поставщика внутри транзакции публикации."""

from collections import Counter, defaultdict

from sqlalchemy import text

from app.application.source_ports import SourceFormatError
from app.domain.catalog import normalized

COMPARISON = "rashwork_comparison"
CATALOG = "rashwork_catalog"


def verify_item(previous, row):
    """Не переиспользует код номенклатуры для другого исполнения."""
    constraints = {
        "Условный проход",
        "Номинальное давление",
        "Номинальное давление фланцев",
        "Тип управления",
        "Исполнение под привод",
        "Производитель привода",
        "Модель привода",
        "Напряжение питания",
        "Тип присоединения",
        "Материал корпуса",
        "Материал диска",
        "Материал уплотнения",
        "Материал клина",
        "Материал шара",
        "Материал пластин",
        "Тип действия",
        "Сигнализаторы конечных положений",
    }
    known = {f["name"]: normalized(f["value"]) for f in previous if f["name"] in constraints}
    for f in row["raw"]["param"]:
        label = f["name"]
        if label in known and known[label] != normalized(f["value"]):
            raise SourceFormatError(f"Код {row['source_key']}: изменилось исполнение ({label})")


def key(brand, mpn):
    return normalized(brand), normalized(mpn)


def compatible(left, right):
    """Требует одинаковые тип, DN, PN и непротиворечивые общие технические признаки."""

    def fields(params):
        result = defaultdict(set)
        for p in params:
            result[p["name"]].add((normalized(p["value"]), p.get("unit") or ""))
        return result

    a, b = fields(left), fields(right)
    required = {"Тип изделия", "Условный проход", "Номинальное давление"}
    return required <= a.keys() & b.keys() and all(
        len(a[k]) == len(b[k]) == 1 and a[k] == b[k] for k in a.keys() & b.keys()
    )


async def reconcile(conn, source, rows):
    profile = source["config"].get("parser")
    other = COMPARISON if profile == CATALOG else CATALOG
    entries = await conn.execute(
        text("""
        SELECT o.id, o.original_brand, o.mpn_raw, i.params
        FROM supplier_offers o JOIN supplier_sources s ON o.source_id=s.id
        JOIN LATERAL (SELECT original_payload->'param' AS params FROM price_list_items
            WHERE offer_id=o.id AND source_id=o.source_id AND price_list_id IS NOT NULL AND is_primary
            ORDER BY id DESC LIMIT 1) i ON true
        WHERE o.supplier_id=:supplier AND s.config->>'parser'=:other AND o.is_available_in_source
    """),
        {"supplier": source["supplier_id"], "other": other},
    )
    options = defaultdict(list)
    for entry in entries.mappings():
        options[key(entry["original_brand"], entry["mpn_raw"])].append(entry)
    counts = Counter(key(r["values"].get("brand"), r["values"].get("mpn")) for r in rows)
    current = (
        await conn.execute(
            text(
                """SELECT o.source_item_key,o.original_brand,o.mpn_raw,
                  (SELECT i.original_payload->'param' FROM price_list_items i
                   WHERE i.offer_id=o.id AND i.source_id=o.source_id AND i.is_primary
                   ORDER BY i.id DESC LIMIT 1) AS params
                FROM supplier_offers o WHERE o.source_id=:source"""
            ),
            {"source": source["id"]},
        )
    ).all()
    existing = {r.source_item_key: r.params or [] for r in current}
    existing_models = {key(r.original_brand, r.mpn_raw) for r in current}
    history, promotions = {}, []
    for row in rows:
        if profile == CATALOG and row["source_key"] in existing:
            verify_item(existing[row["source_key"]], row)
        k = key(row["values"].get("brand"), row["values"].get("mpn"))
        if (
            row["source_key"] in existing
            or k in existing_models
            or not all(k)
            or counts[k] != 1
            or len(options[k]) != 1
        ):
            continue
        entry = options[k][0]
        if not compatible(row["raw"]["param"], entry["params"] or []):
            continue
        if profile == COMPARISON:
            history[row["source_key"]] = entry["id"]
        else:
            promotions.append(dict(source=source["id"], code=row["source_key"], offer=entry["id"]))
    if promotions:
        await conn.execute(
            text("""UPDATE supplier_offers SET source_id=:source, source_item_key=:code
            WHERE id=:offer"""),
            promotions,
        )
    return history, len(promotions)
