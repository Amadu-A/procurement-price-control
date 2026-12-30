# app/domain/catalog_characteristics.py
"""Наборы характеристик из отдельных наблюдений поставщика."""

import hashlib
import json
import re
from collections import Counter, defaultdict

from app.domain.characteristics import dictionary
from app.domain.terms import area_for
from app.domain.valve_requirements import SUPPLEMENT_VERSION, valve_properties


def _columns(raw: dict):
    """Возвращает исходные тройки. Коммерческие поля сюда не входят."""

    def unpack(entries):
        if isinstance(entries, dict):
            entries = (
                [entries]
                if "name" in entries
                else [
                    {"name": k, **(v if isinstance(v, dict) else {"value": v})}
                    for k, v in entries.items()
                ]
            )
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and entry.get("name") and entry.get("value") is not None:
                yield str(entry["name"]), str(entry["value"]), str(entry.get("unit") or "")

    params = list(unpack(raw.get("param")))
    yield from params
    if raw.get("kipa") is True and params:
        # Серия и единица уже включены в проверенные параметры насосов.
        return
    yield from unpack(raw.get("technicalSpecifications"))
    for key, label in dictionary().data["normalization"]["source_fields"].items():
        if raw.get(key):
            # Название исполнения в нормализованном поле и в исходной колонке
            # может различаться только регистром (например, IN CLAD Grey).
            if key == "execution" and any(
                n == label and not u and v.casefold() == str(raw[key]).casefold()
                for n, v, u in params
            ):
                continue
            yield label, str(raw[key]), ""
    if raw.get("unit"):
        yield "unit", str(raw["unit"]), ""
    dimensions = raw.get("weightAndDimensions")
    if isinstance(dimensions, dict):
        for key, value in sorted(dimensions.items()):
            label = dictionary().data["normalization"]["api_fields"].get(key)
            if value is not None and label:
                yield label[0], str(value), label[1]
            elif value is not None:
                yield key, str(value), ""


_UNIT = re.compile(
    r"(?i)^(.+?)\s*(?:,\s*|\s*[\[(])\s*(мм|см|м|мкм|кг|г|МПа|бар|Гц|Вт|кВт|В|А|°[CС]|л|мм²|м²)\s*[\])]?$"
)
_COMMERCIAL = re.compile(
    r"(?i)^(?:цена(?!\s+деления)|стоимость|ндс|остаток(?: на складе)?$|наличие(?: на складе)?$|скидка|код (?:поставщика|продавца)|номер строки|артикул поставщика|№\s*(?:п/п)?$|price|stock|sku|vat|row_number)\b"
)
_LDRF_COMMERCIAL = re.compile(
    r"(?i)\b(?:МОЦ|РРЦ|склад(?:ы|ах)?|остат(?:ки|ок)|тарифы?|персональная цена|warehouseStocks|priceType|availableQuantity|"
    r"кратность заказа|минимальн\w* (?:партия|заказ)|ссылк\w*|url|сайт)\b"
)
_LINK = re.compile(r"(?i)(?:https?://|www\.|href\s*=|^//\w)")
_NOMINAL = re.compile(r"(?i)(?:DN|Ду)?\s*(\d+(?:[.,]\d+)?)\s*(?:мм)?[ ,;]+([ФВНМР]/[ФВНМР])")


def ldrf_technical(name: str, value: str) -> bool:
    """«Среда» — перечень совместимых веществ. Он остаётся в исходных properties."""
    return (
        name.casefold() != "среда"
        and not _COMMERCIAL.search(name)
        and not _LDRF_COMMERCIAL.search(name)
        and not _LINK.search(value)
    )


def columns(raw):
    """Связь нормализованных полей с неподменённой ячейкой или полем API."""
    for original in _columns(raw):
        name, value, unit = (s.strip() for s in original)
        if not value or value in {"—", "-", "–"} or _COMMERCIAL.search(name):
            continue
        if raw.get("ldrf"):
            if not ldrf_technical(name, value):
                continue
            if name.casefold() == "номинальный диаметр, dn":
                name = "Номинальный диаметр"
        if not unit and (m := _UNIT.fullmatch(name)):
            name, unit = m.groups()
        if name.lower() in {
            "условный проход",
            "dn",
            "ду",
            "диаметр условный",
            "номинальный диаметр",
        } and (m := _NOMINAL.fullmatch(value)):
            yield original, ("Условный проход", m[1], "")
            yield original, ("Присоединение", m[2].lower(), "")
        else:
            yield original, (name, value, unit)


def raw_parameters(raw: dict):
    for _, field in columns(raw):
        yield field


def triplet(fact):
    return fact["name"], fact["value"], fact["unit"] or ""


def objects(values):
    return [{"name": n, "value": v, "unit": u or None} for n, v, u in sorted(values)]


def snapshot_values(primary, source):
    """Факты одного наблюдения с восстановлением компактно сохранённых общих значений."""
    omitted = set(source.get("excluded", []))
    return [f for f in primary if f["name"] not in omitted] + source.get("additional", [])


def visible_attributes(attributes: dict, offer_ids: set[str]) -> dict:
    """Публичная проекция происхождения без изменения признаков товара и связей в БД."""
    result = dict(attributes)
    # Ключ исходной строки для объединения карточек может относиться к архивному прайсу.
    result.pop("identity_anchor", None)
    meta = attributes.get("characteristic_provenance")
    if not meta:
        return result
    sources = [
        row
        for row in meta.get("sources", ())
        if row.get("signature") and row["signature"][0] in offer_ids
    ]
    visible = dict(meta, sources=sources)
    if "text_sources" in meta:
        visible["text_sources"] = [
            row for row in meta["text_sources"] if row.get("offer_id") in offer_ids
        ]
    group = meta.get("reference_group")
    if group and not any(row.get("group") == group for row in sources):
        visible.update(reference_group=None, authoritative=False)
    if visible != meta:
        # Индексный текст объединяет фрагменты всех источников без привязки к предложению.
        result.pop("characteristic_text", None)
    result["characteristic_provenance"] = visible
    return result


def effective_values(snapshots):
    """Для одного SKU берёт поле из новейшего наблюдения, где поставщик его указал."""
    result = {}
    dates = {}
    for observed_at, values in snapshots:
        by_name = defaultdict(set)
        for n, v, u in values:
            by_name[n].add((n, v, u))
        for n, alternatives in by_name.items():
            if n not in result:
                result[n] = alternatives
                dates[n] = observed_at
            elif dates[n] == observed_at:
                result[n].update(alternatives)
    return set().union(*result.values()) if result else set()


def compose(observations: list, previous: dict):
    """Дополняет эталон только проверенными полями и сохраняет собственные данные каждого SKU."""
    d = dictionary()
    ordered = sorted(
        observations,
        key=lambda r: (
            str(r.get("observed_at") or ""),
            r.get("observation_id") or 0,
            str(r["offer_id"]),
            r["origin"],
        ),
        reverse=True,
    )
    records = []
    seen = set()
    for row in ordered:
        cells = list(columns(row["raw"])) if row["raw"] else []
        params = [field for _, field in cells]
        if not params:
            continue
        digest = hashlib.sha256(json.dumps(params, ensure_ascii=False).encode()).hexdigest()
        if first := row["raw"].get("ldrf_first_dn"):
            digest = hashlib.sha256(f"{digest}:DN:{first}".encode()).hexdigest()
        if origin := row["raw"].get("variant_source"):
            digest = hashlib.sha256(
                json.dumps([digest, origin], sort_keys=True).encode()
            ).hexdigest()
        signature = (str(row["offer_id"]), str(row["source_id"]), row["origin"], digest)
        if signature not in seen:
            group = (
                str(row.get("supplier_id") or row["source_id"]),
                str(row.get("sku") or row["offer_id"]),
            )
            records.append((signature, row, cells, group, bool(row.get("reference"))))
            seen.add(signature)
    if (
        previous.get("revision") == d.revision
        and previous.get("version") == d.version
        and [
            (
                tuple(s["signature"]),
                tuple(s.get("group", ())),
                s.get("reference"),
                s.get("supplement", False),
            )
            for s in previous["sources"]
        ]
        == [
            (signature, group, reference, SUPPLEMENT_VERSION if row.get("supplement") else False)
            for signature, row, _, group, reference in records
        ]
    ):
        return None
    sources, snapshots, groups = [], [], defaultdict(list)
    versions = defaultdict(set)
    preferred = None
    best = None
    for signature, row, cells, group, reference in records:
        values, issues, bindings = set(), [], []
        area = area_for(row.get("title", ""))
        for _, (name, value, unit) in cells:
            n, v, u, issue = d.normalized(name, value, unit, area)
            link = d.describe(name, unit, area)
            if n == "Условный проход" and row["raw"].get("ldrf_first_dn") == v and not issue:
                # Отдельный DN150 подтверждает только первую часть «Ду150/125».
                n = "Первый условный проход"
                link = d.describe(n, unit, area)
            if issue:
                if any(
                    row["raw"].get(k) is True
                    for k in (
                        "fiztech",
                        "adl",
                        "valtec",
                        "ldrf",
                        "cnp",
                        "ridan",
                        "metallservis",
                        "newinex",
                        "kipa",
                    )
                ):
                    # Ячейка и привязка к исполнению проверены профильным парсером.
                    # Сохраняем исходную подпись, не создавая строгий алиас в словаре.
                    values.add((name, value, unit))
                    versions[name].add((value, unit))
                issues.append(
                    dict(
                        link,
                        name=name,
                        value=value,
                        unit=unit or None,
                        canonical=n,
                        reason=issue,
                        evidence=f"{name} {value} {unit}".strip(),
                        operator="=",
                        usage=["search"],
                    )
                )
                continue
            bindings.append([name, link["definition_id"], link["alias_id"], n])
            values.add((n, v, u or ""))
            versions[n].add((v, u or ""))
        groups[group].append((str(row.get("observed_at") or ""), values))
        rank = (
            reference,
            # Новая выгрузка CNP дополняет общую карточку, сохраняя эталон
            # существующих продавцов и порядок выбора среди них.
            not (
                row["raw"].get("cnp")
                or row["raw"].get("ridan")
                or row["raw"].get("metallservis")
                or row["raw"].get("newinex")
                or row["raw"].get("kipa")
            ),
            str(row.get("observed_at") or ""),
            row.get("observation_id") or 0,
        )
        if values and (best is None or rank > best):
            preferred, best = group, rank
        sources.append(
            dict(
                signature=list(signature),
                observation_id=row.get("observation_id"),
                **(
                    {"variant_source": row["raw"]["variant_source"]}
                    if row["raw"].get("variant_source")
                    else {}
                ),
                observed_at=str(row.get("observed_at") or ""),
                group=list(group),
                reference=reference,
                issues=issues,
                bindings=bindings,
                area=area,
                **(
                    {"cells": [[original, field] for original, field in cells if original != field]}
                    if any(a != b for a, b in cells)
                    else {}
                ),
                **({"supplement": SUPPLEMENT_VERSION} if row.get("supplement") else {}),
            )
        )
        snapshots.append(values)
    effective = {k: effective_values(observations) for k, observations in groups.items()}
    for group in {tuple(s["group"]) for s in sources if s.get("supplement")}:
        effective[group] = valve_properties(effective[group], groups[group][0][1])
    primary = effective.get(preferred, set())
    counts = Counter(t[0] for t in primary)
    primary = {t for t in primary if counts[t[0]] == 1}
    current = defaultdict(set)
    for fields in effective.values():
        for n, v, u in fields:
            current[n].add((v, u))
    # Отсутствие поля у эталона не отменяет проверенные параметры того же изделия.
    # Дополнение принадлежит только своему SKU, даже когда оно показано в общей карточке.
    added = {
        fact
        for src, values in zip(sources, snapshots, strict=True)
        if src.get("supplement")
        for fact in values & effective[tuple(src["group"])]
        if fact[0] not in counts and len(current[fact[0]]) == 1
    }
    primary.update(added)
    for src, values in zip(sources, snapshots, strict=True):
        src["additional"] = objects(values - primary)
        src["excluded"] = sorted({t[0] for t in primary - values})
    return {
        "characteristics": objects(primary),
        "characteristic_provenance": {
            "version": d.version,
            "revision": d.revision,
            "sources": sources,
            "reference_group": list(preferred) if preferred is not None else None,
            "authoritative": bool(best and best[0]),
            **({"supplement_names": sorted(n for n, _, _ in added)} if added else {}),
            "conflicts": sorted(n for n, values in versions.items() if len(values) > 1),
            "current_conflicts": sorted(n for n, values in current.items() if len(values) > 1),
        },
    }
