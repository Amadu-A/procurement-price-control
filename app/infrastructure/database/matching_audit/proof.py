# app/infrastructure/database/matching_audit/proof.py
"""Разбор свидетельств для аудита. Выводы не передаются в механизм присвоения UUID."""

import json
import re
from collections import Counter
from decimal import Decimal

from app.domain.catalog import fingerprint, normalized
from app.domain.characteristics import decimal_text
from app.domain.product_identity import FIELDS, known
from app.domain.xlsx_profile import normalize_unit
from app.infrastructure.database.matching_audit.technical_proof import (
    check_quotes,
    compare_measures,
    technical,
)

_AMOUNTS = (
    "wholesale_price",
    "retail_price",
    "listed_price",
    "price_with_vat",
    "price_without_vat",
)
_TERMS = (
    "currency",
    "vat_mode",
    "vat_rate",
    "price_quantity",
    "pack_quantity",
    "minimum_order_quantity",
    "order_increment",
    "discount_included",
    "payment_terms",
    "delivery_terms",
    "lead_time_days",
    "organization_guid",
    "project_code",
    "contract_guid",
    "valid_from",
    "valid_until",
    "source_type",
)
_COMPARE = (
    "source_id",
    "supplier_id",
    "source_item_key",
    "sheet_name",
    "supplier_article",
    "original_name",
    "brand",
    "manufacturer",
    "mpn",
    "model",
    "series",
    "execution",
    "configuration_key",
    "dimensions",
    "unit",
    "package",
    "price_date",
    "price",
    "price_status",
    "delivery_mode",
    "manufacturing_group",
    "terms",
    "tariffs",
)
_DASH = str.maketrans("‐‑–−", "----")
# Полная модель с четырёхзначным током. Только при явном изготовителе.
_DRIVE = re.compile(r"vf-(?:11|51|101)-p[a-z0-9]+-\d{4}(?:-[a-zа-я0-9]+){4,}")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def _code(value) -> str:
    return normalized(value).translate(_DASH)


def _identity(row: dict, raw: dict) -> dict:
    """У старых наблюдений может не быть _identity. Берём только поля этого предложения."""
    own = {k: raw[k] for k in FIELDS if raw.get(k)}
    for dest, key in (
        ("name", "original_name"),
        ("mpn", "mpn_raw"),
        ("article", "supplier_article"),
        ("manufacturer", "original_manufacturer"),
        ("brand", "original_brand"),
    ):
        if row.get(key):
            own[dest] = row[key]
    own.update(raw.get("_identity") or {})
    return known(dict(own, category_path=raw.get("_groups") or [], param=raw.get("param")))


def _commercial(row: dict, raw: dict, facts: dict) -> dict:
    """Проверяем все тарифы. Отсутствие цены и различие цены — разные факты."""
    v = row.get("version") or {}
    src = v.get("source_terms") or raw.get("source_terms") or {}
    day = str(row.get("price_date") or src.get("price_date") or "")
    unit = normalize_unit(str(v.get("price_unit") or facts.get("unit") or ""))
    amounts = {k: decimal_text(Decimal(str(v[k]))) for k in _AMOUNTS if v.get(k) is not None}
    terms = {k: v[k] for k in _TERMS if v.get(k) is not None}
    package = {
        k: v[k]
        for k in ("pack_quantity", "minimum_order_quantity", "order_increment")
        if v.get(k) is not None
    }
    for k in ("package", "packing", "package_dimensions_mm", "piece_length_m"):
        if (value := src.get(k, raw.get(k))) is not None:
            package[k] = value
    basis = bool(
        amounts
        and unit
        and day
        and v.get("price_quantity")
        and v.get("currency")
        and v.get("vat_mode") in ("excluded", "included", "no_vat")
        and v.get("price_status") == "numeric"
        and src.get("commercial_terms_confirmed") is not False
        and not src.get("adl")
    )
    return dict(
        price=next(iter(amounts.values()), ""),
        tariffs=_json(amounts),
        price_status=str(v.get("price_status") or ""),
        price_date=day,
        unit=unit,
        package=_json(package) if package else "",
        delivery_mode=str(src.get("delivery_mode") or ""),
        manufacturing_group=str(src.get("manufacturing_group") or ""),
        terms=_json(dict(terms, source_terms=src, tariffs=sorted(amounts))),
        price_basis_known=basis,
    )


def _xotpipe(row: dict) -> bool:
    """Повторно строим нехешированные признаки до сверки с ключом, без способа поставки."""
    raw = row["original_payload"]
    params = {
        p["name"]: (str(p.get("value")), p.get("unit"))
        for p in raw.get("param", ())
        if isinstance(p, dict) and p.get("name")
    }
    labels = (
        ("Тип изделия", None),
        ("Серия", None),
        ("Плотность", "кг/м³"),
        ("Толщина теплоизоляции", "мм"),
        ("Диаметр изолируемой трубы", "мм"),
    )
    if any(k not in params or params[k][1] != unit for k, unit in labels):
        return False
    technical_key = tuple(params[k][0] for k, _ in labels)
    kind, series, _, thickness, diameter = technical_key
    cells = raw.get("columns") or {}
    return (
        row["configuration_key"] == "xotpipe:" + fingerprint(technical_key)
        and series == row["series"]
        and row["facts"].get("name")
        == f"{kind} XOTPIPE {series}, толщина {thickness} мм, Ø{diameter} мм"
        and cells.get("B") == thickness + " мм"
        and cells.get("C") == diameter + " мм"
    )


def _signature(row: dict) -> str:
    """Строгое основание подгруппы. Равенства артикула продавца или заголовка недостаточно."""
    facts = row["facts"]
    brand = _code(row["brand"] or row["manufacturer"])
    if not brand or brand in {"без бренда", "no name", "noname", "неизвестно"}:
        return ""
    if brand == "xotpipe" and row["configuration_key"].startswith("xotpipe:"):
        return row["configuration_key"] if _xotpipe(row) else ""
    if row["configuration_key"] or not row.get("original_payload"):
        return ""
    code = _code(row["mpn"])
    model = _code(row["model"])
    if not code and model and model == _code(facts.get("article")):
        code = model
    if (
        not code
        or len(code) < 3
        or code == _code(row["series"])
        or not any(c.isdigit() for c in code)
    ):
        return ""
    if re.fullmatch(r"(?:dn|pn|ду|ру|гост|м|m)\s*\d+(?:[×хx/-]\d+)*", code):
        return ""
    title = _code(facts.get("name"))
    if not title or re.search(re.escape(code) + r"[-./*+\w]", title):
        return ""
    # Отсутствующие у обеих сторон технические сведения доказательством не являются.
    if not row["measures"] and not row["execution"]:
        return ""
    return fingerprint(
        [
            brand,
            _code(row["manufacturer"]),
            code,
            model,
            title,
            _code(row["series"]),
            _code(row["execution"]),
            row["measures"],
            row["additional_parameters"],
            normalized(facts.get("technical_characteristics")),
        ]
    )


def prepare(row: dict) -> dict:
    """Разбирает ровно одну первичную строку прайса с коммерческой версией."""
    raw = row.get("original_payload") or {}
    facts = _identity(row, raw)
    fields = {
        k: facts.get(k, "")
        for k in ("mpn", "brand", "manufacturer", "model", "series", "configuration_key")
    }
    execution = "; ".join(
        f"{k}={facts[k]}"
        for k in ("size", "variant", "execution", "configuration", "kit", "mark")
        if facts.get(k)
    )
    measures = technical(row, facts)
    vlm = check_quotes(row)
    result = {
        **row,
        **fields,
        **measures,
        **_commercial(row, raw, facts),
        "facts": facts,
        "execution": execution,
        "vlm_verified": sum(bool(item[2]) for item in vlm),
        "vlm_rejected": sum(not item[2] for item in vlm),
    }
    result["signature"] = _signature(result)
    result["evidence"] = _json(
        dict(
            identity=facts,
            coordinates=[
                row.get("sheet_name"),
                raw.get("physical_row") or row.get("row_number"),
                raw.get("price_cell"),
            ],
            dictionary_revision=result["dictionary_revision"],
            values=result["quotes"],
            vlm_quotes=vlm,
            identity_supported=bool(result["signature"]),
            tariffs=json.loads(result["tariffs"]),
        )
    )
    return result


def _collision(rows: list[dict]) -> list[str]:
    codes = {_code(r["mpn"] or r["model"] or r.get("supplier_article")) for r in rows} - {""}
    findings = []
    if len(codes) != len({re.sub(r"[\W_]", "", c) for c in codes}):
        findings.append("punctuation_collision")
    if len(codes) > 1:
        ordered = sorted(codes)
        if any(b.startswith(a) for a, b in zip(ordered, ordered[1:], strict=False)):
            findings.append("partial_code")
    if any(_code(r["series"]) in codes for r in rows):
        findings.append("series_code")
    return findings


def _typed_conflicts(rows: list[dict]) -> list[str]:
    """Два полных типовых кода одного производителя, не подстроки или код заказа."""
    models = {
        _code(r["model"])
        for r in rows
        if _code(r["brand"]) == "veda" and _DRIVE.fullmatch(_code(r["model"]))
    }
    result = ["Модель VEDA"] if len(models) > 1 else []
    # Явные противоположные исполнения. Произвольные описания направляем на сверку.
    variants = {_code(r["facts"].get("execution")) for r in rows}
    if any(
        a in variants and b in variants
        for a, b in (
            ("правое", "левое"),
            ("правый", "левый"),
            ("прямой", "угловой"),
            ("съемный", "несъемный"),
            ("съёмный", "несъёмный"),
        )
    ):
        result.append("Исполнение")
    return result


def _repeat(rows: list[dict]) -> bool:
    """Лишь полное равенство исходных полей одного документа, включая коды и условия."""
    first = rows[0]
    if not first.get("price_list_id") or not first.get("source_id"):
        return False
    if not first.get("original_payload") or not first.get("sheet_name"):
        return False
    keys = (
        "source_id",
        "price_list_id",
        "sheet_name",
        "original_payload",
        "facts",
        "terms",
        "tariffs",
        "unit",
        "price_status",
    )
    return all(r.get(k) == first.get(k) for r in rows for k in keys)


def _decision(rows: list[dict], flags: list, hard: list, uncertain: list) -> tuple[str, str]:
    signatures = Counter(r["signature"] for r in rows if r["signature"])
    if hard:
        reason = "Несовместимые значения — " + ", ".join(hard)
        if any(count > 1 for count in signatures.values()):
            return "mixed", reason + ". Есть подгруппа одного исполнения"
        return "conflict", reason
    if uncertain:
        return "insufficient", "Разная точность, диапазон или состав характеристик — " + ", ".join(
            uncertain
        )
    if _repeat(rows):
        return "technical_repeat", "Повтор всех исходных полей и условий на одном листе прайса"
    if len(signatures) != 1 or signatures.total() != len(rows):
        return (
            "insufficient",
            "Не подтверждены одновременно полное обозначение, изготовитель и одинаковое исполнение",
        )
    if any(k in flags for k in ("terms", "unit", "package", "price_date", "price_status")):
        return "commercial", "Изделие совпало, отличаются условия, база или доступность цены"
    if "tariffs" in flags:
        if all(r["price_basis_known"] for r in rows):
            return "price_only", "Изделие и условия совпали, различаются только значения тарифов"
        return "commercial", "Изделие совпало, сопоставимость разных цен не подтверждена"
    return "same", "Подтверждено одно исполнение, различие цен не установлено"


def classify(rows: list[dict]) -> dict:
    """Один итог на группу. В подгруппы сводим только строго доказанные совпадения."""
    if len(rows) < 2:
        raise ValueError("Для сравнения нужны минимум два предложения")
    flags = [k for k in _COMPARE if len({r.get(k) for r in rows}) > 1]
    hard, uncertain = compare_measures(rows)
    hard.extend(_typed_conflicts(rows))
    flags.extend(_collision(rows))
    if any(r["additional_parameters"] != rows[0]["additional_parameters"] for r in rows):
        flags.append("additional_parameters")
    flags.extend("conflict:" + k for k in hard)
    flags.extend("verify:" + k for k in uncertain)
    if any(r["vlm_rejected"] for r in rows):
        flags.append("unverified_vlm")
    verdict, reason = _decision(rows, flags, hard, uncertain)
    keys = {}
    groups = {}
    for row in sorted(rows, key=lambda r: str(r["id"])):
        key = row["signature"] or str(row["id"])
        if verdict == "technical_repeat":
            key = "repeat"
        groups[str(row["id"])] = keys.setdefault(key, len(keys) + 1)
    return dict(verdict=verdict, reason=reason, flags=flags, subgroups=groups)
