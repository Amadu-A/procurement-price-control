# app/application/import_profile.py
"""Отпечатки эффективного профиля и правил ключа позиции."""

import re
from datetime import date

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.domain.xlsx_profile import KEY_FIELDS, header_key

_LAYOUT = (
    "sheet",
    "sheets",
    "header_row",
    "header_end_row",
    "date_cell",
    "key_field",
    "column_positions",
    "ignored_columns",
    "notes_sheet",
    "price_region",
    "parser",
    "kit_price_role",
    "kpsr_discounts",
    "recipient_organization_guid",
)


def lotar_date(filename: str) -> date:
    """Дата действует только для профиля с подтверждённым суффиксом ДДММГГ."""
    match = re.search(r"(?<!\d)(\d\d)(\d\d)(\d\d)\.xlsx$", filename, re.I)
    if match:
        try:
            return date(2000 + int(match[3]), int(match[2]), int(match[1]))
        except ValueError:
            pass
    raise SourceFormatError("Лотар. Проверьте дату в конце имени файла, нужен формат ДДММГГ.xlsx")


def import_hashes(source: dict, algorithm: str) -> dict[str, str]:
    config = source["config"]
    profile = {}
    identity = {}
    if source["kind"] == "openapi":
        profile = {k: v for k, v in config.items() if k != "quote_skus"}
        identity = {"key_field": "sku"}
    elif source["adapter"] != "santech":
        if source["kind"] == "web":
            profile["page_fields"] = config.get("page_fields", {})
        else:
            profile.update({name: config[name] for name in _LAYOUT if config.get(name)})
            columns = {key: header_key(value) for key, value in config.get("columns", {}).items()}
            if columns:
                profile["columns"] = columns
            if categories := config.get("categories"):
                profile["categories"] = effective_categories(categories)
            if price := (config.get("pricing") or {}).get("purchase_price_field"):
                profile["purchase_price_field"] = price
            key_fields = [profile["key_field"]] if "key_field" in profile else KEY_FIELDS
            identity = {
                "key_field": profile.get("key_field"),
                "columns": {key: columns[key] for key in key_fields if key in columns},
            }
            if positions := config.get("column_positions"):
                identity["positions"] = {k: positions[k] for k in key_fields if k in positions}
            if config.get("parser"):
                identity["parser"] = config["parser"]
        if tax_fields := (config.get("pricing") or {}).get("vat_by_field"):
            profile["vat_by_field"] = tax_fields
        if commercial := {k: v for k, v in config.get("commercial", {}).items() if v is not None}:
            profile["commercial"] = commercial
    return {
        "import_profile_hash": fingerprint(
            [source["kind"], source["adapter"], source["full_catalog"], algorithm, profile]
        ),
        "key_profile_hash": fingerprint([source["kind"], source["adapter"], identity]),
    }


def effective_categories(config: dict) -> dict:
    mode = config["mode"]
    if mode == "none":
        return {"mode": mode}
    if mode == "columns":
        return {
            "mode": mode,
            "columns": config.get("columns") or [],
            **({"skip_category_only": True} if config.get("skip_category_only") else {}),
        }
    rule = config["group_row_rule"]
    method = config.get("level_method", "indent")
    return {
        "mode": mode,
        "name_field": config.get("name_field", "name"),
        "code_field": config.get("code_field"),
        "level_method": method,
        "level": config.get("level_field", "category_level")
        if method == "column"
        else config.get("indent_step", 1),
        "required_fields": sorted(set(rule["required_fields"])),
        "empty_fields": sorted(set(rule["empty_fields"])),
    }
