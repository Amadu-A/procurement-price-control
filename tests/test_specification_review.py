# tests/test_specification_review.py
"""Допуск вариантов, пороги, восстановление, ревизии и согласованность связанных выгрузок."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from openpyxl import load_workbook
from openpyxl.comments import Comment
from sqlalchemy import insert, update

from app.domain.specification_prices import specification_costs
from app.domain.specification_recalculation import propose, recalculate, targets
from app.domain.specification_review import (
    InvalidSelection,
    choice,
    initial,
    make_registry,
    present,
    totals,
)
from app.domain.specification_variants import compare
from app.infrastructure.database.schema import offers, products, versions
from app.infrastructure.specification_io import AUTHOR, VARIANT_HEADERS, export
from tests.test_postgres import create_supplier, ok
from tests.test_postgres import flow as flow
from tests.test_specification_commercial import CONTEXT, rule, seller
from tests.test_specification_pricing import query


def build(matrix, rules):
    """Две одинаковые исходные позиции могут покупать один товар у разных продавцов."""
    doc = {"items": []}
    lines = [query("Адаптер") | dict(row_id=i, quantity="1") for i in range(2)]
    costs = specification_costs(lines, {"0": ["a"], "1": ["a"]}, {"a": matrix}, rules, CONTEXT)
    for i, row in enumerate(lines):
        p = costs[str(i)][0] | dict(product_id="a", status="matched", reason=None)
        item = {"Caption": "Адаптер", "Units": "шт.", "Quantity": 1, "pricing": p}
        compare(row, item, p, [], {"a": matrix}, matrix, rules, CONTEXT, "https://example.org")
        doc["items"].append(item)
    return make_registry(doc, [2, 3])


def test_thresholds_change_both_rows_and_preserve_manual_supplier():
    """Порог относится к текущей сумме поставщика, включая ранее изменённые строки."""
    offers = [seller("А", product_id="a"), seller("Б", product_id="a", retail_price=D(1100))]
    rules = {"А": [rule(amount_basis="supplier_total", min_amount=D(1900))]}
    rows = build(offers, rules)
    state = initial()

    def select(key, oid):
        nonlocal state
        params = dict(row_id=key, action="select", offer_id=oid)
        draft, _ = propose(rows, state, params)
        changed, deltas = recalculate(rows, state, draft, params, {"a": offers}, rules, CONTEXT)
        assert not deltas
        state = draft
        return changed

    assert rows[0]["automatic"]["total"] == "900.00"
    select("1", "А")
    assert select("0", "Б") == {"0", "1"}
    assert state["updates"]["1"]["source"] == "manual"
    assert state["updates"]["1"]["price"]["total"] == "1000.00"
    assert totals(rows, state, dict(currency="RUB", budget=False))["budget_total"] == "2100.00"
    select("0", "А")
    assert state["updates"]["1"]["price"]["total"] == "900.00"


def test_threshold_changes_do_not_mask_a_new_external_price():
    """При изменении базовой цены одновременно с порогом нужно согласование."""
    offers = [seller("А", product_id="a"), seller("Б", product_id="a", retail_price=D(1100))]
    rules = {"А": [rule(amount_basis="supplier_total", min_amount=D(1900))]}
    rows = build(offers, rules)
    state = initial()
    request = dict(row_id="0", action="select", offer_id="Б")
    draft, suppliers = propose(rows, state, request)
    assert targets(rows, draft, suppliers, request, rules) == {"a"}
    offers[0]["retail_price"] = D(1200)
    _, delta = recalculate(rows, state, draft, request, {"a": offers}, rules, CONTEXT)
    assert delta[0]["fields"]["total"] == ["900.00", "1200.00"]


def test_manual_reference_and_clear_without_automatic_budget():
    """Допустимый ориентир влияет на оценку, сохраняя запрет заказа и исходное противоречие."""
    offers = [seller("А", product_id="a", original_name="Адаптер")]
    rows = build(offers, {})
    row = rows[0]
    v = row["choices"][0]
    v.update(
        pricing_eligibility="reference_only",
        match_status="conflict",
        reasons=["Расхождение стандарта"],
        is_estimated=True,
        order_allowed=False,
    )
    row["automatic"].update(offer_id=None, supplier_id=None, total=None, status="not_found")
    request = dict(row_id="0", action="select", offer_id="А")
    draft, suppliers = propose(rows, initial(), request)
    assert targets(rows, draft, suppliers, request, {}) == {"a"}
    _, delta = recalculate(rows, initial(), draft, request, {"a": offers}, {}, CONTEXT)
    assert not delta
    view = present(row, draft)
    assert view["clarify"] and not view["order_allowed"]
    assert view["requires_confirmation"] and "Расхождение стандарта" in view["warnings"]
    summary = totals(rows, draft, dict(currency="RUB", budget=False))
    assert summary["included_reference_total"] == "1000.00" and summary["budget_total"] == "2000.00"
    reset, _ = propose(rows, draft, dict(row_id="0", action="reset"))
    assert not present(row, reset)["priced"]
    assert present(row, reset)["choices"]


def test_choices_keep_distinct_tariffs_after_commercial_checks():
    """Совпадающие названия одной карточки не скрывают разные фасовки и версии."""
    variants = [
        seller(
            "А",
            product_id="a",
            offer_id=str(i),
            offer_version_id=str(i),
            original_name="Одинаковый товар",
            retail_price=D(i),
        )
        for i in [12, 11, 10, 9, 8]
    ]
    rows = build(variants, {})
    assert [v["offer_id"] for v in present(rows[0], initial())["choices"]] == ["8", "9", "10"]
    with pytest.raises(InvalidSelection):
        choice(rows[0], "11")
    with pytest.raises(InvalidSelection):
        propose(rows, initial(), dict(row_id="0", action="select", offer_id="чужой"))


def test_old_sheet_provenance_and_user_sheet(tmp_path):
    """Заголовки и совпадающее имя без происхождения не разрешают удаление листа."""
    d = {
        "items": [
            {
                "Caption": "Адаптер",
                "Quantity": 2,
                "Units": "шт.",
                "pricing": {"status": "cleared", "reason": "Снято вручную", "purchase_price": None},
            }
        ]
    }
    original = tmp_path / "original.xlsx"
    export(tmp_path / "input.json", d, [2], original)
    for ours in (True, False):
        b = load_workbook(original)
        user = b.create_sheet("Данные")
        user["F5"] = "=2+2"
        old = b.create_sheet("Варианты подбора")
        old.append(VARIANT_HEADERS)
        old.freeze_panes = "C2"
        old.auto_filter.ref = "A1:V2"
        b.active["I2"].comment = Comment(
            "См. лист «Варианты подбора».", AUTHOR if ours else "Другой"
        )
        b.active["F2"].hyperlink = "https://example.org/"
        b.active["AC2"].hyperlink = "https://example.org/"
        b.save(tmp_path / "old.xlsx")
        b.close()
        export(tmp_path / "old.xlsx", d, [2], tmp_path / "clean.xlsx")
        b = load_workbook(tmp_path / "clean.xlsx")
        assert ("Варианты подбора" in b.sheetnames) != ours
        assert b["Данные"]["F5"].value == "=2+2"
        assert b.active["I2"].comment.text == "Снято вручную"
        assert not b.active["AC2"].hyperlink and not b.active["F2"].hyperlink
        b.close()


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Только на отдельной тестовой PostgreSQL"
)
async def test_review_revisions_and_publication(flow, monkeypatch):
    """Проверка HTTP, БД и двух настоящих файлов после конкурентного выбора и смены цены."""
    client, c = flow
    supplier, src = await create_supplier(client)
    pid = uuid4()
    code = uuid4().hex
    ids = [uuid4(), uuid4()]
    async with c.engine.begin() as conn:
        await conn.execute(
            insert(products).values(
                id=pid, identity_key=code, attributes={}, name="Адаптер", unit="шт.", mpn=code
            )
        )
        for index, oid in enumerate(ids):
            vid = uuid4()
            await conn.execute(
                insert(offers).values(
                    id=oid,
                    product_id=pid,
                    supplier_id=UUID(supplier["id"]),
                    source_id=UUID(src["id"]),
                    source_item_key=str(oid),
                    supplier_article=str(index),
                    mpn_raw=code,
                    original_name="Адаптер",
                )
            )
            await conn.execute(
                insert(versions).values(
                    id=vid,
                    offer_id=oid,
                    listed_price=D(500 + index),
                    currency="RUB",
                    price_unit="шт.",
                    price_quantity=1,
                    price_status="numeric",
                    vat_mode="included",
                    value_hash=str(vid),
                    source_type="price_list",
                )
            )
            await conn.execute(
                update(offers).where(offers.c.id == oid).values(current_version_id=vid)
            )

    async def forbidden(*args, **kwargs):
        pytest.fail("Запуск обновления поставщика из спецификации")

    for service, method in (
        (c.jobs, "enqueue"),
        (c.import_price, "execute"),
        (c.refresh_offer_quote, "execute"),
        (c.vi, "quote"),
    ):
        monkeypatch.setattr(service, method, forbidden)
    endpoint = "/api/v1/specification-pricing"
    item = {"Caption": "Адаптер", "Article": code, "Quantity": 2, "Units": "шт."}
    data = ok(
        await client.post(
            endpoint + "/import-json?names=false&refresh=true",
            json=dict(items=[item, item, dict(item, Article="другой")]),
        ),
        202,
    )
    jid = UUID(data["job_id"])
    url = endpoint + "/" + str(jid)
    # Восстановление уже принятого прежней версией задания.
    async with c.engine.begin() as conn:
        from app.infrastructure.database.schema import jobs

        await conn.execute(
            update(jobs)
            .where(jobs.c.id == jid)
            .values(parameters=jobs.c.parameters.concat({"refresh": True}))
        )
    job, _ = await c.jobs.claim(jid)
    assert job["parameters"]["refresh"]
    await c.spec_pricing.execute(job)

    async def unexpected(*args, **kwargs):
        raise AssertionError("Повторный поиск")

    monkeypatch.setattr(c.spec_pricing, "execute", unexpected)
    monkeypatch.setattr(c.spec_catalog, "cards", unexpected)
    monkeypatch.setattr(c.spec_catalog, "articles", unexpected)
    review = ok(await client.get(url + "/review"))
    assert review["summary"]["priced"] == 2 and review["revision"] == 0

    async def verify_snapshot(version):
        from app.presentation.onec_contract import PricedDocument, Review

        latest = ok(await client.get(url + "/review"))
        Review.model_validate(latest)
        result = ok(await client.get(url + f"/result.json?version={version}&view=onec"))
        PricedDocument.model_validate(result)
        for i, row in enumerate(latest["rows"]):
            pricing = result["items"][i]["pricing"]
            assert row["row_id"] == pricing["row_id"] == str(i)
            assert latest["revision"] == pricing["revision"]
            assert row["choices"] == pricing["offers"]
            assert row["selected_offer_id"] == pricing["offer_id"]
            if pricing["offer_id"]:
                assert pricing["offers"][0]["offer_id"] == pricing["offer_id"]
                assert pricing["offers"][0]["total"] == pricing["total"]
        return result

    assert "unconfirmed" in (await verify_snapshot("automatic"))["pricing_summary"]
    # Старые расчёты хранят только исходное меню и JSON без справочных полей.
    old_folder = c.spec_documents.auto_folder(await c.spec_jobs.get(jid, "operator"))
    old_state = old_folder / "review.json"
    assert old_state.is_file()
    old_state.unlink()
    from app.infrastructure.specification_io import read_json, write_json

    legacy = read_json(old_folder / "result.json")
    legacy["pricing_summary"].pop("unconfirmed")
    write_json(old_folder / "result.json", legacy)
    automatic = await verify_snapshot("automatic")
    assert "unconfirmed" not in automatic["pricing_summary"]
    recovered = await verify_snapshot("current")
    assert recovered["pricing_summary"]["unconfirmed"] == review["summary"]["unconfirmed"]
    assert (
        recovered["pricing_summary"]["exact_priced"] == automatic["pricing_summary"]["exact_priced"]
    )
    payload = dict(row_id="0", offer_id=str(ids[1]), action="select", revision=0)
    assert (await client.patch(url + "/selection", json=dict(payload, total=1))).status_code == 422
    assert (
        await client.patch(url + "/selection", json=dict(payload, row_id="2"))
    ).status_code == 422
    assert (
        await client.patch(url + "/selection", json=dict(payload, offer_id=str(uuid4())))
    ).status_code == 422
    assert (
        await client.get(
            url + "/review", headers={"X-API-Key": c.settings.onec_api_key.get_secret_value()}
        )
    ).status_code == 404
    edits = await asyncio.gather(
        *(client.patch(url + "/selection", json=payload) for _ in range(2))
    )
    assert sorted(r.status_code for r in edits) == [200, 409]
    state = next(r.json()["review"] for r in edits if r.status_code == 409)
    assert state["revision"] == 1 and state["summary"]["budget_total"] == "2002.00"
    assert (await client.get(url + "/result.xlsx")).status_code == 200
    draft_excel = await client.get(url + "/result.xlsx?revision=1")
    assert draft_excel.content == (await client.get(url + "/result.xlsx?revision=1")).content
    assert (await client.get(url + "/result.xlsx?revision=0")).status_code == 409
    assert (
        sum(c.value or 0 for c in load_workbook(BytesIO(draft_excel.content)).active["L"][1:])
        == 2002
    )
    drafted = await verify_snapshot("current")
    assert (
        drafted["items"][1]["pricing"]["offer_id"] == automatic["items"][1]["pricing"]["offer_id"]
    )
    assert (await client.get(url + "/result.xlsx?version=automatic")).status_code == 200
    assert ok(await client.get(url + "/result.json"))["review"]["status"] == "draft"
    for rev, action, n in [(1, "clear", 1), (2, "reset", 2), (3, "clear", 1)]:
        state = ok(
            await client.patch(
                url + "/selection", json=dict(action=action, revision=rev, row_id="1")
            )
        )
        assert state["summary"]["priced"] == n
        await verify_snapshot("current")
    async with c.engine.begin() as conn:
        await conn.execute(
            update(versions).where(versions.c.offer_id == ids[1]).values(listed_price=D(610))
        )
    response = ok(await client.post(url + "/approve", json=dict(revision=4)), 409)
    assert response["code"] == "terms" and response["changes"][0]["fields"]["total"] == [
        "1002.00",
        "1220.00",
    ]
    confirm = {"revision": 4, "confirmation": response["confirmation"]}
    original = c.spec_documents.results

    async def interrupted(*args, **kwargs):
        raise OSError("Прервано формирование Excel")

    monkeypatch.setattr(c.spec_documents, "results", interrupted)
    with pytest.raises(OSError):
        await c.spec_review.change(jid, "operator", dict(confirm, action="approve"))
    assert (await client.get(url + "/result.xlsx")).status_code == 200
    monkeypatch.setattr(c.spec_documents, "results", original)
    for _ in range(2):
        approved = ok(await client.post(url + "/approve", json=confirm))
        assert approved["status"] == "approved" and approved["revision"] == 5
    assert (await client.get(url + "/result.json?revision=4")).status_code == 409
    doc = ok(await client.get(url + "/result.json?revision=5"))
    book = load_workbook(BytesIO((await client.get(url + "/result.xlsx?revision=5")).content))
    assert len(book.sheetnames) == 1
    fixed = await verify_snapshot("approved")
    assert all(not o["selectable"] for item in fixed["items"] for o in item["pricing"]["offers"])
    assert doc["pricing_summary"]["budget_total"] == "1220.00"
    p = doc["items"][0]["pricing"]
    assert p["selection_source"] == "manual" and p["offer_id"] == str(ids[1])
    assert book.active["L2"].value == 1220 and book.active["AA2"].value == "1 / " + code
    assert "вручную" in book.active["I2"].comment.text
    assert book.active["I3"].value is None and book.active["AC3"].hyperlink is None
    assert book.active["C3"].value == item["Caption"] and book.active["E3"].value == 2
    book.close()
    async with c.engine.begin() as conn:
        await conn.execute(
            update(offers).where(offers.c.id == ids[1]).values(is_available_in_source=False)
        )
    assert fixed == await verify_snapshot("approved")
    assert ok(await client.get(url + "/result.json?version=automatic&view=onec")) == automatic
    assert (
        await client.patch(url + "/selection", json=dict(payload, revision=5))
    ).status_code == 422
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == jid)
            .values(finished_at=datetime.now(UTC) - timedelta(days=300))
        )
    assert (await client.get(url + "/review")).status_code == 410
    assert (await client.get(url + "/result.json")).status_code == 410
