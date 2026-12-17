# tests/test_specification_local.py
"""Регрессии локального меню, извлечения цитат и обновления короткого списка."""

import json
from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from openpyxl import load_workbook

from app.application.specification_name_matching import SearchUnavailable, SpecificationNames
from app.application.specification_pricing import SpecificationPricing
from app.application.specification_refresh import WITHDRAWN, annotate, channel, update_selected
from app.domain.specification_facts import caption_facts
from app.domain.specification_prices import best_price
from app.domain.specification_quantities import PriceUnavailable, order_units
from app.domain.specification_recalculation import propose, recalculate
from app.domain.specification_review import (
    EMPTY,
    InvalidSelection,
    initial,
    make_registry,
    merge_document,
    present,
    totals,
)
from app.domain.specification_variants import compare, technical_key
from app.infrastructure.specification_io import SpecificationDocuments, export, write_json
from app.infrastructure.storage import Storage
from tests.test_specification_commercial import CONTEXT, seller
from tests.test_specification_pricing import query

NAME = "Вводно-распределительное устройство 1200x1200x300мм, IP54 в соответствии со схемой. ВРУ-ИТП Россия"


def test_caption_only_grounded():
    wrong = [
        dict(name="Тип изделия", value="сборка", unit=None, evidence="устройство"),
        dict(name="Бренд", value="Россия", unit=None, evidence="Россия"),
        dict(name="Модель", value="IP31", unit=None, evidence="IP54"),
        dict(name="Высота", value="1700", unit="мм", evidence="1700×800×450"),
    ]
    facts = caption_facts(NAME, wrong)
    assert [v["value"] for v in facts] == [
        "Вводно-распределительное устройство",
        "1200 × 1200 × 300",
        "IP54",
        "ВРУ-ИТП",
        "В соответствии со схемой",
    ]
    assert all(v["evidence"] in NAME for v in facts)
    assert not caption_facts("???", wrong)
    cable = caption_facts("Кабель ППГнг(A)-HF 5х1,5 Россия", [])
    assert {"5", "1.5"} <= {v["value"] for v in cable}
    bolt = caption_facts("Болт М6х20", [])
    assert any(v["name"] == "Длина" and v["evidence"] == "М6х20" for v in bolt)


def test_confirm_literal_designation_and_preserve_type_word_order():
    props = [
        dict(
            name="Вид изделия",
            value="Калоши диэлектрические",
            unit=None,
            evidence="Диэлектрические калоши",
        ),
        dict(name="Обозначение", value="У136", unit=None, evidence="У136"),
        dict(name="Обозначение", value="У13", unit=None, evidence="У136"),
    ]
    assert [v["value"] for v in caption_facts("Диэлектрические калоши У136", props)] == [
        "Диэлектрические калоши",
        "У136",
    ]
    assert caption_facts("Ввод D=6-12мм", [])[0]["value"] == "6-12"
    assert caption_facts("Коврик 750*750-6мм", [])[0]["value"] == "750 × 750-6"


def test_physical_dimensions_and_prepositions_are_not_cable_or_voltage():
    box = "Коробка ответвительная с кабельными вводами, 100х100х50мм, IP55 DKC"
    assert {v["name"] for v in caption_facts(box, [])} == {
        "Размеры",
        "Степень защиты",
        "Тип изделия",
    }
    elbow = "Угол CD 90 вертикальный внешний 90° 400/50 в комплекте DKC"
    assert {v["name"] for v in caption_facts(elbow, [])} == {"Угол", "Тип изделия"}
    assert any(v["value"] == "220" for v in caption_facts("Питание 220 В", []))
    assert "Размеры" not in {v["name"] for v in caption_facts("Провод ПуГПнг(A)-HF 1х4 мм", [])}


async def test_cached_batch_includes_search_profile_and_article():
    model = AsyncMock()
    service = SpecificationNames(model, None, None, SimpleNamespace(spec_vlm_batch=2))
    rows = [
        dict(query(n, code="N"), row_id=i)
        for i, n in enumerate([NAME, NAME, "???", "Кабель 3х1,5"])
    ]
    model.extract.side_effect = [
        dict(
            content=json.dumps({"items": [{"row_id": i, "characteristics": []} for i in [0, 2]]}),
            finish="stop",
        ),
        SearchUnavailable("Сбой"),
    ]
    cache = {}
    await service.extract([rows[0], *rows[2:]], cache, AsyncMock())
    assert model.extract.await_args_list[0].args[0] == [rows[0], rows[2]]
    assert cache["0"]["profile"]["kind"] == "сборка"
    assert all(f["value"] != "сборка" for f in cache["0"]["characteristics"])
    assert cache["2"]["characteristics"][0]["source"] == "Article"
    assert cache["3"]["status"] == "error" and cache["3"]["characteristics"]
    await service.extract([rows[0], *rows[2:]], cache, AsyncMock())
    assert model.extract.await_count == 2


def manual_fixture(*, conflict=False, no_price=False):
    row = query("Ящик с трансформатором")
    prices = []
    candidates = []
    for i in range(4):
        offer = seller(
            str(i),
            product_id="a",
            original_name="Ящик " + str(i),
            price_unit="упак." if no_price else "шт.",
        )
        reason = (
            "Класс защиты — требуется IP54, указано IP31" if conflict else "Модель не подтверждена"
        )
        check = dict(
            id=str(i),
            accepted=False,
            match_status="conflict" if conflict else "insufficient",
            confirmed_roles=["type"],
            pricing_eligibility="excluded",
            reasons=[reason],
            conflicting_characteristics=[reason] if conflict else [],
        )
        prices.append(offer)
        candidates.append(("a", check))
    p = {
        **EMPTY,
        "status": "not_found",
        "reason": "Нет совпадения",
        "match_status": "insufficient",
        "warnings": [],
        "estimation_reasons": [],
        "discount_rule_ids": [],
    }
    item = dict(Caption=row["name"], Quantity=2, Units="шт.", pricing=p)
    compare(row, item, p, candidates, {"a": prices}, [], {}, CONTEXT, "https://example.org")
    doc = dict(items=[item], pricing_summary=dict(currency="RUB", budget=False))
    return doc, make_registry(doc, [2]), prices


@pytest.mark.parametrize("no_price", [False, True])
def test_manual_budget_without_order_or_artificial_zero(no_price, tmp_path):
    doc, rows, prices = manual_fixture(no_price=no_price)
    state = initial()
    assert [v["offer_id"] for v in present(rows[0], state)["choices"]] == ["0", "1", "2"]
    assert not present(rows[0], state)["priced"]
    payload = dict(action="select", row_id="0", offer_id="0")
    with pytest.raises(InvalidSelection):
        propose(rows, state, payload | dict(offer_id="3"))
    draft, _ = propose(rows, state, payload)
    _, delta = recalculate(rows, state, draft, payload, {"a": prices}, {}, CONTEXT)
    assert not delta
    draft = json.loads(json.dumps(draft))
    view = present(rows[0], draft)
    assert (
        view["manual_reference"]
        and not view["order_allowed"]
        and view["selected_source"] == "local"
    )
    p = merge_document(doc, rows, draft)["items"][0]["pricing"]
    assert (
        p["status"] == "reference"
        and p["original_eligibility"] == "excluded"
        and p["original_status"] == "insufficient"
    )
    assert p["total"] == (None if no_price else "2000.00")
    assert totals(rows, draft, doc["pricing_summary"])["priced"] == int(not no_price)
    target = tmp_path / "result.xlsx"
    export(tmp_path / "input.json", doc, [2], target)
    book = load_workbook(target)
    assert len(book.worksheets) == 1 and book.active["C2"].value == rows[0]["name"]
    assert book.active["L2"].value == (None if no_price else 2000)
    assert "Выбрано вручную" in book.active["AB2"].value
    if no_price:
        assert book.active["I2"].value is None and p["calculation_error"] and p["raw_price"]
    book.close()
    reset, _ = propose(rows, draft, dict(action="reset", row_id="0"))
    assert not present(rows[0], reset)["priced"]


async def test_legacy_and_conflict_reconfirmation(tmp_path, settings):
    doc, rows, offers = manual_fixture(conflict=True)
    job = dict(
        id=uuid4(),
        parameters=dict(refresh=False),
        progress={"result_path": "version"},
        status="succeeded",
        finished_at=datetime.now(UTC),
    )
    docs = SpecificationDocuments(Storage(tmp_path), settings)
    folder = docs.auto_folder(job)
    folder.mkdir(parents=True)
    rows[0].pop("menu_version")
    rows[0]["choices"] = []
    write_json(folder / "result.json", doc)
    write_json(folder.parent / "input-rows.json", dict(document=doc, indices=[2]))
    assert len((await docs.registry(job))[0]["choices"]) == 3
    write_json(folder / "choices.json", rows)
    restored = await docs.registry(job)
    assert len(restored[0]["choices"]) == 3
    state = initial()
    req = dict(action="select", row_id="0", offer_id="1")
    draft, _ = propose(restored, state, req)
    _, delta = recalculate(restored, state, draft, req, {"a": offers}, {}, CONTEXT)
    assert "IP31" in delta[0]["fields"]["budget_conflict"][1]
    assert not state["updates"]
    await docs.save_review(job, {"status": "approved"})
    assert not (await docs.registry(job))[0]["choices"]


def test_source_scope_withdrawal_and_timeout():
    a = seller("x", can_refresh=True, source_kind="openapi", source_id="s", sku="1", region_id="r")
    ctx = CONTEXT | {"quote_errors": {}}
    assert channel(a, ctx) != channel(a, ctx | {"contract_guid": "other"})
    assert channel(a, ctx) != channel(a | dict(region_id="other"), ctx)
    assert channel(a, ctx) != channel(a | dict(sku="2"), ctx)
    file = a | dict(source_kind="xlsx")
    assert channel(file, ctx) == channel(file | dict(sku="2"), ctx)
    assert channel(file | dict(can_refresh=False), ctx) is None
    annotate({"p": [a]}, {}, ctx, {channel(a, ctx): {"error": WITHDRAWN}})
    assert a["refresh_status"] == "withdrawn" and not ctx["quote_errors"]


async def test_fresh_shortlist_includes_grey_and_deduplicates_before_repricing(tmp_path, settings):
    """Два повтора строки, три адресных SKU. Самая низкая цена меняется после обращения."""
    docs = SpecificationDocuments(Storage(tmp_path), settings)
    ident = uuid4()
    source = {"Caption": "Адаптер", "Quantity": 2, "Units": "шт.", "Article": "X"}
    await docs.prepare(ident, "test.json", json.dumps(dict(items=[source, source])).encode())
    catalog = AsyncMock()
    fixture = [
        seller(
            str(i),
            product_id="a",
            source_id="s",
            supplier_id="seller",
            source_kind="openapi",
            source_adapter="vi_openapi",
            can_refresh=True,
            original_name="Адаптер",
            sku=str(i),
            quote_sku=str(i),
            region_id="R",
            quote_region="R",
            quote_currency_confirmed=True,
            quote_seen=datetime.now(UTC),
            wholesale_price=D(700 + i),
            observed_wholesale=str(700 + i),
            observed_retail="1000",
        )
        for i in range(4)
    ]
    catalog.commercial.return_value = ({"a": fixture}, {})
    catalog.export_products.return_value = {}
    calls = []

    async def refresh(job, offer):
        calls.append(offer["sku"])
        if offer["sku"] == "0":
            fixture[0].update(
                wholesale_price=D(900), observed_wholesale="900", offer_version_id="v2"
            )

    service = SpecificationPricing(docs, catalog, None, None, AsyncMock(), refresh, settings)
    service.exact = AsyncMock(return_value={str(i): ["a", "article", None] for i in range(2)})
    job = dict(
        id=ident,
        filename="test.json",
        lease_token=uuid4(),
        parameters=dict(
            articles=True,
            names=False,
            refresh=True,
            budget=False,
            comparison_currency="RUB",
            tax_comparison_mode="estimate",
        ),
    )
    await service.execute(job)
    rows = await docs.registry(job | {"progress": {"result_path": str(job["lease_token"])}})
    assert calls == ["0", "1", "2", "3"]
    assert rows[0]["automatic"]["offer_id"] == "1"
    assert rows[0]["automatic"]["total"] == "1402.00"
    book = load_workbook(docs.folder(ident) / str(job["lease_token"]) / "result.xlsx")
    assert book.active["I2"].value == 701 and book.active["L3"].value == 1402
    book.close()


async def test_selected_recheck_inside_ttl_and_outage(settings):
    """Ручное обновление в соседнем окне, известная цена после таймаута и отзыв тарифа."""
    _, rows, offers = manual_fixture()
    offer = offers[0]
    offer.update(source_kind="xlsx", source_id="file", can_refresh=True)
    job = dict(parameters={"refresh": True})
    ctx = CONTEXT | {"quote_errors": {}}
    now = datetime.now(UTC).isoformat()
    group = {"a": [offer]}
    annotate(group, {}, ctx, {channel(offer, ctx): {"at": now}})
    checked = rows[0]["choices"][0]
    for k in ("refresh_key", "refresh_status", "checked_at", "technical_key"):
        checked[k] = technical_key(offer) if k == "technical_key" else offer[k]
    state = initial()
    req = dict(action="select", row_id="0", offer_id="0")
    service = SimpleNamespace(
        refresh=AsyncMock(side_effect=[TimeoutError(), WITHDRAWN]),
        settings=settings,
        catalog=AsyncMock(),
    )
    service.catalog.commercial.return_value = (group, {})

    async def verify():
        draft, _ = propose(rows, state, req)
        await update_selected(service, job, rows, state, draft, req, group, {}, {"a"}, None, ctx)
        _, delta = recalculate(rows, state, draft, req, group, {}, ctx)
        return draft["updates"]["0"]["price"], delta

    await verify()
    service.refresh.assert_not_awaited()
    offer.update(offer_version_id="v3")
    job["parameters"]["refresh"] = False
    await verify()
    service.refresh.assert_not_awaited()
    job["parameters"]["refresh"] = True
    p, changes = await verify()
    assert p["total"] == "2000.00" and p["quote_warning"] and not p["order_allowed"]
    assert "saved_price" in changes[0]["fields"]
    p, _ = await verify()
    assert p["total"] is None and not p["raw_price"] and p["refresh_status"] == "withdrawn"
    assert service.refresh.await_count == 2


def test_catalog_outside_menu_does_not_hide_better_fresh_quote():
    """Артикулы с одной налоговой базой сравнимы даже при наличии сторонней цены XML."""
    quote = dict(
        supplier_id="seller",
        source_type="openapi_products",
        source_field="wholesale_price",
        price_type="contract",
        vat_comparable=False,
        source_vat_mode="unknown",
        vat_rate=None,
        unit_changed=False,
        excess_quantity="0",
        offer_id="a",
        total="9348.00",
        warnings=[],
    )
    other = quote | {"offer_id": "b", "total": "6333.00", "warnings": []}
    xml = quote | {
        "offer_id": "c",
        "source_type": "price_list",
        "price_type": "catalog",
        "total": "99.00",
        "warnings": [],
    }
    assert best_price([quote, other, xml])["offer_id"] == "b"
    assert best_price([quote, dict(other, supplier_id="another"), xml])["offer_id"] == "a"


def test_uncertain_piece_or_box_is_not_a_lot():
    box = seller(
        source_kind="openapi",
        price_unit="Штука",
        original_name="Ввод PG13,5 50 шт. код123",
        catalog_parameters=[dict(name="Количество в упаковке", unit="шт", value="50.000")],
    )
    line = dict(quantity=150, unit="шт.")
    with pytest.raises(PriceUnavailable, match="за одну штуку или за упаковку"):
        order_units(line, box)
    units = order_units(line, box | dict(price_unit="Упаковка 50 шт"))
    assert units.quantity == 3 and units.actual == 150
    assert order_units(line, box | dict(original_name="Одиночный ввод")).quantity == 150
