# tests/test_web_export.py
"""Снимок выбора, расчёт без подтверждения, повторное чтение и защита цены 1С."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from app.domain.specification_onec import compact, enrich
from app.domain.specification_review import EMPTY, cleared, initial, merge_document, present
from app.infrastructure.specification_io import (
    PENDING_HEADER,
    PENDING_MARK,
    UNCONFIRMED,
    SpecificationDocuments,
    export,
    inspect_file,
    template,
    write_json,
)


def tariff(name, amount):
    return EMPTY | dict(
        product_name=name,
        product_id=name,
        product_article="0007",
        offer_id=name,
        offer_version_id="rev1",
        supplier_name="Завод",
        supplier_id="s",
        currency="RUB",
        purchase_price=amount,
        total=amount,
        supplier_unit="шт.",
        actual_quantity="1",
        supplier_quantity="1",
        source_url="https://store.example/catalog/7",
        product_card_url="https://db.example/?product=7",
        status="reference",
        match_status="conflict",
        pricing_eligibility="reference_only",
        requires_confirmation=True,
        order_allowed=False,
        manual_only=True,
        price_date="2026-01-01",
        vat_basis="unknown",
        is_estimated=True,
        estimation_reasons=[],
        warnings=[],
        mapper_conflicts=[],
        reason="Не проверена высота",
    )


def line(i, *offers):
    return dict(
        row_id=str(i),
        excel_row=i + 2,
        quantity="1",
        name="Запрос",
        unit="шт.",
        choices=list(offers),
        menu_version=2,
        automatic=EMPTY
        | dict(
            status="not_found",
            match_status="insufficient",
            pricing_eligibility="excluded",
            order_allowed=False,
            requires_confirmation=True,
            warnings=[],
            mapper_conflicts=[],
            reason="Нет точного соответствия",
        ),
    )


def original(rows):
    return dict(
        pricing_summary=dict(currency="RUB", budget=True),
        items=[
            dict(
                Caption=r["name"],
                Quantity=1,
                Units=r["unit"],
                index=42,
                matching={"status": "manual"},
                pricing=dict(r["automatic"], variants=r["choices"]),
            )
            for r in rows
        ],
    )


def test_closed_display_round_trip_and_onec(tmp_path):
    a = tariff("Шкаф А", "68380.00")
    b = tariff("Шкаф Б", "14640.00")
    accepted = tariff("Выбран", "35868.00") | dict(manual_only=False, selectable=True)
    rows = [line(0, a, b), line(1, accepted), line(2, b)]
    rows[1]["automatic"] = accepted
    start = original(rows)
    book = template(start)
    sheet = book.active
    sheet["AF2"] = "=E2+2"
    sheet["AH3"] = "Не изменять"
    path = tmp_path / "input.xlsx"
    book.save(path)
    book.close()
    for state in [initial(), dict(initial(), status="approved", display_version=1, revision=1)]:
        doc = merge_document(deepcopy(start), rows, state)
        summary = doc["pricing_summary"]
        assert (
            summary["priced"],
            summary["unconfirmed_priced_count"],
            summary["unconfirmed_unpriced_count"],
        ) == (1, 2, 0)
        assert [summary[k] for k in ("budget_total", "unconfirmed", "including_unconfirmed")] == [
            "35868.00",
            "83020.00",
            "118888.00",
        ]
        out = tmp_path / f"{state['status']}.xlsx"
        export(path, doc, [2, 3, 4], out)
        sheet = load_workbook(out).active
        assert sheet["AF2"].value == "=E2+2" and sheet["AH3"].value == "Не изменять"
        assert [x.value for x in sheet[1]].count(PENDING_HEADER) == 1
        assert sheet["AG1"].value == PENDING_HEADER and sheet["AJ4"].value == 118888
        for i, row in enumerate(rows, 2):
            assert sheet[f"Z{i}"].value == present(row, state)["display_offer"]["product_name"]
            assert sheet[f"Y{i}"].value == 42 and sheet[f"X{i}"].value == "manual"
            if i == 3:
                assert sheet["L3"].value == 35868 and sheet["AG3"].value is None
                continue
            assert sheet[f"L{i}"].value is None and sheet[f"I{i}"].value == sheet[f"AG{i}"].value
            assert sheet[f"AA{i}"].value == "0007" and sheet[f"AB{i}"].hyperlink
            assert sheet[f"AC{i}"].hyperlink and sheet[f"AE{i}"].value == 1
            for col in ("I", "Z"):
                note = sheet[f"{col}{i}"].comment.text
                assert UNCONFIRMED in note and "высота" in note and "продавца" in note
        cf = sheet.conditional_formatting
        assert sum(rule.formula == [PENDING_MARK] for group in cf for rule in cf[group]) == 3
        reread, ids = inspect_file(out, out.name, 10, 2**20)
        assert ids == [2, 3, 4] and reread["items"][0]["original_columns"]["AF"] == "=E2+2"
        assert all(
            not set(("I", "Z", "AG", "AI", "AJ")) & set(x["original_columns"])
            for x in reread["items"]
        )
        p = compact(enrich(doc))["items"][0]["pricing"]
        assert p["offers"] and not p["order_allowed"] and "display_offer" not in p
        assert not any(p.get(f) for f in ("total", "offer_id", "purchase_price", "selected_source"))
        path = out


@pytest.mark.parametrize("reason", ["unpriced", "units", "pack", "currency", "ambiguous"])
def test_only_calculated_compatible_batches(tmp_path, reason):
    choice = tariff("Товар", "900.00")
    if reason == "unpriced":
        choice.update(total=None, purchase_price=None)
    elif reason == "units":
        choice.update(supplier_unit="кг")
    elif reason == "currency":
        choice.update(currency="USD")
    elif reason == "pack":
        choice.update(supplier_unit="упак.", pack_size="10", actual_quantity="10")
    else:
        choice.update(
            tariff_decision=dict(status="ambiguous"),
            tariff_options=[
                dict(amount="125", currency="RUB", unit="шт.", label="по карте"),
                dict(amount="175", currency="RUB", unit="шт.", label="обычная"),
            ],
            source_type="web",
            verified=False,
        )
    rows = [line(0)]
    state = initial()
    if reason == "ambiguous":
        state["online"] = {"0": dict(choices=[choice])}
    else:
        rows[0]["choices"] = [choice]
    doc = merge_document(original(rows), rows, state)
    target = tmp_path / "gray.xlsx"
    export(tmp_path / "spec.json", doc, [2], target)
    sheet = load_workbook(target).active
    assert sheet["Z2"].value == "Товар" and sheet["L2"].value is None
    assert sheet["I2"].value == (90 if reason == "pack" else None)
    assert sheet["AF2"].value == (900 if reason == "pack" else None)
    assert doc["pricing_summary"]["unconfirmed_unpriced_count"] == int(reason != "pack")
    if reason == "ambiguous":
        assert "по карте" in sheet["AB2"].comment.text and "175 RUB" in sheet["AB2"].comment.text
        assert sheet["AC2"].value is None
    assert (
        "I" not in inspect_file(target, target.name, 10, 2**20)[0]["items"][0]["original_columns"]
    )


@pytest.mark.asyncio
async def test_two_sources_explicit_clear_and_cached_revision(tmp_path):
    local = tariff("Основной", "200.00")
    remote = tariff("Продавец", "110.00") | dict(
        verified=True, source_type="web", selectable=True, manual_only=False, product_card_url=None
    )
    pdf = remote | dict(offer_id="pdf", source_url="https://store.example/d.Pdf?v=2")
    rows = [line(0, local)]
    state = initial() | dict(online={"0": dict(choices=[pdf, remote], files=[])})
    docs = SpecificationDocuments(SimpleNamespace(path=lambda x: tmp_path / x), None)
    job = dict(id="demo", filename="input.json", progress=dict(result_path="stable"))
    folder = docs.auto_folder(job)
    folder.mkdir(parents=True)
    write_json(folder / "result.json", original(rows))
    write_json(folder / "choices.json", rows)
    for i, action in enumerate(["automatic", "manual", "cleared"]):
        state["revision"] = i
        if i:
            state["updates"]["0"] = dict(
                source=action, price=remote if i == 1 else cleared(rows[0])
            )
        path = await docs.preview(job, state, "current")
        assert path == await docs.preview(job, state, "current")
        sheet = load_workbook(path).active
        assert sheet["Z2"].value == ["Основной", "Продавец", None][i]
        assert (
            sheet["L2"].value == [None, 110, None][i] and sheet["AF2"].value == [200, None, None][i]
        )
        assert ".pdf" not in sheet["AB2"].comment.text.lower()
        assert "Продавец" in sheet["AB2"].comment.text
        if i == 2:
            assert not any(c.value for c in sheet["Z2:AE2"][0])
            assert present(rows[0], state)["display_by_source"] == {"local": None, "web": None}
    assert (await docs.preview(job, initial(), "automatic")) != path
    assert len(list(folder.glob("export-*.xlsx"))) == 4


def test_long_web_notes_keep_all_five_seller_links(tmp_path):
    rows = [line(0)]
    offers = [
        tariff(f"Продавец {n}", "100.00")
        | dict(
            source_type="web",
            verified=False,
            source_url=f"https://seller.example/{n}/" + "a" * 2300,
            product_card_url=None,
            reason="Ограничение " * 1200,
            tariff_options=[dict(amount="100", currency="RUB", unit="шт.", label="Условия " * 500)],
        )
        for n in range(1, 7)
    ]
    state = initial() | {"online": {"0": {"choices": offers}}}
    doc = merge_document(original(rows), rows, state)
    price = doc["items"][0]["pricing"]
    assert price["unconfirmed"] and len(price["web_offers"]) == 5
    target = tmp_path / "five.xlsx"
    export(tmp_path / "spec.json", doc, [2], target)
    book = load_workbook(target)
    try:
        comment = book.active["AB2"].comment.text
        assert len(comment) <= 32000
        assert all(item["source_url"] in comment for item in offers[:5])
        assert offers[5]["source_url"] not in comment
        assert UNCONFIRMED in comment
    finally:
        book.close()
