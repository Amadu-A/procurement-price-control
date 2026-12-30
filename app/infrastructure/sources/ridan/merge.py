# app/infrastructure/sources/ridan/merge.py
"""Сведение вхождений Ридан. У каждого тарифа собственные дата, валюта и основание."""

import re
from collections import Counter, defaultdict
from decimal import ROUND_HALF_UP, Decimal

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint

VERSION = "ridan-v1"
CONDITIONAL = "у.е."
_FIELDS = """code name model group group_title original sheet page row file cell unit pack
availability discount net gross rub pack_net pack_gross min_stock min_order stock_program
vat_rate ambiguous_code variant""".split()


def _project(amount: str | None) -> str | None:
    if not amount:
        return None
    value = Decimal(str(amount)).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    if not value.is_finite() or value <= 0:
        raise SourceFormatError("Ридан · недопустимое числовое значение")
    return format(value, "f")


def _terms(row: dict, series: str, edition: dict) -> dict:
    key = "thermal_zip" if series == "thermal" else series
    document = edition["files"][key]
    raw = row["raw"]
    result = {k: row.get(k) for k in _FIELDS}
    warnings = list(raw.get("warnings") or [])
    for field in ("warning", "review"):
        if raw.get(field):
            warnings.append(str(raw[field]))
    if raw.get("disputed_columns"):
        warnings.append("В справочнике расходятся параметры. Нужна проверка исполнения")
    if row.get("ambiguous_code"):
        warnings.append("Код неоднозначен. Требуется уточнить модель")
    if row["status"] in {"blocked", "conflict"}:
        warnings.append(
            "Временно не поставляется"
            if row["status"] == "blocked"
            else "Цена заблокирована до уточнения у поставщика"
        )
    if "thermal_pdf" in edition["files"]:
        pdf = raw.get("pdf") or {}
        result.update(
            pdf_url=edition["files"]["thermal_pdf"]["url"],
            pdf_net=pdf.get("net"),
            pdf_gross=pdf.get("gross"),
            pdf_availability=raw.get("legend", {}).get(pdf.get("status"), pdf.get("status")),
        )
    original = row.get("currency") or CONDITIONAL
    context = raw.get("context")
    condition = raw.get("rate_condition") or raw.get("currency")
    if isinstance(context, dict):
        condition = context.get("currency") or condition
    # Коэффициент должен присутствовать в применимой сноске самого документа.
    factor = None
    if row.get("rub"):
        if raw.get("rate_G1"):
            condition = f"{condition} · {raw['rate_G1']} ₽ по книге"
    elif original == CONDITIONAL:
        if condition and re.search(r"1\s*Евро\s+ЦБ\s*\+\s*5\s*%", condition, re.I):
            factor = "1.05"
        elif condition == CONDITIONAL:
            condition = None
    elif original == "EUR":
        warnings.append("EUR указан прямо. Условия оплаты требуют уточнения")
        condition = None
    if series in {"scroll", "piston_r", "mche"}:
        result["vat_rate"] = "22"
    elif match := re.search(r"(\d+)\s*%", str(raw.get("vat") or "")):
        result["vat_rate"] = match[1]
    result.update(
        series=series,
        price_kind=row["status"],
        section=document["section"],
        filename=document["filename"],
        url=document["url"],
        price_date=edition["stamp"],
        original_currency=original,
        rate_condition=condition,
        rate_factor=factor,
        warnings=warnings,
    )
    return result


def _contents(documents: dict) -> tuple[dict, set]:
    links = defaultdict(list)
    components = defaultdict(lambda: defaultdict(Counter))
    for series, doc in documents.items():
        for link in doc["links"]:
            if link["kind"] == "component":
                components[link["from_code"]][series][link["to_code"]] += int(
                    link.get("quantity") or 1
                )
            for code in {link.get("to_code"), link.get("from_code")} - {None, "", "-"}:
                links[code].append(dict(link, series=series))
    disputes = {
        k
        for k, sets in components.items()
        if len({tuple(sorted(v.items())) for v in sets.values()}) > 1
    }
    return links, disputes


def _money(terms: dict, blocked: bool) -> dict:
    currency = (
        "RUB" if terms["rub"] else "EUR" if terms["rate_factor"] else terms["original_currency"]
    )
    if currency == CONDITIONAL:
        terms["source_currency"] = CONDITIONAL
        currency = None
    status = terms["price_kind"]
    gross = net = None
    if blocked:
        status = "missing"
    elif status == "numeric":
        gross = _project(terms["rub"] or terms["gross"])
        net = None if terms["rub"] else _project(terms["net"])
        if not (gross or net):
            raise SourceFormatError("Ридан · пустой числовой тариф")
    elif status != "on_request":
        status = "missing"
    return dict(
        currency=currency,
        price_with_vat=gross,
        price_without_vat=net,
        listed_price=gross or net,
        price_flags={"listed_price": status},
        vat_rate=terms["vat_rate"],
        vat_mode="included" if gross else "excluded" if net else "unknown",
    )


def _rounded(t: dict, field: str) -> Decimal | None:
    return (
        Decimal(str(t[field])).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        if t.get(field)
        else None
    )


def _combine(entries: list, links: list, disputed: bool) -> tuple[dict, dict]:
    # Более ранняя отдельная книга насосов не становится вновь действующей
    # из-за пропуска кода в позднем полном прайсе.
    entries.sort(key=lambda pair: (pair[1]["series"] != "thermal", pair[1]["series"]))
    base = entries[0][0]
    tariffs = [t for _, t in entries]
    if disputed:
        for t in tariffs:
            if t["series"] == "kits":
                t["price_kind"] = "conflict"
                t["warnings"].append("В лифлете указан другой состав комплекта")
    if tariffs[0]["series"] == "thermal":
        for t in tariffs[1:]:
            if t["series"] == "pumps" and (t["price_date"] or "") < (
                tariffs[0]["price_date"] or ""
            ):
                t["history"] = True
                if _model(t) != _model(tariffs[0]):
                    t["warnings"].append("Исполнение в прежней книге отличается")
            elif t["series"] == "pumps" and (t["price_date"] or "") > (
                tariffs[0]["price_date"] or ""
            ):
                tariffs[0]["history"] = True
    current = [t for t in tariffs if not t.get("history")]
    valid = [t for t in current if t["price_kind"] == "numeric"]
    eligible = [t for t in valid if t["rub"] and t["price_date"]]
    selected = (eligible or valid or current)[0]
    terms = dict(selected)
    warnings = list(dict.fromkeys(str(msg) for t in current for msg in t["warnings"]))
    blocked = any(t["price_kind"] in {"conflict", "blocked"} for t in current)
    for field in ("net", "gross", "rub"):
        for iso in {t["original_currency"] for t in valid}:
            amounts = {
                _rounded(t, field) for t in valid if t["original_currency"] == iso and t[field]
            }
            if len(amounts) > 1:
                warnings.append("В действующих публикациях расходятся суммы одного тарифа")
                blocked = True
    if blocked and selected["price_kind"] == "numeric":
        terms["price_kind"] = "conflict"
    if len({t["availability"] for t in current if t["availability"]}) > 1:
        terms["availability"] = "Наличие требует уточнения"
    if selected["series"] == "floor_heat":
        base = next(r for r, t in entries if t is selected)
    if not selected["price_date"]:
        warnings.append("Неизвестна дата действия тарифа")
    if selected.get("ambiguous_code"):
        blocked = True
    terms.update(
        ridan=True,
        retail_only=True,
        price_labels=dict(
            listed_price="Розничная цена · ориентир",
            price_with_vat="С НДС · ориентир",
            price_without_vat="Без НДС · ориентир",
        ),
        unconfirmed_price_unit=not selected["unit"],
        warnings=warnings,
        warning=" · ".join(warnings),
        tariffs=tariffs,
        links=links,
    )
    return base, dict(source_terms=terms, prices=_money(terms, blocked))


def _model(row: dict) -> str:
    return "".join((row.get("model") or "").upper().split())


def _residual(base: dict) -> str | None:
    """Только собственное описание. DN совместимого клапана не относится к ЗИП."""
    original = str(base.get("original") or "")
    text = re.split(
        r"\b(?:упаковка|совместим\w*|для (?:клапан\w*|термостат\w*|[A-Z]{2,}\b))",
        original,
        maxsplit=1,
    )[0].strip()
    if re.search(r"\d\s*(?:[Вв]т?|мм|[°º]\s*[СC]|кВт|Гц|мА)\b|[МM]\d+[×хx]\d", text):
        return text
    return None


def _materialize(entries: list, links: list, disputed: bool, stable: str) -> dict:
    base, quote = _combine(entries, links, disputed)
    terms = quote["source_terms"]
    unit = terms["unit"]
    code = base.get("code")
    values = dict(
        name=base["name"],
        article=code,
        mpn=code,
        brand="Ридан",
        model=base.get("model"),
        category_path=[terms["section"], base["group"]]
        if base.get("group")
        else [terms["section"]],
        **quote["prices"],
    )
    if unit:
        values.update(unit=unit, price_unit=unit, price_quantity="1")
    if base.get("ambiguous_code"):
        values["configuration_key"] = stable
    params = []
    seen = set()
    for r, t in entries:
        if t.get("history") or t["series"] == "kits" and disputed:
            continue
        for param in r["params"]:
            key = tuple(str(param.get(k) or "") for k in ("name", "value", "unit"))
            if key not in seen and key[0] and key[1]:
                params.append(param)
                seen.add(key)
    raw = dict(
        ridan=True,
        param=params,
        unit=unit,
        source_terms=terms,
        param_sources={p["name"]: p.get("source") for p in params},
        occurrences=[r for r, _ in entries],
        residual=None if params else _residual(base),
    )
    return dict(source_key=stable, primary=True, values=values, raw=raw)


def build(documents: dict, active: dict) -> SourcePriceList:
    """Сохраняем полную историю и отдельные связи без предложения в той же транзакции."""
    links, disputed = _contents(documents)
    grouped = defaultdict(list)
    groups = []
    rows = []
    primary = {(r["code"], _model(r)) for r in documents.get("thermal", {}).get("rows", [])}
    later_catalog = (active.get("thermal", {}).get("stamp") or "") > (
        active.get("pumps", {}).get("stamp") or ""
    )
    for series, doc in documents.items():
        evidence = dict(
            files=active[series]["files"], links=doc["links"], held=[], report=doc.get("report", {})
        )
        groups.append(dict(series=series, evidence=evidence))
        for row in doc["rows"]:
            if row.get("hidden") or row["raw"].get("hidden_row") or row["raw"].get("hidden_sheet"):
                evidence["held"].append(row)
                continue
            code = row.get("code")
            if not code and row["status"] != "on_request":
                raise SourceFormatError("Ридан · нет заказного кода")
            # Для исправленного в следующей книге двойного кода не делаем алиас
            # и не добавляем к данным новой модели свойства прежней строки.
            if series == "pumps":
                if later_catalog and (code, _model(row)) not in primary:
                    evidence["held"].append(row)
                    continue
                if row.get("variant") and not later_catalog:
                    row = dict(row, ambiguous_code=True)
            suffix = row.get("variant") if row.get("ambiguous_code") else None
            identity = [code, suffix] if code else [series, None, row.get("variant") or row["name"]]
            grouped["ridan:" + fingerprint(identity)].append(
                (row, _terms(row, series, active[series]))
            )
    for stable, entries in grouped.items():
        code = entries[0][0].get("code")
        row = _materialize(entries, links.get(code, []), code in disputed, stable)
        row.update(sheet="Ридан", row=len(rows) + 1)
        rows.append(row)
    statuses = Counter(r["values"]["price_flags"]["listed_price"] for r in rows)
    if not statuses["numeric"]:
        raise SourceFormatError("Ридан · нет подтверждённых тарифов")
    counts = dict(
        product_rows=len(rows),
        unique_items=len(rows),
        priced_rows=statuses["numeric"],
        file_format="zip",
        price_statuses=dict(statuses),
        errors=0,
        disputed_kits=sorted(disputed),
        residual_rows=sum(bool(r["raw"]["residual"]) for r in rows),
        held=sum(len(g["evidence"]["held"]) for g in groups),
    )
    return SourcePriceList(None, rows, groups, counts, [], VERSION)
