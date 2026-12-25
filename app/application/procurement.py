# app/application/procurement.py
"""Сборка предварительного расчёта из проверенных предложений."""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from app.domain.catalog import fingerprint, json_value
from app.domain.pricing import estimate, plan_units
from app.domain.specification_quantities import OrderUnits


def grouped_key(row: dict, context: dict) -> str:
    return fingerprint(
        [
            row["supplier_id"],
            context["organization_guid"],
            context.get("contract_guid"),
            row["currency"],
            row["payment_terms"],
            row["delivery_terms"],
        ]
    )


def calculate(
    rows: list[dict],
    rule_groups: dict,
    context: dict,
    *,
    orders: list[OrderUnits | str] | None = None,
) -> dict:
    if orders is None:
        orders = [plan_units(r["allocated_quantity"], r["unit_code"], r) for r in rows]
    preliminary = [
        estimate(row["allocated_quantity"], row["unit_code"], row, context, [], order=order)
        for row, order in zip(rows, orders, strict=True)
    ]
    supplier_totals = defaultdict(Decimal)
    incomplete = set()
    for row, line in zip(rows, preliminary, strict=True):
        group = grouped_key(row, context)
        if line["goods_total"] is None or line["price_basis"] is None:
            incomplete.add(group)
        else:
            supplier_totals[group] += line["discount_base_total"]
    groups = defaultdict(list)
    by_supplier = defaultdict(list)
    for row, order in zip(rows, orders, strict=True):
        group = grouped_key(row, context)
        line = estimate(
            row["allocated_quantity"],
            row["unit_code"],
            row,
            context,
            rule_groups.get(row["supplier_id"], []),
            order=order,
            supplier_subtotal=None if group in incomplete else supplier_totals[group],
        )
        snapshot = {
            **line,
            "allocation_id": row["allocation_id"],
            "item_id": row["item_id"],
            "external_line_id": row["external_line_id"],
            "name": row["original_name"],
            "supplier_id": row["supplier_id"],
            "supplier_name": row["supplier_name"],
            "supplier_onec_guid": row["supplier_onec_guid"],
            "organization_guid": context["organization_guid"],
            "contract_guid": context.get("contract_guid"),
            "offer_version_id": row["offer_version_id"],
            "source_type": row["source_type"],
            "unit_code": row["unit_code"],
            "onec_guid": row["onec_guid"],
            "characteristic_guid": row["onec_characteristic_guid"],
            "payment_terms": row["payment_terms"],
            "delivery_terms": row["delivery_terms"],
        }
        if row["match_status"] != "exact":
            snapshot["missing"].append("Подтвердите соответствие номенклатуры")
        if (
            line["excess_quantity"] is not None
            and line["excess_quantity"] > 0
            and not row["excess_confirmed"]
        ):
            snapshot["missing"].append("Подтвердите излишек упаковки")
        groups[group].append(snapshot)
        by_supplier[row["supplier_id"]].append(snapshot)
    for supplier_lines in by_supplier.values():
        compare_delivery(supplier_lines, context)
    plans = []
    for group, lines in groups.items():
        first = lines[0]
        blockers = []
        for key, title in (
            ("supplier_onec_guid", "GUID поставщика"),
            ("organization_guid", "GUID организации"),
            ("contract_guid", "GUID договора"),
        ):
            if first.get(key) is None and key != "contract_guid":
                blockers.append(title)
        for line in lines:
            if not line["onec_guid"] or not line["unit_code"]:
                blockers.append(f"Строка {line['external_line_id']}: GUID номенклатуры или единица")
        comparable = all(line["comparison_total"] is not None for line in lines)
        totals = [line["goods_total"] for line in lines]
        plans.append(
            {
                "grouping_key": group,
                "supplier_id": first["supplier_id"],
                "supplier_name": first["supplier_name"],
                "supplier_onec_guid": first["supplier_onec_guid"],
                "organization_guid": first["organization_guid"],
                "contract_guid": first["contract_guid"],
                "currency": first["currency"],
                "payment_terms": first["payment_terms"],
                "delivery_terms": first["delivery_terms"],
                "lines": lines,
                "missing_onec_fields": sorted(set(blockers)),
                "goods_total": sum(totals, Decimal(0))
                if all(v is not None for v in totals)
                else None,
                "comparison_total": sum(line["comparison_total"] for line in lines)
                if comparable
                else None,
            }
        )
    return json_value({"plans": plans, "comparison_currency": context["comparison_currency"]})


def compare_delivery(lines: list[dict], context: dict) -> None:
    supplier = lines[0]["supplier_id"]
    delivery = context.get("delivery", {}).get(str(supplier))
    quantities = [line["goods_comparison"] for line in lines]
    weight = sum(quantities, Decimal(0)) if all(v is not None for v in quantities) else None
    remaining = Decimal(delivery) if delivery is not None else None
    for index, line in enumerate(lines):
        line["delivery_amount"] = None
        line["comparison_total"] = None
        if delivery is None:
            line["missing"].append("Стоимость доставки неизвестна")
        elif len(lines) == 1:
            line["delivery_amount"] = Decimal(delivery)
        elif remaining == 0 and Decimal(delivery) == 0:
            line["delivery_amount"] = Decimal(0)
        elif (
            context.get("delivery_rule") == "proportional_goods"
            and weight
            and line["goods_comparison"] is not None
        ):
            if index == len(lines) - 1:
                line["delivery_amount"] = remaining
            else:
                share = (Decimal(delivery) * line["goods_comparison"] / weight).quantize(
                    Decimal(".00000001"),
                    rounding=ROUND_HALF_UP,
                )
                line["delivery_amount"] = min(share, remaining)
                remaining -= line["delivery_amount"]
        else:
            line["missing"].append("Не задано правило распределения доставки")
        if (
            not line["missing"]
            and line["delivery_amount"] is not None
            and line["goods_comparison"] is not None
        ):
            line["comparison_total"] = line["delivery_amount"] + line["goods_comparison"]
