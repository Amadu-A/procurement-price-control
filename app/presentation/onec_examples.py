# app/presentation/onec_examples.py
"""Воспроизводимая цепочка согласования без запросов к каталогу и рабочих документов."""

from copy import deepcopy
from uuid import UUID

from app.domain.specification_onec import compact, enrich
from app.domain.specification_review import (
    cleared,
    initial,
    make_registry,
    merge_document,
    present,
    totals,
)
from app.presentation.onec_contract import example


def uid(n: int) -> str:
    return str(UUID(int=n, version=4))


def demonstration(origin: str) -> dict:
    """Снимки и ответы строятся из одних исходных строк и тарифов по правилам API."""
    source = example("request")
    bolt = dict(source["items"][1], Caption="Рым-болт М20 DIN 580", Quantity="2", index=48)
    source["items"].extend([bolt, dict(bolt, index=91)])
    base = example("automatic", origin)["items"][0]["pricing"]
    blank = example("unpriced")["items"][1]["pricing"]
    template = base["offers"][0]
    job = uid(999)

    def tariff(idx, seller, rate, total, *, reel=False, manual=False):
        pid = uid(4 if reel else 10)
        unit = "бухта" if reel else "шт" if total else "упак"
        reason = "Не подтверждено исполнение" if manual else None
        return dict(
            product_id=pid,
            offer_id=uid(idx),
            offer_version_id=uid(idx + 100),
            supplier_id=uid(idx + 200),
            supplier_name="Поставщик " + seller,
            product_name="Провод в бухте" if reel else bolt["Caption"],
            product_article="A-004" if reel else None,
            product_mpn=None,
            supplier_sku=f"SKU-{idx}",
            product_card_url=f"{origin}/?product={pid}",
            source_url=f"https://seller.example.org/products/{idx}" if total else None,
            technical_key=str(idx),
            selectable=not manual,
            raw_price=rate,
            raw_unit=unit,
            purchase_price=rate,
            supplier_unit=unit,
            supplier_quantity="2" if total else None,
            currency="RUB",
            total=total,
            price_type="retail",
            source_type="price_list",
            price_date=base["price_date"],
            vat_basis="unknown",
            source_field="retail_price",
            source_vat_mode="unknown",
            unit_changed=reel,
            vat_comparable=False,
            vat_rate=None,
            actual_quantity="200" if reel else "2" if total else None,
            excess_quantity="80" if reel else "0" if total else None,
            pack_size="100" if reel else None,
            quantity_note="Купить две бухты по 100 м" if reel else None,
            match_status="insufficient" if manual else "exact",
            pricing_eligibility="excluded" if manual else "automatic",
            differences=[reason] if reason else [],
            reasons=[reason] if reason else [],
            warnings=["НДС не указан"],
            order_allowed=False,
            requires_confirmation=True,
            is_estimated=True,
            unconfirmed_characteristics=[],
            calculation_error=None if total else "Неизвестно количество штук в упаковке",
        )

    cable = tariff(6, "А", template["purchase_price"], template["total"], reel=True)
    alt = tariff(8, "Б", "5200.00", "10400.00", reel=True)
    third = tariff(9, "В", "5400.00", "10800.00", reel=True)
    grey = tariff(11, "Г", "350.00", "700.00", manual=True)
    pack = tariff(12, "Д", "950.00", None, manual=True)

    def price(v, reference=False):
        fields = {k: val for k, val in v.items() if k not in ("technical_key", "selectable")}
        return dict(
            blank | fields,
            status="reference" if reference else "matched",
            pricing_eligibility="reference_only" if reference else "automatic",
            manual_reference=reference,
            reason=v.get("calculation_error") or (v["reasons"][0] if reference else None),
            estimation_reasons=["unknown_vat"],
            mapper_conflicts=[],
            discount_rule_ids=[],
        )

    original = deepcopy(source)
    for i, variants in enumerate(([cable, alt, third], [], [], [grey, pack], [grey])):
        p = price(cable) if i == 0 else dict(blank, mapper_conflicts=[], estimation_reasons=[])
        if i >= 3:
            p.update(reason="Требуется выбор исполнения")
        p.update(variants=variants)
        original["items"][i]["pricing"] = p
    baseline = dict(currency="RUB", budget=True)
    original["pricing_summary"] = baseline
    rows = make_registry(original, list(range(2, 7)))
    state = initial()

    def view(indices=None):
        return dict(
            revision=state["revision"],
            status=state["status"],
            job_id=job,
            rows=[present(r, state) for r in rows if indices is None or r["row_id"] in indices],
            summary=totals(rows, state, baseline),
            approved_at=state.get("approved_at"),
            filename="specification.json",
            web=None,
        )

    def document():
        return compact(enrich(merge_document(deepcopy(original), rows, state)))

    root = "/api/v1/specification-pricing/" + job
    links = dict(
        status=root,
        review=root + "/review",
        automatic=root + "/result.json?version=automatic&view=onec",
        approved=root + "/result.json?version=approved&view=onec",
    )
    files = {
        "01-request": source,
        "02-accepted": dict(job_id=job, total=len(rows), links=links),
        "03-ready": dict(
            job_id=job,
            ready=True,
            web_complete=True,
            web=None,
            status="succeeded",
            approval_status="automatic",
            revision=0,
            progress=dict(processed=5, total=5),
            available_versions=["automatic"],
            links=links,
            error=None,
            error_code=None,
            expires_at="2030-01-08T00:00:00Z",
        ),
        "04-review": view(),
        "05-automatic": document(),
    }

    # Отдельная ветвь с теми же позициями и флагом web=true.
    pending = dict(
        files["03-ready"],
        ready=False,
        status="running",
        web_complete=False,
        available_versions=[],
        approval_status=None,
        progress=dict(processed=5, total=5, stage="Поиск в интернете"),
        web=dict(status="running", processed=0, total=2, skipped=3, errors=0),
    )
    files["web-running"] = pending
    files["web-paused"] = dict(
        pending,
        web=dict(
            pending["web"],
            status="paused",
            paused="Ограничение частоты запросов",
            retry_at="2030-01-01T00:02:00Z",
        ),
    )
    files["web-ready"] = dict(
        files["03-ready"],
        web=dict(pending["web"], status="completed", processed=2),
    )

    def action(prefix, key, offer=None, operation="select"):
        payload = dict(row_id=key, revision=state["revision"], action=operation)
        if offer:
            payload["offer_id"] = offer["offer_id"]
            state["updates"][key] = dict(price=price(offer, key == "3"), source="manual")
        elif operation == "clear":
            state["updates"][key] = dict(price=cleared(rows[int(key)]), source="cleared")
        else:
            state["updates"].pop(key, None)
        files[prefix + "-request"] = payload
        state.update(revision=state["revision"] + 1, status="draft")
        files[prefix + "-response"] = view({key})

    action("06-switch", "0", alt)
    files["06-reopened"] = view()
    files["stale-409"] = dict(
        code="stale", detail="Документ уже изменён. Загружена последняя версия.", review=view()
    )
    action("07-clear", "0", operation="clear")
    action("08-reset", "0", operation="reset")
    action("09-raw", "3", pack)
    action("10-reference", "3", grey)
    files["11-current"] = document()
    files["12-approve"] = dict(revision=state["revision"])
    state.update(
        status="approved", revision=state["revision"] + 1, approved_at="2030-01-01T00:04:00Z"
    )
    files["13-approved-review"] = view()
    files["13-status"] = dict(
        files["03-ready"],
        approval_status="approved",
        revision=state["revision"],
        available_versions=["automatic", "approved"],
    )
    files["14-approved"] = document()
    # Отдельная ветвь от ревизии 5. Ответ с изменениями не переводит документ в approved.
    files["terms-409"] = dict(
        code="terms",
        detail="Условия изменились. Проверьте разницу перед подтверждением.",
        confirmation="a" * 64,
        changes=[
            dict(
                row_id="3",
                excel_row=5,
                fields=dict(purchase_price=["350.00", "360.00"], total=["700.00", "720.00"]),
            )
        ],
        summary=dict(
            files["10-reference-response"]["summary"],
            budget_total="10720.00",
            included_reference_total="720.00",
            reference_total="720.00",
        ),
    )
    files["terms-confirm"] = dict(
        files["12-approve"], confirmation=files["terms-409"]["confirmation"]
    )
    return files
