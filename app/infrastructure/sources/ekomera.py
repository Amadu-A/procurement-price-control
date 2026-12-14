# app/infrastructure/sources/ekomera.py
"""Персональная книга ЭКОМЕРА с иерархией приборов и независимыми ценами C и D."""

from collections import Counter
from decimal import Decimal

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.infrastructure.sources.ekomera_facts import describe
from app.infrastructure.sources.generic import GenericParser

VERSION = "ekomera-xlsx-v1"
_COLUMNS = {
    "article": "Группа приборов",
    "name": "Фото",
    "retail_price": "Розничная цена, с НДС",
    "purchase_price": "Персональная цена, с НДС",
}


class EkomeraParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        commercial = {
            **(config.get("commercial") or {}),
            "currency": "RUB",
            "vat_mode": "included",
            "unit": "шт.",
            "price_unit": "шт.",
            "price_quantity": "1",
        }
        layout = {
            **config,
            "sheet": "Лист_1",
            "header_row": 4,
            "header_end_row": 5,
            "columns": _COLUMNS,
            "column_positions": dict(zip(_COLUMNS, "ABCD", strict=True)),
            "key_field": "article",
            "categories": {
                "mode": "hierarchical_rows",
                "name_field": "article",
                "level_method": "outline",
                "group_row_rule": {
                    "required_fields": ["article"],
                    "empty_fields": ["name", "retail_price", "purchase_price"],
                },
            },
            "commercial": commercial,
            "pricing": {
                "purchase_price_field": "purchase_price",
                "vat_by_field": {
                    field: {"vat_mode": "included", "vat_rate": commercial.get("vat_rate")}
                    for field in ("purchase_price", "retail_price")
                },
            },
        }
        doc = super().read_book(book, archive, layout, checkpoint)
        counts = Counter()
        issues = []
        for row in doc.rows:
            v, raw = row["values"], row["raw"]
            name, identity, params, notes = describe(v["article"], raw["name"], v["category_path"])
            v.update(**identity, name=name)
            raw.update(param=params, unit=v["unit"], source_group_path=v["category_path"])
            available = name == " ".join(raw["name"].split())
            v["is_available_in_source"] = available
            personal, retail = v["purchase_price"], v["retail_price"]
            if any(
                row["observed_prices"][f] not in {"missing", "numeric"}
                or (v[f] is not None and Decimal(v[f]) <= 0)
                for f in ("purchase_price", "retail_price")
            ):
                raise SourceFormatError(
                    f"{row['sheet']}:{row['row']}: ожидается положительная цена или пустая ячейка"
                )
            terms = {
                "personal_price_without_recipient": bool(personal or retail),
                "price_labels": {
                    "price_with_vat": "Персональная цена с НДС",
                    "retail_price": "Розничная цена с НДС",
                },
            }
            if personal:
                v["discount_included"] = True
            elif retail:
                row["pricing"]["purchase_price_field"] = "retail_price"
                notes.append("Указана только розничная цена")
                counts["retail_only"] += 1
            else:
                notes.append("Обе цены отсутствуют")
                counts["missing_prices"] += 1
            v["price_flags"]["retail_price"] = row["observed_prices"]["retail_price"]
            if not available:
                terms["unavailable_reason"] = "выведен"
                notes.append("Выведен из ассортимента поставщика")
                counts["withdrawn"] += 1
            if retail and personal and Decimal(personal) > Decimal(retail):
                notes.append("Персональная цена выше розничной")
                counts["personal_above_retail"] += 1
            if pack := next(
                (p["value"] for p in params if p["name"] == "Количество в упаковке"), None
            ):
                v.update(price_quantity=pack, pack_quantity=pack)
                terms.update(
                    pack_informational=True,
                    pack_price=personal or retail,
                    package_conversion={"unit": "упак.", "content_unit": "шт.", "quantity": pack},
                )
                counts["packages"] += 1
            raw["source_terms"] = terms
            if notes:
                raw["diagnostics"] = notes
                issues.extend(
                    {"sheet": row["sheet"], "row": row["row"], "message": msg} for msg in notes
                )
            counts["available"] += available
            counts["active_priced"] += bool(available and (retail or personal))
            counts["active_personal"] += bool(available and personal)
            counts["priced_rows"] += bool(personal or retail)
            counts["parameters"] += len(params)
        metadata = {
            k: stamp.isoformat()
            for k in ("created", "modified")
            if (stamp := getattr(book.properties, k))
        }
        return SourcePriceList(
            doc.price_date,
            doc.rows,
            doc.groups,
            {**doc.counts, **counts, "workbook_metadata": metadata, "warnings": len(issues)},
            issues,
            VERSION,
        )
