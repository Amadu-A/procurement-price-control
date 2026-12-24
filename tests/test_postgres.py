# tests/test_postgres.py
"""Сквозные операции HTTP над отдельной тестовой PostgreSQL."""

import asyncio
import hashlib
import json
import os
import re
from base64 import b64encode
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import func, insert, select, update

from app.application.source_ports import SourceDownload, SourceFormatError
from app.infrastructure.database.jobs import Conflict
from app.infrastructure.database.schema import (
    allocations,
    candidates,
    items,
    jobs,
    mappings,
    observations,
    offers,
    operations,
    plans,
    price_lists,
    products,
    scopes,
    sessions,
    source_conflicts,
    sources,
    versions,
)
from app.infrastructure.sources import http
from app.main import create_app

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)
VALTEC_BOOK = Path("examples/Valtec_price.xlsx")
VALTEC_PROFILE = Path("tests/fixtures/valtec_profile.json")


@pytest.fixture
async def flow(settings):
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
    if test_db := os.getenv("PPC_TEST_POSTGRES_DB"):
        assert test_db.startswith("procurement_quality_")
        settings.postgres_db = test_db
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver"
        ) as client,
    ):
        response = await client.post(
            "/login", data={"password": settings.operator_password.get_secret_value()}
        )
        assert response.status_code == 303
        markup = (await client.get("/login")).text
        token = re.search(r'name="csrf-token" content="([^"]+)"', markup)
        assert token
        client.headers["X-CSRF-Token"] = token[1]
        yield client, app.state.container


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


async def create_supplier(client, name="Поставщик", commercial=None):
    supplier = ok(
        await client.post(
            "/api/v1/suppliers",
            json={
                "slug": f"test-{uuid4()}",
                "name": name,
                "onec_guid": str(uuid4()),
            },
        ),
        201,
    )
    source = ok(
        await client.post(
            f"/api/v1/suppliers/{supplier['id']}/sources",
            json={
                "name": f"Основной прайс {name}",
                "code": "main",
                "full_catalog": True,
                "config": {"commercial": commercial or {}},
            },
        ),
        201,
    )
    return supplier, source


async def upload(client, source, file, *, key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return await client.post(
        "/api/v1/price-lists/upload",
        data={"source_id": source},
        files={
            "file": (
                "catalog.xlsx",
                file,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=headers,
    )


async def consume(container, job_id):
    job, source = await container.jobs.claim(UUID(job_id))
    try:
        operation = (
            container.refresh_offer_quote
            if job["kind"] == "offer_quote"
            else container.import_price
        )
        await operation.execute(job, source, container.jobs.progress)
    except SourceFormatError as error:
        await container.import_store.finish(job, error=str(error))
    await container.import_store.rotate(source["id"])
    return await container.jobs.get(job["id"])


@pytest.mark.asyncio
async def test_manual_series_matrix_observations_and_reupload(flow, tmp_path):
    from openpyxl import Workbook

    client, container = flow
    supplier = ok(
        await client.post(
            "/api/v1/suppliers",
            json={
                "name": "Проверка ручных серий",
                "create_default_source": False,
            },
        ),
        201,
    )
    sid = supplier["id"]
    ok(await client.patch(f"/api/v1/suppliers/{sid}", json={"connection": {"url": None}}))
    assert ok(await client.get(f"/api/v1/suppliers/{sid}/sources")) == []
    source = ok(
        await client.post(
            f"/api/v1/suppliers/{sid}/sources",
            json={
                "name": "Матрица",
                "code": "matrix",
                "config": {"parser": "gazovik_xlsx", "structured_only": True},
            },
        ),
        201,
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "MADAS_2"
    sheet.append(["Точную цену уточняйте, указаны в евро!"])
    sheet.append(["Дроссельные заслонки RGSF производства MADAS"])
    sheet.append(["DN", "Код", "Цена с НДС, €", "Код", "Цена с НДС, €"])
    tag = str(uuid4())[:8]
    sheet.append([50, tag, "по запросу", tag, 54])
    path = tmp_path / "matrix.xlsx"
    book.save(path)
    for repeat in (False, True):
        job = await consume(
            container, ok(await upload(client, source["id"], path.read_bytes()), 202)["id"]
        )
        assert job["status"] == "succeeded", job["error"]
        assert bool(job["progress"].get("unchanged_file")) == repeat
    async with container.engine.connect() as conn:
        pairs = (
            await conn.execute(
                select(offers.c.id, offers.c.product_id).where(
                    offers.c.source_id == UUID(source["id"])
                )
            )
        ).all()
        assert len(pairs) == len({row.product_id for row in pairs}) == 2
        records = (
            (
                await conn.execute(
                    select(observations.c.original_payload).where(
                        observations.c.source_id == UUID(source["id"])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {r["price_cell"] for r in records} == {"C4", "E4"}
        assert all(r["sheet"] == "MADAS_2" and r["row"] == 4 for r in records)

    other = ok(
        await client.post(
            f"/api/v1/suppliers/{sid}/sources",
            json={
                "code": "efi_balancing",
                "name": "Балансировка",
                "config": {"parser": "efi_balancing"},
            },
        ),
        201,
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "Балансировочные клапаны муфт."
    sheet.append(
        [
            "Ручная балансировка",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "Введите скидку",
            None,
            0,
        ]
    )
    sheet.append(
        [
            "Изображение",
            "Тип присоединения",
            "DN",
            "Kvs",
            "Модификация",
            "Код",
            "Код с 2027 г.",
            None,
            "Цена руб. без НДС",
        ]
    )
    sheet.append(
        [
            None,
            "Резьба",
            15,
            2,
            None,
            "A-" + tag,
            None,
            None,
            100,
            "=I3*1.22",
            "=ROUND(J3*(1-$L$1),2)",
        ]
    )
    sheet.append(["Балансировочный прибор"])
    sheet.append(
        [None, "Измерительный прибор", None, None, None, "B-" + tag, None, None, "По запросу"]
    )
    book.save(path)
    job = await consume(
        container, ok(await upload(client, other["id"], path.read_bytes()), 202)["id"]
    )
    assert job["status"] == "succeeded", job["error"]
    assert len(ok(await client.get(f"/api/v1/suppliers/{sid}/sources"))) == 2
    for imported_source in (source, other):
        response = await client.get(
            "/api/v1/price-lists", params={"source_id": imported_source["id"]}
        )
        assert ok(response)[0]["retained"]


@pytest.mark.asyncio
@pytest.mark.parametrize("main_first", [False, True])
async def test_rashwork_partial_series_preserve_identity_and_prices(flow, main_first):
    from app.domain.specification_prices import source_tariffs
    from app.infrastructure.database.enrichment_inputs import inputs
    from tests.test_rashwork import sample

    client, c = flow
    supplier, first = await create_supplier(client, "Сверка двух прайсов")
    sid = UUID(supplier["id"])
    second = ok(
        await client.post(
            f"/api/v1/suppliers/{sid}/sources",
            json={"code": "partial", "name": "Датированная серия"},
        ),
        201,
    )
    for source, parser in ((first, "rashwork_comparison"), (second, "rashwork_catalog")):
        ok(
            await client.patch(
                "/api/v1/sources/" + source["id"],
                json={"config": {"parser": parser}, "full_catalog": False},
            )
        )
    tag = "200-050-" + str(uuid4().int % 10000000000)

    async def publish(main, **kwargs):
        data = sample(main, tag=tag, **kwargs)
        job = await consume(
            c, ok(await upload(client, (second if main else first)["id"], data), 202)["id"]
        )
        assert job["status"] == "succeeded", job["error"]
        return data

    await publish(main_first)
    async with c.engine.connect() as conn:
        oid, pid = (
            await conn.execute(
                select(offers.c.id, offers.c.product_id).where(offers.c.supplier_id == sid)
            )
        ).one()
    await publish(not main_first)
    await publish(False, retail=200)
    last = await publish(True, rate=14)
    job = await consume(c, ok(await upload(client, second["id"], last), 202)["id"])
    assert job["progress"]["unchanged_file"]
    async with c.engine.connect() as conn:
        actual = (
            await conn.execute(
                select(offers.c.id, offers.c.product_id, offers.c.sku).where(
                    offers.c.supplier_id == sid
                )
            )
        ).one()
        assert actual == (oid, pid, "00000241")
        assert (
            await conn.scalar(
                select(func.count()).select_from(versions).where(versions.c.offer_id == oid)
            )
            == 4
        )
        assert (
            await conn.scalar(
                select(func.count()).select_from(observations).where(observations.c.offer_id == oid)
            )
            == 4
        )
        assert oid in await inputs(conn, [pid], offer_ids=[oid])
    grouped, _ = await c.spec_catalog.commercial([pid])
    offer = next(o for o in grouped[str(pid)] if o["supplier_id"] == sid)
    assert offer["source_terms"]["discount_percent"] == "35"
    assert offer["price_date"].isoformat() == "2026-08-18"
    gross, retail, kind, _ = source_tariffs(offer, {"tax_comparison_mode": "estimate"})
    assert (gross.amount, retail.amount, kind) == (
        Decimal("1110.20"),
        Decimal("1708"),
        "discounted_retail",
    )
    net, *_ = source_tariffs(offer, {"tax_comparison_mode": "without_vat"})
    assert net.amount == 910


@pytest.mark.asyncio
async def test_rashwork_new_layout_update_retains_two_variants_and_other_series(flow):
    from tests.test_rashwork import compact, sample

    client, c = flow
    supplier, main = await create_supplier(client, "Арматура с разными исполнениями")
    separate = ok(
        await client.post(
            f"/api/v1/suppliers/{supplier['id']}/sources",
            json={
                "code": "other",
                "name": "Сравнение",
                "config": {"parser": "rashwork_comparison"},
                "full_catalog": False,
            },
        ),
        201,
    )
    ok(
        await client.patch(
            "/api/v1/sources/" + main["id"],
            json={"config": {"parser": "rashwork_catalog"}, "full_catalog": False},
        )
    )

    async def publish(source, book):
        queued = ok(await upload(client, source["id"], book), 202)
        job = await consume(c, queued["id"])
        assert job["status"] == "succeeded", job.get("error")
        return job["progress"]

    async def snapshot():
        async with c.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.current_version_id,
                        offers.c.is_available_in_source,
                        versions.c.price_with_vat,
                        versions.c.source_terms,
                        products.c.attributes["characteristics"].label("facts"),
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .join(products, products.c.id == offers.c.product_id)
                    .where(offers.c.supplier_id == UUID(supplier["id"]))
                )
            }

    suffix = uuid4().hex[:8]
    tag = "200-050-16-" + suffix
    await publish(separate, sample(False, tag="300-050-16-" + suffix))
    await publish(main, sample(True, tag=tag))
    before = await snapshot()
    common = "Затвор дисковый поворотный РАШВОРК " + tag + ", DN050, PN16, М/Ф, "
    code = "00000241"
    other = "00000662"
    first = (code, tag, common + "рукоятка", None)
    second = (other, tag, common + "под привод", None)
    data = compact([("Затворы", 0), second, first])
    p = await publish(main, data)
    assert (p["new_products"], p["updated_offers"], p["new_offers"], p["new_versions"]) == (
        1,
        1,
        1,
        2,
    )
    saved = await snapshot()
    assert saved[code].id == before[code].id and saved[code].product_id == before[code].product_id
    assert saved[code].product_id != saved[other].product_id
    assert saved[code].source_terms["rub_per_cny"] == "12.3456"
    assert saved[code].price_with_vat == Decimal("981.10")
    fields = {f["name"]: f["value"] for f in saved[other].facts}
    assert fields["Исполнение под привод"] == "Да"
    assert fields["Единица измерения"] == "шт"
    async with c.engine.connect() as conn:
        from app.infrastructure.database.characteristics import refresh_products

        assert (await refresh_products(conn, [saved[other].product_id]))["updated"] == 0
        meta = await conn.scalar(
            select(products.c.attributes["characteristic_provenance"]).where(
                products.c.id == saved[other].product_id
            )
        )
        assert meta["sources"][0]["supplement"]
    assert all(saved[k] == r for k, r in before.items() if k != code)
    # Карточка, принятая до поддержки дополнений. Имитация только в изолированной БД теста.
    async with c.engine.begin() as conn:
        target = products.c.id == saved[other].product_id
        attrs = await conn.scalar(select(products.c.attributes).where(target))
        attrs["characteristics"] = []
        for item in attrs["characteristic_provenance"]["sources"]:
            item.pop("supplement", None)
        await conn.execute(update(products).where(target).values(attributes=attrs))
    repaired = await publish(main, data)
    assert repaired["unchanged_file"] and repaired["refreshed_characteristics"] == 1
    assert repaired["price_list_id"] == p["price_list_id"] and repaired["new_versions"] == 0
    assert saved == await snapshot()
    repeat = await publish(main, data)
    assert repeat["unchanged_file"] and repeat["refreshed_characteristics"] == 0
    assert saved == await snapshot()
    moved = await publish(main, compact([("Затворы", 0), first, second]))
    assert moved["new_versions"] == moved["new_products"] == 0 and await snapshot() == saved
    async with c.engine.connect() as conn:
        history = (
            await conn.execute(
                select(versions.c.source_terms, versions.c.price_with_vat).where(
                    versions.c.offer_id == saved[code].id
                )
            )
        ).all()
        assert len(history) == 2
        assert {(r.source_terms["rub_per_cny"], r.price_with_vat) for r in history} == {
            ("13", Decimal("1030.90")),
            ("12.3456", Decimal("981.10")),
        }


@pytest.mark.asyncio
async def test_kpsr_manual_upload_prices_repeat_and_search(flow):
    from datetime import date

    from app.application.specification_pricing import matched_products, offers_for_rows
    from app.domain.kpsr_request import request
    from app.domain.specification_candidates import search_terms
    from app.domain.specification_prices import choose_price
    from app.domain.structured_matching import evaluate
    from tests.test_kpsr import CONFIG, QUERY, STAMP, sample

    client, c = flow
    supplier, source = await create_supplier(client, "Арматура")
    ok(await client.patch("/api/v1/sources/" + source["id"], json={"config": CONFIG}))

    async def publish(data):
        response = await client.post(
            "/api/v1/price-lists/upload",
            data={"source_id": source["id"]},
            files={"file": ("прайс.xlsm", data, "application/vnd.ms-excel.sheet.macroEnabled.12")},
        )
        job = await consume(c, ok(response, 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    data = sample()
    assert (await publish(data))["new_products"] == 1
    assert (await publish(data))["unchanged_file"]
    for query in (
        STAMP,
        "КПСР 2.11-15",
        "PN16",
        "КПСР DN15 СЧ",
        "REGADA ST mini",
        "класс IV",
        QUERY,
    ):
        result = ok(
            await client.get("/api/v1/products", params=dict(q=query, supplier=supplier["id"]))
        )
        assert result["total"] == 1, query
    q = dict(name=QUERY, article="", note="", brand="", unit="шт", quantity="1")
    fields = request(q)[1]
    ids = (await c.spec_catalog.additional_candidates({"1": search_terms(q, fields)}))["1"]
    cards = await c.spec_catalog.cards(ids, structured=True)
    ranked = [(i, None) for i in ids]
    choice, report = evaluate(q, {"verified": fields}, ranked, cards)
    assert choice
    accepted = {o["id"]: o for r in report for o in r["offers"] if o["accepted"]}
    selected, rules = await c.spec_catalog.commercial(
        [pid for pid, _, _ in matched_products(choice)]
    )
    eligible = offers_for_rows({"1": choice}, selected, {"1": accepted})["1"]
    priced = choose_price(
        q,
        [o for o in eligible if str(o["supplier_id"]) == supplier["id"]],
        rules,
        dict(
            date=date(2026, 12, 15),
            tax_comparison_mode="estimate",
            comparison_currency="RUB",
            quote_errors={},
        ),
    )
    assert priced["match_status"] == "preliminary"
    assert Decimal(priced["purchase_price"]) == 46242 and priced["discount_percent"] == "58"
    assert {v["name"] for v in priced["unconfirmed_characteristics"]} == {
        "Климатическое исполнение",
        "Пропускная способность Kv",
    }
    assert not evaluate(
        dict(q, name=QUERY.replace("СЧ", "СТ")), {"verified": fields}, ranked, cards
    )[0]
    assert (await publish(sample(120000, 37, "15.11.2025")))["new_versions"] == 1
    async with c.engine.connect() as conn:
        versions_query = (
            select(versions.c.price_without_vat)
            .join(offers, offers.c.id == versions.c.offer_id)
            .where(offers.c.source_id == UUID(source["id"]))
        )
        assert sorted(await conn.scalars(versions_query)) == [46242, 50400]


@pytest.mark.asyncio
async def test_selective_enrichment_for_existing_product(flow, xlsx, monkeypatch):
    from sqlalchemy import text

    from app.infrastructure.database.imports import Publisher

    client, c = flow
    _, a = await create_supplier(client, "Завод")
    _, b = await create_supplier(client, "Дистрибьютор")
    code = "FK-" + uuid4().hex[:8]
    original = Publisher.publish

    async def selective(self, conn, source, parsed, *args, **kwargs):
        parsed.counts["selective_enrichment"] = True
        parsed.rows[0]["raw"]["needs_enrichment"] = str(source["id"]) == b["id"]
        return await original(self, conn, source, parsed, *args, **kwargs)

    monkeypatch.setattr(Publisher, "publish", selective)

    async def publish(source, name, price):
        header = ["Код", "Наименование", "Артикул производителя", "Производитель", "Цена"]
        book = xlsx([header, ["001", name, code, "Завод ФК", price]])
        job = await consume(c, ok(await upload(client, source["id"], book), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]["new_products"]

    assert await publish(a, "Фланец плоский стальной приварной", 11) == 1
    name = "Фланец плоский Ду 20"
    assert await publish(b, name, 12) == 0
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                text("""SELECT count(*) FROM catalog_enrichment_items e
            JOIN supplier_offers o ON o.product_id=e.product_id
            WHERE o.source_id=:sid AND e.status='pending'"""),
                dict(sid=b["id"]),
            )
            == 1
        )
    calls = []

    async def model(items):
        calls.extend(r["name"] for r in items if r["mpn"] == code)
        return dict(
            content=json.dumps(
                {"items": [dict(row_id=r["row_id"], characteristics=[]) for r in items]}
            ),
            usage={},
            finish="stop",
        )

    monkeypatch.setattr(c.models, "extract_catalog", model)
    while await c.catalog_enrichment.step():
        assert len(calls) <= 2
    assert sorted(calls) == sorted([name, "Фланец плоский стальной приварной"])
    async with c.engine.connect() as conn:
        facts = await conn.scalar(
            text("""SELECT p.attributes->'characteristics'
            FROM products p JOIN supplier_offers o ON o.product_id=p.id
            WHERE o.source_id=:sid AND o.characteristic_extraction IS NOT NULL"""),
            dict(sid=b["id"]),
        )
    assert any(v["name"] == "Условный проход" for v in facts)
    assert await publish(b, name, 15) == 0
    assert not await c.catalog_enrichment.step() and len(calls) == 2


@pytest.mark.asyncio
async def test_catalog_enrichment_import_batches_and_checkpoints(flow, xlsx, monkeypatch):
    from app.application.specification_name_matching import SearchUnavailable
    from app.infrastructure.database.characteristics import refresh_products

    client, c = flow
    supplier, source = await create_supplier(client, "Контроль обогащения")
    tag = uuid4().hex[:9]
    header = ["Код", "Наименование", "Артикул производителя", "Производитель", "Цена"]
    rows = [
        [f"{i:04}", f"Фланец плоский Ду {i + 1} Ру25", f"{tag}-{i}", "Завод проверки", 11]
        for i in range(250)
    ]

    async def publish(rows, data=None):
        job = await consume(
            c, ok(await upload(client, source["id"], data or xlsx([header, *rows])), 202)["id"]
        )
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    assert (await publish(rows))["new_products"] == 250
    store = c.enrichment_jobs
    task = await store.control("status", auto=True)
    ident = task["job_id"]
    assert task["progress"]["selected"] == 250
    calls = []

    async def model(items):
        calls.append(len(items))
        return {
            "content": json.dumps(
                {"items": [{"row_id": r["row_id"], "characteristics": []} for r in items]}
            ),
            "usage": {"prompt_tokens": 30, "completion_tokens": 15},
            "finish": "stop",
        }

    monkeypatch.setattr(c.models, "extract_catalog", model)
    assert await c.catalog_enrichment.step()
    assert (await store.control("pause", ident))["status"] == "paused"
    assert not await c.catalog_enrichment.step()
    assert (await store.control("resume", ident))["progress"]["processed"] == 100
    claimed = await store.claim()
    assert claimed and not await store.claim()
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == ident)
            .values(lease_until=func.now() - timedelta(seconds=1))
        )
    await c.jobs.recover()
    while await c.catalog_enrichment.step():
        pass
    assert calls == [100, 100, 50]
    state = await store.control("status", ident)
    assert state["status"] == "succeeded" and state["progress"]["enriched"] == 250
    async with c.engine.begin() as conn:
        pid, snapshot = (
            await conn.execute(
                select(offers.c.product_id, offers.c.characteristic_extraction).where(
                    offers.c.source_id == UUID(source["id"]), offers.c.mpn_raw == rows[0][2]
                )
            )
        ).one()
        assert (await refresh_products(conn, [pid]))["updated"] == 0
        assert snapshot["input"]["name"] == rows[0][1]
        attrs = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
        assert (
            attrs["characteristic_provenance"]["text_sources"][0]["offer_id"]
            == snapshot["offer_id"]
        )
    rows[0][-1] = 13
    new_price = xlsx([header, *rows])
    assert (await publish(rows, new_price))["new_products"] == 0
    assert not await c.catalog_enrichment.step() and calls == [100, 100, 50]
    assert (await publish(rows, new_price))["unchanged_file"]
    rows[0][1] = rows[0][1].replace("Ру25", "Ру16")
    await publish(rows)
    pending = await store.control("status", auto=True)
    assert pending["progress"]["selected"] == 1
    async with c.engine.connect() as conn:
        old = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
        assert all(f["name"] != "Номинальное давление" for f in old["characteristics"])

    async def offline(rows):
        raise SearchUnavailable("Остановлен тестовый VLM")

    monkeypatch.setattr(c.models, "extract_catalog", offline)
    assert await c.catalog_enrichment.step()
    assert (await store.control("status", pending["job_id"]))["progress"]["processed"] == 0
    await store.control("resume", pending["job_id"])
    monkeypatch.setattr(c.models, "extract_catalog", model)
    assert await c.catalog_enrichment.step()
    # Новый прайс может прийти между записью пакета и завершением того же задания.
    rows[0][1] = rows[0][1].replace("Ру16", "Ру10")
    await publish(rows)
    again = await store.control("status", auto=True)
    assert again["job_id"] == pending["job_id"] and again["progress"]["selected"] == 2
    assert await c.catalog_enrichment.step()
    assert not await c.catalog_enrichment.step()
    assert calls == [100, 100, 50, 1, 1]
    async with c.engine.connect() as conn:
        fresh = await conn.scalar(select(products.c.attributes).where(products.c.id == pid))
        assert [
            f["value"] for f in fresh["characteristics"] if f["name"] == "Номинальное давление"
        ] == ["10"]
    manual = await store.start(5, UUID(supplier["id"]), True)
    assert (await store.start(5, UUID(supplier["id"]), True))["job_id"] == manual["job_id"]
    assert not await c.catalog_enrichment.step()
    assert (await store.control("status", manual["job_id"]))["progress"]["selected"] == 0


@pytest.mark.asyncio
async def test_one_refresh_deferred_and_exhausted(flow, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.source_ports import SourceAccessError
    from app.workers.imports import process

    client, c = flow
    await c.terms.initialize()
    supplier, original = await create_supplier(client, "Ночные слоты")
    endpoint = "/api/v1/sources/" + original["id"]
    source = ok(
        await client.patch(
            endpoint,
            json=dict(
                enabled=True,
                url="https://supplier.example/file.csv",
                refresh_interval_hours=168,
                refresh_time="04:19",
                refresh_weekday=2,
            ),
        )
    )
    assert source["refresh_weekday"] == 2 and source["refresh_time"] == "04:19"
    assert (await client.patch(endpoint, json=dict(refresh_time="24:00"))).status_code == 422
    other = ok(
        await client.post(
            f"/api/v1/suppliers/{supplier['id']}/sources",
            json=dict(name="Другая серия", enabled=True, url="https://supplier.example/other.csv"),
        ),
        201,
    )
    manual = await asyncio.gather(*(client.post(endpoint + "/refresh") for _ in range(2)))
    first, second = [ok(r, 202)["id"] for r in manual]
    assert first == second
    ident = UUID(first)
    execute = AsyncMock(side_effect=SourceAccessError("Лимит", 429, retry_after=420))
    monkeypatch.setattr(c.import_price, "execute", execute)
    message = SimpleNamespace(body=first.encode(), process=lambda **kw: nullcontext())
    for attempt in (1, 2):
        await process(c, message)
        async with c.engine.begin() as conn:
            entry = (await conn.execute(select(jobs).where(jobs.c.id == ident))).mappings().one()
            assert entry["status"] == "queued" and entry["attempts"] == attempt
            assert entry["retry_at"] >= entry["started_at"] + timedelta(seconds=419)
            assert not await conn.scalar(
                select(jobs.c.id).where(jobs.c.source_id == UUID(other["id"]))
            )
        assert await c.jobs.claim(ident) is None
        assert ok(await client.post(endpoint + "/refresh"), 202)["id"] == first
        send = AsyncMock()
        await c.jobs.dispatch(send)
        assert not any(call.args[0] == ident for call in send.await_args_list)
        async with c.engine.begin() as conn:
            await conn.execute(update(jobs).where(jobs.c.id == ident).values(retry_at=func.now()))
    await process(c, message)
    assert execute.await_count == 3 and (await c.jobs.get(ident))["status"] == "failed"
    current = await c.catalog.get_source(UUID(source["id"]))
    assert current["last_error"] == "Лимит" and current["last_checked_at"] is None
    assert current["next_refresh_at"].isoformat().replace("+00:00", "Z") == source[
        "next_refresh_at"
    ].replace("+00:00", "Z")
    # При смене адреса ожидающее задание не должно обращаться к новому поставщику.
    pending = ok(await client.post(endpoint + "/refresh"), 202)["id"]
    message.body = pending.encode()
    await process(c, message)
    assert execute.await_count == 4
    ok(
        await client.patch(
            endpoint, json={"refresh_interval_hours": 0, "url": "https://supplier.example/new.csv"}
        )
    )
    async with c.engine.begin() as conn:
        await conn.execute(
            update(jobs).where(jobs.c.id == UUID(pending)).values(retry_at=func.now())
        )
    await process(c, message)
    stopped = await c.jobs.get(UUID(pending))
    assert stopped["status"] == "failed" and "изменён" in stopped["error"]
    assert execute.await_count == 4


async def test_schedule_downloads_new_publication_into_same_series(flow, monkeypatch):
    client, container = flow
    day = 3
    downloads = []

    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /prices-\n")
        if request.url.path == "/publication":
            return httpx.Response(
                200,
                text="".join(
                    f"<div>Прайс от {n} декабря 2026 года <a href='/prices-{n}.csv'>скачать</a></div>"
                    for n in {day, min(day, 3)}
                ),
            )
        assert request.url.path == f"/prices-{day}.csv"
        downloads.append(day)
        return httpx.Response(
            200, content=f"SKU;Product Name;Price\n0007;Test valve;{day}0\n".encode()
        )

    monkeypatch.setattr(http, "PinnedTransport", lambda: httpx.MockTransport(respond))
    data = {
        "url": "https://supplier.example/publication",
        "refresh_interval_hours": 6,
        "respect_robots_txt": True,
    }
    supplier = ok(
        await client.post("/api/v1/suppliers", json={"name": "Расписание", "connection": data}), 201
    )
    path = f"/api/v1/suppliers/{supplier['id']}/sources"
    source = ok(await client.get(path))[0]
    ident = UUID(source["id"])
    endpoint = f"/api/v1/sources/{ident}"
    assert source["connection_ok"] is False and "robots.txt" in source["connection_error"]
    before_schedule = source["next_refresh_at"]
    source = ok(await client.patch(endpoint, json={"respect_robots_txt": False}))
    assert source["config"]["robots_exempt_hosts"] == ["supplier.example"]
    assert source["next_refresh_at"] == before_schedule
    assert ok(await client.post("/api/v1/sources/check", json={"source_id": str(ident)}))["ok"]
    async with container.engine.connect() as conn:
        details = await conn.scalar(
            select(operations.c.details).where(
                operations.c.source_id == ident, operations.c.action == "source_robots_policy"
            )
        )
    assert details["respect_robots_txt"] is False and details["robots_exempt_hosts"] == [
        "supplier.example"
    ]
    assert source["next_refresh_at"] and source["url"] == data["url"]
    assert not await container.jobs.schedule_due()
    manual = ok(await client.post(f"/api/v1/sources/{ident}/refresh"), 202)
    assert (await consume(container, manual["id"]))["status"] == "succeeded"
    assert ok(await client.get(path))[0]["next_refresh_at"] == before_schedule
    day = 8
    async with container.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == ident)
            .values(next_refresh_at=func.now() - timedelta(minutes=1))
        )
    assert (
        sum(await asyncio.gather(container.jobs.schedule_due(), container.jobs.schedule_due())) == 1
    )
    async with container.engine.connect() as conn:
        job = await conn.scalar(
            select(jobs.c.id).where(jobs.c.source_id == ident, jobs.c.actor == "scheduler")
        )
    assert (await consume(container, str(job)))["status"] == "succeeded"
    snapshots = ok(await client.get("/api/v1/price-lists", params={"source_id": str(ident)}))
    current = next(row for row in snapshots if row["is_current"])
    assert downloads == [3, 3, 8] and len(snapshots) == 2 and current["filename"] == "prices-8.csv"
    assert (await client.get(f"/api/v1/price-lists/{current['id']}/file")).content.endswith(
        b";80\n"
    )
    day = 1
    stale_job = ok(await client.post(endpoint + "/refresh"), 202)
    failed = await consume(container, stale_job["id"])
    assert failed["status"] == "failed" and "Дата публикации" in failed["error"]
    snapshots_after = ok(await client.get("/api/v1/price-lists", params={"source_id": str(ident)}))
    assert [r["id"] for r in snapshots_after] == [r["id"] for r in snapshots]
    for snapshot in snapshots_after:
        assert (await client.get(f"/api/v1/price-lists/{snapshot['id']}/file")).is_success
    source = ok(await client.patch(f"/api/v1/sources/{ident}", json={"refresh_interval_hours": 0}))
    assert source["next_refresh_at"] is None and source["url"] == data["url"]
    changed = ok(await client.patch(endpoint, json={"url": "https://other.example/prices"}))
    assert (
        changed["config"]["respect_robots_txt"] and "robots_exempt_hosts" not in changed["config"]
    )


@pytest.mark.parametrize("extension", ["xls", "pdf"])
@pytest.mark.asyncio
async def test_upload_and_download_original_new_formats(flow, extension):
    client, container = flow
    _, source = await create_supplier(client)
    body = Path("tests/fixtures", f"price.{extension}").read_bytes()
    accepted = ok(
        await client.post(
            "/api/v1/price-lists/upload",
            data={"source_id": source["id"]},
            files={"file": (f"price.{extension}", body, "application/octet-stream")},
        ),
        202,
    )
    job = await consume(container, accepted["id"])
    assert job["status"] == "succeeded", job["error"]
    assert job["progress"]["product_rows"] == 2
    price_id = job["progress"]["price_list_id"]
    stored = await container.catalog.filespec(UUID(price_id))
    assert stored["path"].endswith("." + extension)
    assert (await client.get(f"/api/v1/price-lists/{price_id}/file")).content == body


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_VALTEC_PUBLICATION_FILE"),
    reason="Нужна контрольная публичная книга VALTEC",
)
@pytest.mark.asyncio
async def test_current_web_valtec_matches_original_rows(flow):
    """Сверяет каждое наблюдение с отдельным чтением ячеек публичного оригинала."""
    from zipfile import ZipFile

    from lxml import etree
    from openpyxl.utils.cell import range_boundaries

    from app.infrastructure.sources.santech.rules import prices

    source_file = Path(os.environ["PPC_TEST_VALTEC_PUBLICATION_FILE"])
    client, container = flow
    _, source = await create_supplier(client, name="Публичный каталог VALTEC")
    accepted = ok(await upload(client, source["id"], source_file.read_bytes()), 202)
    job = await consume(container, accepted["id"])
    assert job["status"] == "succeeded", job["error"]
    snapshot = UUID(job["progress"]["price_list_id"])
    async with container.engine.connect() as conn:
        observed = (
            await conn.execute(
                select(
                    observations.c.sheet_name,
                    observations.c.row_number,
                    observations.c.original_payload,
                    versions.c.listed_price,
                    observations.c.source_item_key,
                    offers.c.product_id,
                    offers.c.id.label("offer_id"),
                    offers.c.source_group_path,
                    observations.c.is_primary,
                    versions.c.price_with_vat,
                    versions.c.price_without_vat,
                )
                .join(versions, versions.c.id == observations.c.offer_version_id)
                .join(offers, offers.c.id == observations.c.offer_id)
                .where(observations.c.price_list_id == snapshot)
            )
        ).all()
    values = {(row.sheet_name, row.row_number): row for row in observed}
    keys_by_variant = {}
    book = load_workbook(source_file, read_only=True)
    expected = 0
    try:
        with ZipFile(source_file) as zipped:
            for sheet in book.worksheets:
                structure = etree.fromstring(zipped.read(sheet._worksheet_path))
                spans = {}
                for ref in structure.xpath('//*[local-name()="mergeCell"]/@ref'):
                    x0, y0, x1, y1 = range_boundaries(ref)
                    if x0 == x1 == 3:
                        spans[y0] = y1
                end = 0
                for n, (_caption, article, name, size, price) in enumerate(sheet.values, 1):
                    if n in spans:
                        end, anchor = spans[n], name
                    if n <= end:
                        name = name or anchor
                    if not name or price is None or article == "Артикул":
                        continue
                    expected += 1
                    observation = values[(sheet.title, n)]
                    original, stored_price = observation.original_payload, observation.listed_price
                    if observation.is_primary:
                        assert observation.source_group_path == " / ".join(original["_groups"])
                    assert (
                        observation.price_with_vat is None and observation.price_without_vat is None
                    )
                    if article:
                        variant = (
                            str(article).strip().casefold(),
                            str(size or "").strip().casefold(),
                        )
                        assert (
                            keys_by_variant.setdefault(variant, observation.source_item_key)
                            == observation.source_item_key
                        )
                    assert (original["technical_characteristics"] or "") == (
                        "" if size is None else str(size).strip()
                    )
                    assert original["name"] == str(name).strip()
                    assert (original["article"] or None) == (
                        str(article).strip() if article is not None else None
                    )
                    assert prices(original["listed_price"]) == prices(price)
                    amount, status = prices(price)
                    assert stored_price == (Decimal(amount) if status == "numeric" else None)
    finally:
        book.close()
    assert len(observed) == expected == job["progress"]["product_rows"]
    assert len(set(keys_by_variant.values())) == len(keys_by_variant)
    assert len({a for a, _ in keys_by_variant}) < len(keys_by_variant)
    repeated = await consume(
        container, ok(await upload(client, source["id"], source_file.read_bytes()), 202)["id"]
    )
    assert repeated["progress"]["unchanged_file"]
    async with container.engine.connect() as conn:
        metrics = (
            (
                await conn.execute(
                    select(
                        func.count(func.distinct(observations.c.source_item_key)).label(
                            "unique_keys"
                        ),
                        func.count(func.distinct(offers.c.product_id)).label("products"),
                        func.count(func.distinct(offers.c.id)).label("offers"),
                        func.count(observations.c.id).label("observations"),
                    )
                    .select_from(offers.join(observations, offers.c.id == observations.c.offer_id))
                    .where(offers.c.source_id == UUID(source["id"]))
                )
            )
            .mappings()
            .one()
        )
    assert (
        metrics["observations"] == expected and metrics["offers"] == job["progress"]["unique_items"]
    )
    assert metrics["products"] == len({row.product_id for row in observed})
    report = Path(".tmp/reports/stabilization-valtec.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(source_file.read_bytes()).hexdigest(),
                "rows": expected,
                "sheets": len({r.sheet_name for r in observed}),
                **metrics,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_supplier_form_creates_immutable_codes_and_manual_main(flow):
    client, _ = flow
    data = {
        "name": "Поставщик без кода",
        "inn": "0123456789",
        "kpp": "012345678",
        "website_url": "https://supplier.example",
    }
    concurrent = await asyncio.gather(
        client.post("/api/v1/suppliers", json=data),
        client.post("/api/v1/suppliers", json={"name": data["name"]}),
    )
    first, second = [ok(response, 201) for response in concurrent]
    assert first["slug"] != second["slug"]
    assert (first["inn"], first["kpp"]) == (data["inn"], data["kpp"])
    path = f"/api/v1/suppliers/{first['id']}"
    different = ok(await client.patch(path, json={"name": "Новое наименование"}))
    assert different["id"] == first["id"] and different["slug"] == first["slug"]
    assert (await client.post("/api/v1/suppliers", json=data)).status_code == 409
    main = ok(await client.get(path + "/sources"))
    assert len(main) == 1 and main[0]["code"] == "main" and main[0]["name"] == "Основной прайс"
    assert not main[0]["enabled"] and not main[0]["full_catalog"] and not main[0]["url"]
    extra = await asyncio.gather(*[client.post(path + "/sources", json={}) for _ in range(2)])
    assert len({main[0]["code"], *(ok(response, 201)["code"] for response in extra)}) == 3
    page = await client.get("/suppliers")
    assert (
        page.status_code == 200
        and 'name="slug"' not in page.text
        and 'name="code"' not in page.text
    )
    assert "Адрес прайс-листа на сайте" in page.text


@pytest.mark.asyncio
async def test_connected_supplier_preview_refresh_and_encrypted_credentials(
    flow, xlsx, monkeypatch
):
    client, container = flow
    username = "incoming-test-login"
    password = "Incoming-Test-Secret"
    auth_header = "Basic " + b64encode(f"{username}:{password}".encode()).decode("ascii")
    url = "https://supplier.example/private-price"
    content = xlsx(
        [["Код", "Название товара", "Стоимость единицы"], ["1", "Позиция подключения", 123]]
    )
    denied = False
    requests = []

    def respond(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        requests.append(request)
        if denied:
            return httpx.Response(403)
        supplied = request.headers.get("authorization")
        if supplied != auth_header:
            return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="sample"'})
        if request.headers.get("if-none-match") == '"supplier-price-v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=content, headers={"ETag": '"supplier-price-v1"'})

    monkeypatch.setattr(http, "public_ip", lambda *_: "93.184.216.34")
    monkeypatch.setattr(http.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(respond))
    settings = {
        "url": url,
        "auth_required": True,
        "auth_username": username,
        "auth_password": password,
    }
    bad_csrf = await client.post(
        "/api/v1/sources/check", json=settings, headers={"X-CSRF-Token": "invalid"}
    )
    assert bad_csrf.status_code == 403 and not requests
    invalid = await client.post(
        "/api/v1/sources/check", json={**settings, "auth_password": password * 40}
    )
    assert invalid.status_code == 422 and password not in invalid.text and not requests
    draft = ok(await client.post("/api/v1/sources/check", json=settings))
    assert draft["ok"] is True and draft["http_status"] == 200
    assert all("if-none-match" not in request.headers for request in requests)
    supplier = ok(
        await client.post(
            "/api/v1/suppliers", json={"name": "Поставщик подключения", "connection": settings}
        ),
        201,
    )
    supplier_url = f"/api/v1/suppliers/{supplier['id']}"
    first_list = await client.get(supplier_url + "/sources")
    source = ok(first_list)[0]
    identity = source["id"]
    stored = await container.catalog.get_source(UUID(identity))
    token = stored["auth_credentials_encrypted"]
    assert token and username not in token and password not in token
    assert (
        source["password_saved"]
        and source["connection_ok"]
        and source["connection_http_status"] == 200
    )
    assert source["last_checked_at"] is None and source["last_attempt_at"] is None
    view = await client.get("/suppliers")
    for response in (view, first_list):
        assert all(
            secret not in response.text
            for secret in (token, username, password, "auth_credentials_encrypted")
        )
    assert "Пароль сохранён" in view.text

    source_url = f"/api/v1/sources/{identity}"
    profile = {"columns": {"name": "Название товара"}, "commercial": {"currency": "RUB"}}
    configured = ok(await client.patch(source_url, json={"config": profile}))
    assert configured["config"]["columns"] == profile["columns"]
    assert configured["config"]["commercial"] == profile["commercial"]
    saved = ok(
        await client.patch(
            supplier_url,
            json={"name": "Переименован", "connection": {"url": url, "auth_required": True}},
        )
    )
    assert saved["slug"] == supplier["slug"]
    assert (await container.catalog.get_source(UUID(identity)))[
        "auth_credentials_encrypted"
    ] == token
    assert ok(await client.get(supplier_url + "/sources"))[0]["config"] == configured["config"]
    bad_draft = ok(
        await client.post(
            "/api/v1/sources/check",
            json={
                "source_id": identity,
                "auth_password": "wrong-password",
            },
        )
    )
    assert bad_draft["ok"] is False and bad_draft["http_status"] == 401
    assert (await container.catalog.get_source(UUID(identity)))["connection_ok"] is True

    pending = ok(await client.post(source_url + "/refresh"), 202)
    accepted = await consume(container, pending["id"])
    assert accepted["status"] == "succeeded" and accepted["progress"]["new_versions"] == 1
    next_job = ok(await client.post(source_url + "/refresh"), 202)
    repeat = await consume(container, next_job["id"])
    assert repeat["progress"]["not_modified"] is True
    before_failure = (await container.catalog.get_source(UUID(identity)))["last_checked_at"]
    denied = True
    failed = ok(await client.post("/api/v1/sources/check", json={"source_id": identity}))
    assert not failed["ok"] and failed["http_status"] == 403
    row = await container.catalog.get_source(UUID(identity))
    assert row["last_checked_at"] == before_failure and row["auth_credentials_encrypted"] == token
    assert row["enabled"] and row["connection_ok"] is False and "403" in row["connection_error"]
    from lxml import html

    settings_page = html.fromstring((await client.get("/suppliers")).content)
    assert settings_page.xpath(
        f"//*[@data-source-id='{identity}']/ancestor::form//button[@data-refresh-supplier and not(@disabled)]"
    )
    prices_page = html.fromstring((await client.get("/prices")).content)
    assert prices_page.xpath(f"//option[@value='{identity}' and @data-online='yes']")
    denied = False
    retry = await consume(container, ok(await client.post(source_url + "/refresh"), 202)["id"])
    assert retry["status"] == "succeeded" and retry["progress"]["not_modified"]
    restored = await container.catalog.get_source(UUID(identity))
    assert restored["connection_ok"] and restored["connection_http_status"] == 304
    assert (
        restored["connection_error"] is None
        and restored["connection_checked_at"] > row["connection_checked_at"]
    )
    assert retry["progress"]["price_list_id"] == accepted["progress"]["price_list_id"]
    assert retry["progress"]["price_date"] == accepted["progress"]["price_date"]
    assert retry["progress"]["new_versions"] == 0
    assert len(ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))) == 1
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.source_id == UUID(identity))
            )
            == 1
        )
        assert (
            await conn.scalar(select(sources.c.code).where(sources.c.id == UUID(identity)))
            == "main"
        )
    changed = ok(await client.patch(source_url, json={"auth_required": False}))
    assert not changed["password_saved"] and changed["connection_ok"] is None
    assert (await container.catalog.get_source(UUID(identity)))[
        "auth_credentials_encrypted"
    ] is None


@pytest.mark.asyncio
async def test_variant_identity_stable_after_reorder_price_change_and_repeat(flow, xlsx):
    client, container = flow
    _, source = await create_supplier(client)
    ident = source["id"]
    head = ["Артикул", "Наименование", "Размер/количество", "Цена за единицу"]
    rows = [
        ["VT.01", "Кран", "15 мм", 10],
        ["VT.01", "Кран", "20 мм", 20],
        [None, "Труба без артикула", "25 мм", 30],
    ]

    async def import_rows(records):
        job = await consume(
            container, ok(await upload(client, ident, xlsx([head, *records])), 202)["id"]
        )
        assert job["status"] == "succeeded", job["error"]
        async with container.engine.connect() as conn:
            ids = (
                await conn.execute(
                    select(
                        observations.c.original_payload["technical_characteristics"].astext,
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                    )
                    .join_from(observations, offers, observations.c.offer_id == offers.c.id)
                    .where(observations.c.price_list_id == UUID(job["progress"]["price_list_id"]))
                )
            ).all()
        return job["progress"], {
            variant: (key, offer, product) for variant, key, offer, product in ids
        }

    first, ids = await import_rows(rows)
    assert len({item[2] for item in ids.values()}) == 3
    rows[0][-1] = 11
    changed, reordered = await import_rows(list(reversed(rows)))
    assert reordered == ids and changed["new_products"] == changed["new_offers"] == 0
    assert changed["new_versions"] == 1 and changed["price_list_id"] != first["price_list_id"]
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.source_id == UUID(ident))
            )
            == 6
        )


@pytest.mark.asyncio
async def test_reprocess_current_xlsx_preserves_keys_prices_and_physical_files(flow, xlsx):
    client, container = flow
    supplier, source = await create_supplier(client)
    identity = source["id"]
    name = f"Номенклатура {identity}"

    async def configure(field, key="item_code"):
        return ok(
            await client.patch(
                f"/api/v1/sources/{identity}",
                json={
                    "name": source["name"],
                    "config": {
                        "key_field": key,
                        "columns": {"category_1": "Категория 1"},
                        "categories": {"mode": "columns", "columns": ["category_1"]},
                        "pricing": {"purchase_price_field": field},
                        "commercial": {"vat_mode": "included", "currency": "RUB"},
                    },
                },
            )
        )

    def book(group="Раздел А", retail=794, wholesale=575.2):
        return xlsx(
            [
                ["Код", "Артикул", "Номенклатура", "Категория 1", "Розничная цена", "Оптовая цена"],
                ["0001", "ABC1", name, group, retail, wholesale],
            ]
        )

    async def accept(payload):
        return await consume(container, ok(await upload(client, identity, payload), 202)["id"])

    await configure("wholesale_price")
    initial = book()
    first = await accept(initial)
    assert first["status"] == "succeeded", first["error"]
    second = await accept(initial)
    assert second["progress"]["unchanged_file"] is True
    await configure("retail_price")
    retail = await accept(initial)
    assert retail["status"] == "succeeded"
    await configure("wholesale_price")
    back = await accept(initial)
    assert back["status"] == "succeeded"
    assert (
        first["progress"]["import_profile_hash"]
        == back["progress"]["import_profile_hash"]
        != retail["progress"]["import_profile_hash"]
    )
    stored = ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))
    assert len(stored) == 3 and all(r["retained"] for r in stored)
    assert len(list((container.storage.root / "sources" / identity).glob("*.xlsx"))) == 1

    await configure("wholesale_price", "article")
    wrong = await accept(initial)
    assert wrong["status"] == "failed" and "ключ" in wrong["error"]
    assert (await container.import_store.previous(UUID(identity)))["id"] == UUID(stored[0]["id"])
    await configure("wholesale_price")
    changed_group = await accept(book(group="Раздел Б", retail=795))
    assert changed_group["status"] == "succeeded"
    assert changed_group["progress"]["new_versions"] == 1
    changed_price = await accept(book(group="Раздел Б", retail=795, wholesale=580))
    assert changed_price["status"] == "succeeded"
    assert changed_price["progress"]["new_versions"] == 1
    assert (await accept(initial))["status"] == "failed"
    stored = ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))
    assert [r["retained"] for r in stored] == [True, True, False, False, False]
    assert len(list((container.storage.root / "sources" / identity).glob("*.xlsx"))) == 2
    suppliers = await container.catalog.supplier_list(supplier["name"])
    assert len(next(r for r in suppliers if r["id"] == UUID(supplier["id"]))["files"]) == 2

    async with container.engine.connect() as conn:
        offer = (
            await conn.execute(select(offers).where(offers.c.source_id == UUID(identity)))
        ).one()
        assert offer.source_item_key == "0001" and offer.source_group_path == "Раздел Б"
        values = (
            await conn.execute(
                select(
                    versions.c.price_with_vat, versions.c.retail_price, versions.c.wholesale_price
                )
                .where(versions.c.offer_id == offer.id)
                .order_by(versions.c.created_at, versions.c.id)
            )
        ).all()
        wholesale = Decimal("575.2")
        assert values == [
            (wholesale, 794, wholesale),
            (794, 794, wholesale),
            (wholesale, 794, wholesale),
            (wholesale, 795, wholesale),
            (580, 795, 580),
        ]
        payloads = (
            (
                await conn.execute(
                    select(observations.c.original_payload)
                    .join(price_lists, price_lists.c.id == observations.c.price_list_id)
                    .where(observations.c.offer_id == offer.id)
                    .order_by(price_lists.c.accepted_at)
                )
            )
            .scalars()
            .all()
        )
        assert len(payloads) == 5
        assert [row["_groups"] for row in payloads] == [["Раздел А"]] * 3 + [["Раздел Б"]] * 2
        assert payloads[0]["retail_price"] == "794" and payloads[0]["wholesale_price"] == "575.2"


@pytest.mark.parametrize("retained", [True, False])
@pytest.mark.asyncio
async def test_http_304_reuses_verified_xlsx_or_fetches_again(flow, xlsx, monkeypatch, retained):
    client, container = flow
    _, source = await create_supplier(client)
    identity = source["id"]
    url = "https://supplier.example/price.xlsx"
    payload = xlsx(
        [
            ["Код", "Номенклатура", "Розничная цена", "Оптовая цена"],
            ["001", f"Товар {identity}", 100, 80],
        ]
    )
    calls = []

    def download(source, target, conditional):
        calls.append(conditional)
        if conditional:
            assert conditional.etag == '"test-etag"'
            return SourceDownload(url, '"test-etag"', not_modified=True)
        target.write_bytes(payload)
        return SourceDownload(url, '"test-etag"')

    monkeypatch.setattr(container.downloader, "download", download)

    async def update(field):
        ok(
            await client.patch(
                f"/api/v1/sources/{identity}",
                json={
                    "name": source["name"],
                    "url": url,
                    "enabled": True,
                    "config": {"pricing": {"purchase_price_field": field}},
                },
            )
        )
        return await consume(
            container, ok(await client.post(f"/api/v1/sources/{identity}/refresh"), 202)["id"]
        )

    first = await update("wholesale_price")
    assert first["status"] == "succeeded"
    prev = await container.import_store.previous(UUID(identity))
    if not retained:
        container.storage.path(prev["path"]).unlink()
    second = await update("retail_price")
    assert second["status"] == "succeeded" and second["progress"]["new_versions"] == 1
    assert len(calls) == (2 if retained else 3)
    if not retained:
        assert calls[2] is None
    third = await update("retail_price")
    assert third["progress"]["not_modified"] is True and third["progress"]["new_versions"] == 0


@pytest.mark.asyncio
async def test_legacy_snapshot_reprocessed_once_and_stale_source_revision_rejected(flow, xlsx):
    client, container = flow
    _, source = await create_supplier(client)
    identity = source["id"]
    payload = xlsx([["Код", "Товар", "Цена"], ["1", f"Товар {identity}", 100]])

    async def queue(data):
        return ok(await upload(client, identity, data), 202)["id"]

    first = await consume(container, await queue(payload))
    assert first["status"] == "succeeded", first["error"]
    assert await container.jobs.claim(first["id"]) is None
    previous = await container.import_store.previous(UUID(identity))
    legacy = dict(previous["summary"])
    for field in ("import_profile_hash", "key_profile_hash", "source_revision"):
        legacy.pop(field)
    async with container.engine.begin() as conn:
        await conn.execute(
            update(price_lists).where(price_lists.c.id == previous["id"]).values(summary=legacy)
        )
    adopted = await consume(container, await queue(payload))
    assert adopted["status"] == "succeeded" and adopted["progress"]["new_versions"] == 0
    assert adopted["progress"]["import_profile_hash"] == first["progress"]["import_profile_hash"]
    assert (await consume(container, await queue(payload)))["progress"]["unchanged_file"] is True

    newer = xlsx([["Код", "Товар", "Цена"], ["1", f"Товар {identity}", 105]])
    job, old_source = await container.jobs.claim(UUID(await queue(newer)))
    ok(
        await client.patch(
            f"/api/v1/sources/{identity}", json={"name": source["name"], "full_catalog": False}
        )
    )
    with pytest.raises(Conflict, match="изменились во время импорта") as error:
        await container.import_price.execute(job, old_source, container.jobs.progress)
    await container.import_store.finish(job, error=str(error.value))
    assert await container.jobs.claim(job["id"]) is None
    current = await container.import_store.previous(UUID(identity))
    assert str(current["id"]) == adopted["progress"]["price_list_id"]
    assert len(ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))) == 2


@pytest.mark.skipif(
    not VALTEC_BOOK.is_file(), reason="Локальный коммерческий XLSX VALTEC отсутствует"
)
@pytest.mark.asyncio
async def test_valtec_roundtrip_in_postgres(flow):
    client, container = flow
    supplier, source = await create_supplier(client, name="Веста Регионы")
    identity = source["id"]
    ok(
        await client.patch(
            f"/api/v1/sources/{identity}",
            json={
                "name": "Прайс-лист VALTEC",
                "config": json.loads(VALTEC_PROFILE.read_text(encoding="utf-8")),
            },
        )
    )
    active = select(func.count()).select_from(products).where(products.c.archived_at.is_(None))
    async with container.engine.connect() as conn:
        before = await conn.scalar(active)
    data = VALTEC_BOOK.read_bytes()
    result = await consume(container, ok(await upload(client, identity, data), 202)["id"])
    assert result["status"] == "succeeded", result["error"]
    progress = result["progress"]
    assert progress["new_offers"] == progress["new_versions"] == 3446
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(active)
            == before + progress["new_products"] - progress["merged_products"]
        )
    assert progress["categorized_rows"] == 3446
    repeat = await consume(container, ok(await upload(client, identity, data), 202)["id"])
    assert repeat["progress"]["unchanged_file"] is True
    assert all(
        repeat["progress"][key] == 0 for key in ("new_products", "new_offers", "new_versions")
    )
    async with container.engine.connect() as conn:
        snapshot = offers.join(versions, versions.c.id == offers.c.current_version_id).join(
            observations, observations.c.offer_id == offers.c.id
        )
        scope = offers.c.source_id == UUID(identity)
        verified = (
            await conn.execute(
                select(
                    func.count(),
                    func.count(func.distinct(offers.c.product_id)),
                    func.count(offers.c.source_group_path),
                    func.count(observations.c.original_payload["retail_price"].astext),
                    func.count(observations.c.original_payload["wholesale_price"].astext),
                    func.count(versions.c.price_with_vat),
                )
                .select_from(snapshot)
                .where(scope)
            )
        ).one()
        assert tuple(verified) == (3446,) * 6
        sample = (
            await conn.execute(
                select(
                    offers.c.source_group_path,
                    offers.c.supplier_article,
                    offers.c.mpn_raw,
                    observations.c.original_payload,
                    versions.c.price_with_vat,
                    versions.c.vat_rate,
                )
                .select_from(snapshot)
                .where(scope, offers.c.source_item_key == "AAM051004")
            )
        ).one()
        assert sample.supplier_article == "VT.051.N.04" and sample.mpn_raw is None
        assert sample.original_payload["_groups"] == sample.source_group_path.split(" / ")
        assert sample.original_payload["_group_codes"] == ["A00000000", "AA0000001", "AA0000003"]
        assert sample.original_payload["retail_price"] == "794"
        assert sample.price_with_vat == Decimal("575.2") and sample.vat_rate is None
    sources = ok(await client.get(f"/api/v1/suppliers/{supplier['id']}/sources"))
    assert [row["id"] for row in sources] == [identity]
    assert len(ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))) == 1
    report = Path(".tmp/reports/valtec_postgres.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(progress, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_upload_changes_retention_and_recovery(flow, xlsx):
    client, container = flow
    supplier, source = await create_supplier(client)
    identity = source["id"]

    def book(day, value, keep=True):
        rows = [[f"Прайс {day}.12.2026"], ["Код товара", "Наименование", "Цена с НДС", "Ед. изм."]]
        rows += [
            [f"{j:03}", f"Товар-{identity[:6]}-{j}", value if j == 1 else j, "шт."]
            for j in range(1, 11)
        ]
        return xlsx(rows if keep else rows[:-1])

    initial = book("01", 100)
    row = ok(await upload(client, identity, initial, key="initial"), 202)
    assert ok(await upload(client, identity, initial, key="initial"), 202)["id"] == row["id"]
    assert (await upload(client, identity, book("01", 99), key="initial")).status_code == 409
    assert (await upload(client, identity, initial)).status_code == 409

    old_job, _ = await container.jobs.claim(UUID(row["id"]))
    async with container.engine.begin() as conn:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == old_job["id"])
            .values(
                lease_until=func.now() - timedelta(seconds=1),
            )
        )
    await container.jobs.recover()
    assert (await container.jobs.get(old_job["id"]))["status"] == "queued"

    first = await consume(container, row["id"])
    assert first["progress"]["new_products"] == 10
    result = ok(await client.get("/api/v1/products", params={"q": f"Товар-{identity[:6]}-1"}))
    record = next(i for i in result["items"] if i["name"].endswith("-1"))
    product = record["id"]
    original = ok(await client.get(f"/api/v1/products/{product}/offers"))[0]
    await consume(
        container, ok(await upload(client, identity, book("02", 120, keep=False)), 202)["id"]
    )
    third = book("03", 120)
    await consume(container, ok(await upload(client, identity, third), 202)["id"])
    current = ok(await client.get(f"/api/v1/products/{product}/offers"))[0]
    assert current["id"] == original["id"]
    history = ok(await client.get(f"/api/v1/offers/{current['id']}/history"))
    assert [Decimal(str(price["price_with_vat"])) for price in history] == [120, 100]
    accepted = ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))
    assert [r["retained"] for r in accepted] == [True, True, False]
    assert [r["is_current"] for r in accepted] == [True, False, False]
    assert (await client.get(f"/api/v1/price-lists/{accepted[-1]['id']}/file")).status_code == 404
    assert (await client.get(f"/api/v1/price-lists/{accepted[0]['id']}/file")).content == third

    duplicate = await consume(container, ok(await upload(client, identity, third), 202)["id"])
    assert duplicate["progress"]["unchanged_file"] is True
    assert duplicate["progress"]["new_versions"] == 0
    failed = await consume(
        container,
        ok(
            await upload(
                client,
                identity,
                xlsx(
                    [
                        ["Код товара", "Наименование", "Цена с НДС"],
                        ["001", "Кран", 42],
                        ["001", "Кран", 47],
                    ]
                ),
            ),
            202,
        )["id"],
    )
    assert failed["status"] == "failed"
    assert (await consume(container, ok(await upload(client, identity, initial), 202)["id"]))[
        "status"
    ] == "failed"
    check = ok(await client.get("/api/v1/price-lists", params={"source_id": identity}))
    assert [r["id"] for r in check] == [r["id"] for r in accepted]
    async with container.engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(observations)
            .where(
                observations.c.source_id == UUID(identity),
            )
        )
        assert count == 29
        restored = await conn.scalar(
            select(offers.c.is_available_in_source).where(
                offers.c.source_id == UUID(identity),
                offers.c.source_item_key == "010",
            )
        )
        assert restored is True

    for path in ("/", "/suppliers", "/prices", "/agreements", "/settings", "/journal"):
        assert (await client.get(path)).status_code == 200
    page = await client.get("/", params={"q": "товар", "supplier": "", "source": "", "maker": ""})
    assert page.status_code == 200
    assert supplier["name"] in (await client.get("/suppliers")).text


@pytest.mark.asyncio
async def test_procurement_from_catalog_to_onec_round_trip(flow, xlsx):
    client, container = flow
    supplier_ids = []
    mpn = uuid4().hex[:12]
    for label, pack, price in (("Завод A", 100, 1000), ("Склад B", 20, 240)):
        supplier, source = await create_supplier(
            client,
            label,
            {
                "currency": "RUB",
                "vat_mode": "included",
                "vat_rate": "20",
                "price_quantity": str(pack),
                "pack_quantity": str(pack),
                "price_unit": "упак.",
                "discount_included": False,
                "payment_terms": "Предоплата",
                "delivery_terms": "Самовывоз",
            },
        )
        supplier_ids.append(supplier["id"])
        payload = xlsx(
            [
                [
                    "Код товара",
                    "Наименование",
                    "Артикул производителя",
                    "Производитель",
                    "Ед. изм.",
                    "Цена",
                ],
                ["001", "Пилотный насос", mpn, "Завод", "шт.", price],
            ]
        )
        ident = ok(await upload(client, source["id"], payload), 202)["id"]
        assert (await consume(container, ident))["status"] == "succeeded"

    result = ok(await client.get("/api/v1/products", params={"q": mpn}))["items"]
    assert len(result) == 1
    assert result[0]["supplier_count"] == 2
    product = result[0]["id"]
    offers_data = ok(await client.get(f"/api/v1/products/{product}/offers"))
    supplier_offers = {offer["supplier_id"]: offer for offer in offers_data}

    good_onec, internal_mapper, orgid = (str(uuid4()) for _ in range(3))
    ok(
        await client.post(
            "/api/v1/product-mappings",
            json={
                "product_id": product,
                "onec_guid": good_onec,
                "mapper_catalog_guid": internal_mapper,
                "evidence": "Контрольная фикстура",
            },
        ),
        201,
    )
    agreement = {
        "supplier_id": supplier_ids[0],
        "name": "Договорное условие",
        "rules": [{"discount_type": "percentage", "discount_value": "15", "whole_supplier": True}],
    }
    agreement_id = ok(await client.post("/api/v1/agreements", json=agreement), 201)["id"]
    assert (
        ok(await client.patch(f"/api/v1/agreements/{agreement_id}", json=agreement))["revision"]
        == 2
    )
    assert "Действует" in (await client.get("/agreements")).text

    request = {
        "external_need_id": f"need-{uuid4()}",
        "external_revision": "1",
        "organization_guid": orgid,
        "items": [
            {
                "external_line_id": "1",
                "name": "Пилотный насос",
                "onec_guid": good_onec,
                "quantity": "150",
                "already_ordered_quantity": "30",
                "unit": "шт.",
            }
        ],
    }
    session = ok(await client.post("/api/v1/procurements", json=request), 201)
    ident = session["id"]
    assert ok(await client.post("/api/v1/procurements", json=request), 201)["id"] == ident
    assert (
        await client.post("/api/v1/procurements", json={**request, "project_code": "new"})
    ).status_code == 409
    matched = ok(await client.post(f"/api/v1/procurements/{ident}/match"))
    candidates = {row["supplier_id"]: row for row in matched["items"][0]["candidates"]}
    assert set(candidates) == set(supplier_ids)
    assert {row["match_status"] for row in candidates.values()} == {"exact"}
    allocation = {
        "revision": matched["revision"],
        "items": [
            {"candidate_id": candidates[supplier_ids[0]]["id"], "quantity": "100"},
            {"candidate_id": candidates[supplier_ids[1]]["id"], "quantity": "20"},
        ],
    }
    bad_allocation = {
        **allocation,
        "items": [allocation["items"][0], {**allocation["items"][1], "quantity": "21"}],
    }
    assert (
        await client.put(f"/api/v1/procurements/{ident}/allocations", json=bad_allocation)
    ).status_code == 409
    revision = ok(await client.put(f"/api/v1/procurements/{ident}/allocations", json=allocation))[
        "revision"
    ]
    preview = ok(
        await client.post(
            f"/api/v1/procurements/{ident}/preview",
            json={
                "revision": revision,
                "delivery": dict.fromkeys(supplier_ids, "0"),
            },
        )
    )
    by_supplier = {p["supplier_id"]: p for p in preview["plans"]}
    assert [Decimal(by_supplier[supplier]["goods_total"]) for supplier in supplier_ids] == [
        Decimal(850),
        Decimal(240),
    ]
    assert all(p["lines"][0]["onec_guid"] == good_onec for p in preview["plans"])
    confirm = {"revision": revision, "preview_hash": preview["hash"]}
    first_confirmation = ok(
        await client.post(f"/api/v1/procurements/{ident}/confirm", json=confirm)
    )
    repeat = ok(await client.post(f"/api/v1/procurements/{ident}/confirm", json=confirm))
    assert repeat == first_confirmation
    plans = ok(await client.get(f"/api/v1/procurements/{ident}/order-plans"))["plans"]
    assert len(plans) == 2
    for plan in plans:
        line = plan["lines"][0]
        response = {
            "idempotency_key": plan["idempotency_key"],
            "external_order_guid": str(uuid4()),
            "lines": {line["id"]: "line-1"},
        }
        acknowledge_url = f"/api/v1/order-plans/{plan['id']}/acknowledge"
        assert ok(await client.post(acknowledge_url, json=response))["status"] == "acknowledged"
        assert ok(await client.post(acknowledge_url, json=response))["status"] == "acknowledged"
        assert (
            await client.post(
                acknowledge_url, json={**response, "external_order_guid": str(uuid4())}
            )
        ).status_code == 409

    price_review = {
        "external_order_guid": str(uuid4()),
        "supplier_id": supplier_ids[0],
        "organization_guid": orgid,
        "lines": [
            {
                "external_line_id": "1",
                "offer_id": supplier_offers[supplier_ids[1]]["id"],
                "old_price": "1000",
                "price_basis": "price_with_vat",
                "price_unit": "упак.",
                "price_quantity": "100",
                "currency": "RUB",
                "payment_terms": "Предоплата",
                "delivery_terms": "Самовывоз",
            }
        ],
    }
    assert (await client.post("/api/v1/orders/price-review", json=price_review)).status_code == 409
    price_review["lines"][0]["offer_id"] = supplier_offers[supplier_ids[0]]["id"]
    review = ok(await client.post("/api/v1/orders/price-review", json=price_review))
    assert (
        ok(
            await client.post(
                f"/api/v1/orders/price-review/{review['id']}/confirm",
                json={
                    "hash": review["hash"],
                },
            )
        )["status"]
        == "confirmed"
    )

    offer = supplier_offers[supplier_ids[1]]
    data = {
        "items": [
            {
                "external_id": "confirmed-purchase-" + uuid4().hex,
                "supplier_id": supplier_ids[1],
                "offer_id": offer["id"],
                "onec_guid": good_onec,
                "purchased_at": "2026-12-04T10:01:02Z",
                "price_with_vat": "230",
                "price_unit": "упак.",
                "price_quantity": "20",
                "currency": "RUB",
                "organization_guid": orgid,
            }
        ]
    }
    purchases = "/api/v1/purchase-history/import"
    headers = {"Idempotency-Key": uuid4().hex}
    assert ok(await client.post(purchases, json=data, headers=headers))["saved"] == 1
    assert ok(await client.post(purchases, json=data, headers=headers))["duplicate"] is True
    async with container.engine.connect() as conn:
        latest = await conn.scalar(
            select(offers.c.current_version_id).where(offers.c.id == UUID(offer["id"]))
        )
        assert str(latest) == offer["current_version_id"]
        historical_value = await conn.scalar(
            select(versions.c.price_with_vat).where(
                versions.c.offer_id == UUID(offer["id"]),
                versions.c.source_type == "purchase_history",
            )
        )
        assert historical_value == 230


@pytest.mark.asyncio
async def test_consolidation_lock_alias_dependencies_and_rollback(flow, xlsx, monkeypatch):
    """Два одновременных импорта и перенос старой карточки с действующими ссылками."""
    client, container = flow
    await container.identity.run(apply=True)
    code = "Q-" + uuid4().hex[:12]
    book = xlsx(
        [
            ["Код", "Наименование", "Артикул производителя", "Производитель", "Цена"],
            ["001", "Насос циркуляционный", code, "Тестовый завод", 1026],
        ]
    )
    pairs = [await create_supplier(client, name=label) for label in ("Производство", "Опт")]
    tasks = [ok(await upload(client, source["id"], book), 202)["id"] for _, source in pairs]
    results = await asyncio.gather(*(consume(container, task) for task in tasks))
    assert all(r["status"] == "succeeded" for r in results)
    assert sum(r["progress"]["new_products"] for r in results) == 1
    listing = ok(await client.get("/api/v1/products", params={"q": code}))["items"]
    assert len(listing) == 1 and listing[0]["supplier_count"] == 2
    original = UUID(listing[0]["id"])
    api = f"/api/v1/products/{original}/offers"
    independent = ok(await client.get(api))
    assert len(independent) == 2
    second = next(o for o in independent if o["supplier_id"] == pairs[1][0]["id"])
    spare, older_alias = uuid4(), uuid4()
    session, item, candidate, allocation, order, guid, other = (uuid4() for _ in range(7))
    frozen = {"product": str(spare), "price": "1026.00"}
    # В отдельной тестовой базе воспроизводим две ещё не объединённые старые карточки.
    async with container.engine.begin() as conn:
        base = (
            (await conn.execute(select(products).where(products.c.id == original))).mappings().one()
        )
        await conn.execute(
            insert(products).values(
                id=spare,
                identity_key="legacy:" + spare.hex,
                name=base["name"],
                mpn=base["mpn"],
                normalized_mpn=base["normalized_mpn"],
                manufacturer_id=base["manufacturer_id"],
                attributes=base["attributes"],
            )
        )
        await conn.execute(
            insert(products).values(
                id=older_alias,
                identity_key="legacy:" + older_alias.hex,
                name=base["name"],
                archived_at=func.now(),
                attributes={"merged_into": str(spare)},
            )
        )
        await conn.execute(
            update(offers).where(offers.c.id == UUID(second["id"])).values(product_id=spare)
        )
        for pid, target in [(original, guid), (spare, other)]:
            await conn.execute(
                insert(mappings).values(
                    id=uuid4(),
                    product_id=pid,
                    onec_guid=target,
                    mapping_method="manual",
                    confirmed_by="test",
                    evidence={"code": code},
                )
            )
        await conn.execute(
            insert(sessions).values(
                id=session,
                external_need_id=session.hex,
                external_revision="1",
                comparison_currency="RUB",
                tax_comparison_mode="gross",
                status="previewed",
                revision=3,
                initiated_by="test",
                preview={"old": True},
                request_hash="f" * 64,
            )
        )
        await conn.execute(
            insert(items).values(
                id=item,
                session_id=session,
                external_line_id="1",
                original_name="Насос",
                required_quantity=1,
                already_ordered_quantity=0,
                original_payload={},
            )
        )
        version = UUID(second["current_version_id"])
        await conn.execute(
            insert(candidates).values(
                id=candidate,
                item_id=item,
                product_id=spare,
                offer_version_id=version,
                match_method="manual",
                match_status="exact",
                evidence={},
            )
        )
        await conn.execute(
            insert(allocations).values(
                id=allocation,
                item_id=item,
                candidate_id=candidate,
                offer_version_id=version,
                allocated_quantity=1,
                excess_confirmed=False,
                calculation_snapshot={"old": True},
            )
        )
        await conn.execute(
            insert(plans).values(
                id=order,
                session_id=session,
                supplier_id=UUID(second["supplier_id"]),
                calculation_revision=1,
                grouping_key="prior",
                idempotency_key=order.hex,
                status="confirmed",
                snapshot=frozen,
            )
        )
    rule = {
        "discount_type": "percentage",
        "discount_value": "5",
        "scopes": [{"product_id": str(spare)}],
    }
    ok(
        await client.post(
            "/api/v1/agreements",
            json={
                "supplier_id": second["supplier_id"],
                "name": "Тест сохранности",
                "rules": [rule],
            },
        ),
        201,
    )
    rejected = await container.identity.run(apply=False)
    assert rejected["refusals"]["onec_conflict"] >= 1
    async with container.engine.begin() as conn:
        await conn.execute(
            update(mappings).where(mappings.c.product_id == spare).values(onec_guid=guid)
        )
    diagnostic = await container.identity.run(apply=False)
    assert diagnostic["before"] == diagnostic["after"] and diagnostic["merged"] >= 1

    async def fail_after_transfer(conn, plan, actor):
        await transfer(conn, plan, actor)
        raise RuntimeError("Контрольный откат")

    transfer = container.identity.transfer
    with monkeypatch.context() as patch:
        patch.setattr(container.identity, "transfer", fail_after_transfer)
        with pytest.raises(RuntimeError, match="Контрольный откат"):
            await container.identity.run(apply=True)
    assert (await container.catalog.product(spare))["id"] == spare
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(select(sessions.c.status).where(sessions.c.id == session))
            == "previewed"
        )
    applied = await container.identity.run(apply=True)
    assert applied["before"] == diagnostic["before"]
    assert (
        applied["before"]["current_prices_checksum"] == applied["after"]["current_prices_checksum"]
    )
    for pid in (original, spare, older_alias):
        assert (await container.catalog.product(pid))["id"] == original
        assert sorted(
            o["id"] for o in ok(await client.get(f"/api/v1/products/{pid}/offers"))
        ) == sorted(o["id"] for o in independent)
    async with container.engine.connect() as conn:
        assert await conn.scalar(select(scopes.c.id).where(scopes.c.product_id == original))
        assert (
            await conn.scalar(
                select(func.count()).select_from(mappings).where(mappings.c.product_id == original)
            )
            == 2
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(mappings)
                .where(mappings.c.product_id == original, mappings.c.revoked_at.is_(None))
            )
            == 1
        )
        assert (
            await conn.scalar(select(candidates.c.product_id).where(candidates.c.id == candidate))
            == original
        )
        state = (
            await conn.execute(
                select(sessions.c.status, sessions.c.preview, sessions.c.revision).where(
                    sessions.c.id == session
                )
            )
        ).one()
        assert tuple(state) == ("draft", None, 4)
        assert (
            await conn.scalar(
                select(allocations.c.calculation_snapshot).where(allocations.c.id == allocation)
            )
            is None
        )
        assert await conn.scalar(select(plans.c.snapshot).where(plans.c.id == order)) == frozen
        assert await conn.scalar(
            select(products.c.attributes["merged_into"].astext).where(products.c.id == older_alias)
        ) == str(original)
    repeated = await container.identity.run(apply=True)
    assert repeated["merged"] == repeated["created"] == repeated["enriched"] == 0
    assert repeated["before"] == repeated["after"] == applied["after"]


@pytest.mark.asyncio
async def test_incremental_import_splits_ambiguous_variant(flow, xlsx):
    """Позднее появление второго размера оставляет предложение без размера отдельным."""
    client, container = flow
    code = "V-" + uuid4().hex[:12]
    source_ids = []
    for size in ("DN15", None, "DN20"):
        _, source = await create_supplier(client)
        source_ids.append(source["id"])
        book = xlsx(
            [
                [
                    "Код товара",
                    "Наименование",
                    "Артикул",
                    "Бренд",
                    "Технические характеристики",
                    "Цена",
                ],
                ["0001", "Запорный клапан", code, "Марка", size, 200],
            ]
        )
        result = await consume(container, ok(await upload(client, source["id"], book), 202)["id"])
        assert result["status"] == "succeeded", result["error"]
        found = ok(await client.get("/api/v1/products", params={"q": code}))["items"]
        assert len(found) == (1 if len(source_ids) < 3 else 3)
    assert sum(p["supplier_count"] for p in found) == 3


@pytest.mark.asyncio
async def test_vi_offer_fields_versions_and_safe_links(flow, xlsx):
    """Проверяет типы наличия, срок, обновление цены, ссылку и неизменный UUID."""
    client, c = flow
    _, source = await create_supplier(client, name="Остатки и сроки")
    base = {
        "columns": {
            "item_code": "Код для заказа",
            "available_quantity": "В наличии",
            "lead_time_days": "Срок поставки, дни",
            "info_url": "Посмотреть на сайте",
        },
        "key_field": "item_code",
        "commercial": {"currency": "RUB", "vat_mode": "unknown"},
    }
    ok(await client.patch("/api/v1/sources/" + source["id"], json={"config": base}))
    head = [
        "Код для заказа",
        "Наименование товара",
        "Продажная цена",
        "В наличии",
        "Срок поставки, дни",
        "Посмотреть на сайте",
    ]
    seen = None
    for stock, days, price, link in [
        (4, 1, 725, "https://shop.example/product/001"),
        ("> 10", 2, 725, "https://shop.example/product/001"),
        ("Под заказ", "Уточнить у менеджера", 780, "javascript:alert(0)"),
    ]:
        data = xlsx([head, ["001", "Испытательный ключ", price, stock, days, link]])
        job = ok(await upload(client, source["id"], data), 202)
        result = await consume(c, job["id"])
        assert result["status"] == "succeeded", result["error"]
        product = ok(
            await client.get("/api/v1/products", params={"source": source["id"], "q": "001"})
        )["items"][0]
        offer = ok(await client.get("/api/v1/products/" + product["id"] + "/offers"))[0]
        assert seen is None or seen == (product["id"], offer["id"])
        seen = (product["id"], offer["id"])
        assert offer["raw_item_code"] == "001" and offer["raw_available_quantity"] == str(stock)
        assert offer["terms_lead_time_days"] == (days if isinstance(days, int) else None)
        assert offer["product_url"] == (link if link.startswith("https:") else None)
        assert Decimal(offer["terms_listed_price"]) == price
        detail = (await client.get("/", params={"product": product["id"]})).text
        assert "Код для заказа" in detail and "javascript:alert(0)" not in detail
        assert ("Более 10" in detail) if stock == "> 10" else str(stock) in detail
    history = ok(await client.get("/api/v1/offers/" + seen[1] + "/history"))
    assert len(history) == 3


@pytest.mark.asyncio
async def test_whole_card_under_supplier_and_source_filters(flow, xlsx, monkeypatch):
    """Фильтр отбирает карточки, но все их действующие поставщики участвуют в счётчике и ценах."""
    client, container = flow
    from app.infrastructure.database.catalog import Catalog

    other_process = Catalog(container.engine, 60, 300, container.settings.supplier_timezone)
    old_totals = await other_process.totals()
    await other_process.supplier_choices()
    code = "FX-" + uuid4().hex[:12]
    pairs = []
    for n in range(1, 4):
        book = xlsx(
            [
                ["Код", "Наименование", "Артикул", "Бренд", "Цена", "Посмотреть на сайте"],
                [
                    f"vendor-{n}-{code}",
                    "Испытательный вентиль",
                    code,
                    "Тестовый бренд",
                    95,
                    "https://shop.example/item/1",
                ],
            ]
        )
        supplier, source = await create_supplier(client, name="Контроль фильтров " + str(n))
        pairs.append((supplier["id"], source["id"]))
        job = ok(await upload(client, source["id"], book), 202)
        assert (await consume(container, job["id"]))["status"] == "succeeded"
        assert (await other_process.totals())["offers"] == old_totals["offers"] + n
        assert any(str(s["id"]) == supplier["id"] for s in await other_process.supplier_choices())
        for flt in ({}, {"supplier": supplier["id"]}, {"source": pairs[0][1]}):
            page = ok(await client.get("/api/v1/products", params={"q": code, **flt}))
            assert len(page["items"]) == 1
            card = page["items"][0]
            assert card["supplier_count"] == n and card["articles"] == [code]
            assert card["price_from"] is None and len(card["display_prices"]) == n
    cross_search = ok(
        await client.get(
            "/api/v1/products", params={"q": "vendor-1-" + code, "supplier": pairs[-1][0]}
        )
    )
    assert [p["id"] for p in cross_search["items"]] == [card["id"]]
    api = "/api/v1/products/" + card["id"] + "/offers"

    async def unexpected(*args, **kwargs):
        pytest.fail("Открытие ссылки из Excel повторно читает каталог")

    with monkeypatch.context() as patch:
        for method in (
            "search",
            "totals",
            "makers",
            "supplier_choices",
            "source_choices",
            "history",
        ):
            patch.setattr(container.catalog, method, unexpected)
        direct = await client.get("/", params={"product": card["id"]})
        assert direct.status_code == 200 and f'data-product-id="{card["id"]}"' in direct.text
    before = ok(await client.get(api))
    retry = ok(await upload(client, source["id"], book), 202)
    assert (await consume(container, retry["id"]))["progress"]["unchanged_file"]
    assert {o["id"] for o in before} == {o["id"] for o in ok(await client.get(api))}
    read_product = container.catalog._product

    async def change_during_read(connection, ident):
        product_row = await read_product(connection, ident)
        async with container.engine.begin() as conn:
            await conn.execute(
                update(offers)
                .where(offers.c.id == UUID(before[0]["id"]))
                .values(is_available_in_source=False)
            )
        return product_row

    with monkeypatch.context() as patch:
        patch.setattr(container.catalog, "_product", change_during_read)
        view = await container.catalog.search(
            code, None, None, None, 1, 50, selected_product=UUID(card["id"])
        )
    assert (
        view["items"][0]["supplier_count"]
        == sum(o["is_available_in_source"] for o in view["selection"]["selected"])
        == 3
    )
    page = ok(
        await client.get(
            "/api/v1/products", params={"q": code, "supplier": before[1]["supplier_id"]}
        )
    )
    assert page["items"][0]["supplier_count"] == 2
    assert (
        len({o["supplier_id"] for o in ok(await client.get(api)) if o["is_available_in_source"]})
        == 2
    )
    assert (
        ok(
            await client.get(
                "/api/v1/products", params={"q": code, "supplier": before[0]["supplier_id"]}
            )
        )["total"]
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("PPC_TEST_GRID_URL"), reason="Нужен Chromium проекта")
async def test_catalog_row_navigation_in_chromium(flow, xlsx):
    """Проверяет реальные HTML и JS, включая закрытие при задержанном ответе сервера."""
    from urllib.parse import urlsplit

    from playwright.sync_api import expect

    from app.infrastructure.sources.browser import BrowserPublication

    client, container = flow
    code = "UI-" + uuid4().hex[:9]
    supplier, source = await create_supplier(client)
    name = "Проверочный " + "длинныйартикул" * 15
    _, second = await create_supplier(client, name="Второй поставщик интерфейса")
    for current, link in ((source, None), (second, "https://shop.example/items/2")):
        data = xlsx(
            [
                ["Код", "Наименование", "Артикул", "Бренд", "Цена", "Посмотреть на сайте"],
                ["A", name, code, "Тестовый бренд", 50, link],
            ]
        )
        job = ok(await upload(client, current["id"], data), 202)
        assert (await consume(container, job["id"]))["status"] == "succeeded"

    async def set_available(value):
        async with container.engine.begin() as db:
            await db.execute(
                update(offers)
                .where(offers.c.source_id == UUID(second["id"]))
                .values(is_available_in_source=value)
            )

    await set_available(False)
    url = "http://catalog.test/?q=" + code + "&supplier=" + supplier["id"] + "&p=1"
    loop = asyncio.get_running_loop()

    def run_browser():
        calls = []
        waiting = []
        hold = False

        def serve(route):
            parts = urlsplit(route.request.url)
            assert parts.hostname == "catalog.test"
            calls.append(parts.path)
            if hold and parts.path.endswith("/drawer"):
                waiting.append(route)
                return
            resp = asyncio.run_coroutine_threadsafe(
                client.get(parts.path, params=parts.query), loop
            ).result(15)
            route.fulfill(
                status=resp.status_code,
                headers={
                    k: v
                    for k, v in resp.headers.items()
                    if k in {"content-type", "content-security-policy", "cache-control", "etag"}
                },
                body=resp.content,
            )

        with BrowserPublication(os.environ["PPC_TEST_GRID_URL"]).browser(30) as browser:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.route("**/*", serve)
            page.goto(url)
            page.evaluate("document.body.style.minHeight='200vh';window.scrollTo(0,120)")
            row = page.locator("tr[data-product-id]")
            drawer = page.locator("#offers")
            expect(row).to_contain_text("Поставщиков 1")
            asyncio.run_coroutine_threadsafe(set_available(True), loop).result(15)
            for control, action in (
                (".catalog-name", "cross"),
                ("td:first-child", "escape"),
                (".offer-link", "outside"),
                (".catalog-name", "navigation"),
            ):
                target = row.locator(control)
                target.scroll_into_view_if_needed()
                scroll = page.evaluate("window.scrollY")
                if control == "td:first-child":
                    target.click(position={"x": 2, "y": 2})
                else:
                    target.click()
                expect(drawer.get_by_text("Источник: прайс-лист поставщика")).to_be_visible()
                expect(row).to_contain_text("Поставщиков 2")
                expect(drawer.locator(".drawer__offer")).to_have_count(2)
                expect(drawer.get_by_role("link", name="Открыть товар на сайте")).to_have_count(1)
                assert drawer.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
                drawer.locator("summary").first.click()
                expect(drawer.locator("[data-history-content] li").first).to_be_visible()
                requests = len(calls)
                if action == "cross":
                    drawer.get_by_label("Закрыть предложения").click()
                elif action == "escape":
                    page.keyboard.press("Escape")
                elif action == "navigation":
                    page.locator("a.sidebar__link--current").evaluate("link => link.click()")
                else:
                    box = drawer.bounding_box()
                    page.mouse.click(max(1, box["x"] / 2), box["y"] + 4)
                expect(drawer, action).to_have_count(0)
                page.wait_for_url(url)
                assert calls[requests:] == [], (action, calls[requests:])
                assert calls.count("/") == 1
                assert page.evaluate("window.scrollY") == scroll, action
            hold = True
            row.locator(".catalog-name").focus()
            page.keyboard.press("Enter")
            expect(drawer.get_by_role("status")).to_be_visible()
            page.keyboard.press("Escape")
            expect(drawer).to_have_count(0)
            page.wait_for_url(url)
            assert waiting
            waiting[0].abort()
            assert not drawer.count() and calls.count("/") == 1
            hold = False
            row.locator(".offer-link").click()
            expect(drawer.get_by_text("Источник: прайс-лист поставщика")).to_be_visible()
            page.go_back()
            expect(drawer).to_have_count(0)
            page.go_forward()
            expect(drawer.get_by_text("Источник: прайс-лист поставщика")).to_be_visible()
            assert calls.count("/") == 1

    await asyncio.to_thread(run_browser)


@pytest.mark.skipif(
    not os.getenv("PPC_TEST_VI_DATABASE") or not Path("examples/vi-ru.xlsx").is_file(),
    reason="Нужна отдельная PostgreSQL и исходный большой прайс ВсеИнструменты.ру",
)
@pytest.mark.asyncio
async def test_full_vi_publication_and_repeat(flow):
    """Публикует весь коммерческий файл и проверяет каждую связь с текущей ценой."""
    from sqlalchemy import text

    from app.application.supplier_profiles import VI_PROFILE

    client, c = flow
    _, source = await create_supplier(client, name="Полный контроль ВсеИнструменты.ру")
    ok(await client.patch("/api/v1/sources/" + source["id"], json={"config": VI_PROFILE}))
    data = Path("examples/vi-ru.xlsx").read_bytes()

    async def publish():
        return await consume(c, ok(await upload(client, source["id"], data), 202)["id"])

    first = await publish()
    assert first["status"] == "succeeded", first["error"]
    second = await publish()
    assert second["status"] == "succeeded" and second["progress"]["unchanged_file"] is True
    async with c.engine.connect() as db:
        counts = (
            await db.execute(
                text("""
            SELECT count(*),count(distinct o.source_item_key),count(distinct v.id),count(o.product_url),
             count(i.original_payload->>'item_code'),count(o.source_group_path),count(v.listed_price),
             count(v.available_quantity),count(v.lead_time_days),
             count(*) FILTER(WHERE v.currency='RUB' AND v.vat_mode='unknown' AND o.mpn_raw IS NULL AND v.price_unit IS NULL)
            FROM supplier_offers o JOIN offer_versions v ON v.id=o.current_version_id
            JOIN price_list_items i ON i.offer_id=o.id AND i.offer_version_id=v.id
            WHERE o.source_id=:sid"""),
                {"sid": UUID(source["id"])},
            )
        ).one()
    assert tuple(counts) == (114877,) * 7 + (43915, 113538, 114877)
    Path(".tmp/reports/vi-postgres.json").write_text(
        json.dumps(first["progress"], default=str, ensure_ascii=False, indent=2), encoding="utf8"
    )


@pytest.mark.asyncio
async def test_vi_openapi_series_and_quoted_price_history(flow, xlsx, monkeypatch):
    from test_vi_openapi import MOSCOW, XML, archive, quoted

    from app.application.supplier_profiles import VI_HOST, VI_PATH
    from app.infrastructure.database import product_identity
    from app.infrastructure.database.schema import suppliers

    client, container = flow
    supplier, old = await create_supplier(client, "Тест OpenAPI ВИ")
    old_id = UUID(old["id"])
    fixture = xlsx(
        [
            ["Код", "Товар", "Цена", "Бренд"],
            ["15637706", "Widget VT.051.N.05", 100, ""],
            ["0002", "Second", 50, "Fixture"],
        ]
    )
    accepted = ok(await upload(client, old["id"], fixture), 202)
    assert (await consume(container, accepted["id"]))["status"] == "succeeded"
    async with container.engine.begin() as conn:
        await conn.execute(
            update(suppliers)
            .where(suppliers.c.id == UUID(supplier["id"]))
            .values(inn="7722753969", kpp="772301001")
        )
        await conn.execute(
            update(sources)
            .where(sources.c.id == old_id)
            .values(
                url="https://" + VI_HOST + VI_PATH,
                enabled=True,
                refresh_interval_hours=6,
                next_refresh_at=func.now() + timedelta(hours=6),
            )
        )
        prior = (
            await conn.execute(
                select(offers.c.id, offers.c.current_version_id).where(
                    offers.c.source_id == old_id, offers.c.source_item_key == "15637706"
                )
            )
        ).one()
    ident = await container.catalog.connect_vi(old_id, ["15637706"])
    assert ident != old_id and await container.catalog.connect_vi(old_id, []) == ident
    endpoint = f"/api/v1/sources/{ident}"
    sku_price, stock = 850, 7
    paths = []
    xml_price = 999

    def serve(r):
        paths.append(r.url.path)
        if r.url.path.endswith("/catalog"):
            return httpx.Response(
                200,
                content=archive(
                    XML.replace(
                        b"<price>999</price>", f"<price>{xml_price}</price>".encode()
                    ).replace(
                        b"<name>Second</name>", b"<name>Second</name><vendor>Fixture</vendor>"
                    )
                ),
            )
        return httpx.Response(
            200,
            json={"regionId": MOSCOW, "products": [quoted(sku_price, stock) | {"unit": "Штука"}]},
        )

    from pydantic import SecretStr

    container.vi.token = SecretStr(uuid4().hex)
    monkeypatch.setattr(container.vi, "transport", lambda: httpx.MockTransport(serve))
    monkeypatch.setattr(container.vi, "throttle", lambda: None)
    assert (
        ok(await client.get(endpoint + "/products", params={"search": "15637706"}))["products"][0][
            "sku"
        ]
        == 15637706
    )
    assert ok(await client.post("/api/v1/sources/check", json={"source_id": str(ident)}))["ok"]
    source = await container.catalog.get_source(ident)
    assert (
        source["refresh_interval_hours"] == 6
        and not (await container.catalog.get_source(old_id))["enabled"]
    )

    async def refresh():
        reply = ok(await client.post(endpoint + "/refresh"), 202)
        result = await consume(container, reply["id"])
        assert result["status"] == "succeeded", result["error"]
        return result["progress"]

    publisher = container.import_store.publisher
    publisher.batch_size = 1
    read_versions = publisher.saved_versions
    source_reads = []

    async def counted(conn, source_id, keys=None):
        source_reads.append((source_id, keys))
        return await read_versions(conn, source_id, keys)

    monkeypatch.setattr(publisher, "saved_versions", counted)
    # Первая загрузка воспроизводит две ранее опубликованные раздельные карточки.
    with monkeypatch.context() as initial:
        initial.setattr(product_identity, "vi_order_pairs", lambda *args: [])
        first = await refresh()
    assert first["new_offers"] == 2 and first["priced_rows"] == 2
    diagnosis = await container.identity.run(apply=False)
    assert diagnosis["merged"] == 1 and diagnosis["created"] == 0
    joined = await container.identity.run(apply=True)
    assert joined["merged"] == 1
    assert joined["before"]["current_prices_checksum"] == joined["after"]["current_prices_checksum"]
    assert (await container.identity.run(apply=False))["merged"] == 0
    assert (await refresh())["unchanged_file"] is True
    async with container.engine.connect() as conn:
        target = await conn.scalar(
            select(offers.c.id).where(offers.c.source_id == ident, offers.c.sku == "15637706")
        )
        linked_product = await conn.scalar(select(offers.c.product_id).where(offers.c.id == target))
    quote_url = endpoint + f"/offers/{target}/refresh-price"

    async def refresh_quote():
        paths.clear()
        accepted = ok(await client.post(quote_url), 202)
        assert ok(await client.post(quote_url), 202)["id"] == accepted["id"]
        result = await consume(container, accepted["id"])
        assert result["status"] == "succeeded", result["error"]
        assert paths == ["/open-api/v1/products"]
        return result["progress"]

    assert (await refresh_quote())["new_versions"] == 1
    assert (await refresh_quote())["new_versions"] == 0
    sku_price, stock = 825, 3
    assert (await refresh_quote())["new_versions"] == 1
    previous = (await client.get(f"/api/v1/offers/{target}/history")).json()
    sku_price = -1
    failed = await consume(container, ok(await client.post(quote_url), 202)["id"])
    assert failed["status"] == "failed"
    assert (await client.get(f"/api/v1/offers/{target}/history")).json() == previous
    sku_price = 825
    xml_price = 1010
    paths.clear()
    async with container.engine.begin() as conn:
        await conn.execute(
            update(sources)
            .where(sources.c.id == ident)
            .values(next_refresh_at=func.now() - timedelta(minutes=1))
        )
    assert await container.jobs.schedule_due() >= 1
    async with container.engine.connect() as conn:
        job = await conn.scalar(
            select(jobs.c.id).where(jobs.c.actor == "scheduler", jobs.c.source_id == ident)
        )
    changed = await consume(container, str(job))
    assert paths == ["/open-api/v1/catalog"]
    assert (
        changed["status"] == "succeeded"
        and changed["progress"]["new_offers"] == 0
        and changed["progress"]["new_versions"] == 1
    )
    async with container.engine.connect() as conn:
        assert (
            await conn.execute(
                select(offers.c.id, offers.c.current_version_id).where(
                    offers.c.source_id == old_id, offers.c.source_item_key == "15637706"
                )
            )
        ).one() == prior
        cards = (
            await conn.execute(
                select(offers.c.source_id, offers.c.product_id).where(
                    offers.c.source_id.in_((old_id, ident)), offers.c.source_item_key == "0002"
                )
            )
        ).all()
        assert len(cards) == 2 and cards[0].product_id == cards[1].product_id
        vi_offer = await conn.scalar(
            select(offers.c.id).where(
                offers.c.source_id == ident, offers.c.source_item_key == "15637706"
            )
        )
        history = (
            await conn.execute(
                select(
                    versions.c.listed_price,
                    versions.c.wholesale_price,
                    versions.c.retail_price,
                    versions.c.available_quantity,
                )
                .where(versions.c.offer_id == vi_offer)
                .order_by(versions.c.created_at)
            )
        ).all()
        assert history == [
            (999, None, None, None),
            (999, 850, 999, 7),
            (999, 825, 999, 3),
            (1010, 825, 999, 3),
        ]
        raw = await conn.scalar(
            select(observations.c.original_payload)
            .where(observations.c.offer_id == vi_offer, observations.c.price_list_id.is_(None))
            .order_by(observations.c.id.desc())
            .limit(1)
        )
        assert raw["products"]["prices"]["basePrice"] == 999 and raw["quote_region_id"] == MOSCOW
    from lxml import html

    combined = html.fromstring(
        (await client.get(f"/catalog/products/{cards[0].product_id}/drawer")).text
    )
    blocks = combined.xpath("//article[header/h4[text()=$supplier]]", supplier=supplier["name"])
    assert len(blocks) == 1
    assert [s.get("data-source-name") for s in blocks[0].xpath(".//*[@data-history-offer]")] == [
        "Каталог OpenAPI"
    ]
    assert source_reads == [(ident, None), (ident, None)]
    drawer = (await client.get(f"/catalog/products/{linked_product}/drawer")).text
    assert (
        "data-refresh-offer=" in drawer and "Оптовая цена" in drawer and "Цена каталога" in drawer
    )
    assert (await container.offer_prices.restore(ident, 1))["new_versions"] == 0
    async with container.engine.begin() as conn:
        original = await conn.scalar(
            select(versions.c.id).where(
                versions.c.offer_id == target, versions.c.wholesale_price.is_(None)
            )
        )
        await conn.execute(
            update(offers).where(offers.c.id == target).values(current_version_id=original)
        )
    assert (await container.offer_prices.restore(ident, 1))["new_versions"] == 1
    assert (await container.offer_prices.restore(ident, 1))["new_versions"] == 0
    # До восстановления XML-строка может ссылаться на версию с другой ценой.
    async with container.engine.begin() as conn:
        seen = (
            await conn.execute(
                update(observations)
                .where(
                    observations.c.offer_id == target,
                    observations.c.price_list_id.is_not(None),
                    observations.c.original_payload["price"].astext == str(xml_price),
                )
                .values(offer_version_id=original)
                .returning(observations.c.observed_at)
            )
        ).scalar_one()
    detail = await container.catalog.product_offers(linked_product)
    displayed = next(o for o in detail if o["id"] == target)
    listed = next(p for p in displayed["prices"] if p["field"] == "listed_price")
    assert listed["amount"] == xml_price and listed["date"] == seen
    assert "Официальный API (OpenAPI)" in (await client.get("/suppliers")).text

    # Одна и та же котировка в карточке, таблице расчёта и книге, несмотря на старую цену в БД.
    from unittest.mock import AsyncMock

    def fixed(r):
        paths.append(r.url.path)
        raise AssertionError("Спецификация обратилась к поставщику")

    monkeypatch.setattr(container.vi, "transport", lambda: httpx.MockTransport(fixed))
    matched = [str(linked_product), "article", None, [str(target)]]
    monkeypatch.setattr(
        container.spec_pricing, "exact", AsyncMock(return_value={"0": matched, "1": matched})
    )
    paths.clear()
    # Реальный активный импорт в БД. Расчёт читает предыдущую публикацию без его завершения.
    before = (await container.catalog.get_source(ident))["next_refresh_at"]
    pending = ok(await client.post(endpoint + "/refresh"), 202)
    running, _ = await container.jobs.claim(UUID(pending["id"]))
    url = "/api/v1/specification-pricing"
    line = dict(Caption="Widget VT.051.N.05", Article="VT.051.N.05", Quantity=2, Units="шт.")
    answer = ok(
        await client.post(
            url + "/import-json?names=false&refresh=true",
            json={"file_name": "ВИ", "items": [line, line]},
        ),
        202,
    )
    job, _ = await container.jobs.claim(UUID(answer["job_id"]))
    await container.spec_pricing.execute(job)
    uri = url + "/" + answer["job_id"]
    assert not paths and not job["parameters"]["refresh"]
    assert (await container.jobs.get(running["id"]))["status"] == "running"
    assert (await container.catalog.get_source(ident))["next_refresh_at"] == before
    await container.import_store.finish(running, error="Остановка тестового импорта")
    card = next(
        o for o in await container.catalog.product_offers(linked_product) if o["id"] == target
    )
    amount = next(p["amount"] for p in card["prices"] if p["field"] == "wholesale_price")
    review = ok(await client.get(uri + "/review"))
    assert amount == sku_price and review["summary"]["priced"] == 2
    for row in review["rows"]:
        assert Decimal(row["choices"][0]["purchase_price"]) == amount
        assert str(card["current_version_id"]) == row["selected_offer_version_id"]
    book = load_workbook(BytesIO((await client.get(uri + "/result.xlsx")).content))
    assert book.active["I2"].value == amount and book.active["L3"].value == amount * 2
    book.close()

    # Новая модель сразу доступна, котировка от прежнего исполнения остаётся в истории.
    XML = XML.replace(b"<model>VT.051.N.05</model>", b"<model>VT.051.N.05-R</model>")
    monkeypatch.setattr(container.vi, "transport", lambda: httpx.MockTransport(serve))
    paths.clear()
    contested = await refresh()
    assert (
        contested["conflicts"] == 0
        and contested["disabled_items"] == 0
        and contested["published_codes"] == 2
    )
    assert paths == ["/open-api/v1/catalog"]
    async with container.engine.connect() as conn:
        actual = (
            await conn.execute(
                select(offers, versions.c.wholesale_price, versions.c.listed_price)
                .join(versions, versions.c.id == offers.c.current_version_id)
                .where(offers.c.id == target)
            )
        ).one()
        assert actual.is_available_in_source and actual.listed_price == xml_price
        assert actual.wholesale_price is None and actual.identity_from_item > 0
    assert (await container.offer_prices.restore(ident, 1))["new_versions"] == 0
    assert (await refresh_quote())["new_versions"] == 1


async def unpriced_offers(conn, product_ids):
    """Действующие позиции с ценой по запросу, без расписания и без остатков."""
    from app.infrastructure.database.schema import suppliers

    seller, source = uuid4(), uuid4()
    await conn.execute(insert(suppliers).values(id=seller, slug=seller.hex, name="Завод"))
    await conn.execute(
        insert(sources).values(
            id=source,
            supplier_id=seller,
            name="Каталог",
            code="main",
            adapter="generic",
            kind="xlsx",
            enabled=False,
            full_catalog=True,
        )
    )
    rows = [
        dict(
            id=uuid4(),
            product_id=pid,
            supplier_id=seller,
            source_id=source,
            source_item_key=pid.hex,
            original_name=name,
        )
        for pid, name in await conn.execute(
            select(products.c.id, products.c.name).where(products.c.id.in_(product_ids))
        )
    ]
    await conn.execute(insert(offers), rows)
    await conn.execute(
        insert(versions),
        [
            dict(
                id=uuid4(),
                offer_id=r["id"],
                available_quantity=0,
                price_status="on_request",
                vat_mode="unknown",
                value_hash=r["id"].hex,
                source_type="price_list",
            )
            for r in rows
        ],
    )
    await conn.execute(
        update(offers)
        .where(offers.c.source_id == source, offers.c.id == versions.c.offer_id)
        .values(current_version_id=versions.c.id)
    )
    return source


async def test_caption_mpn_with_blank_or_unrelated_article_and_no_tariff(flow):
    """Проверяем поиск по полю MPN, когда в заголовке карточки нет обозначения."""
    client, c = flow
    pid = uuid4()
    async with c.engine.begin() as conn:
        await conn.execute(
            insert(products).values(
                id=pid,
                identity_key=uuid4().hex,
                name="Вольтметр цифровой",
                attributes={"brand": "EKF"},
                mpn="vd–963",
            )
        )
        await unpriced_offers(conn, [pid])
    api = "/api/v1/specification-pricing"
    source = dict(Caption="Вольтметр EKF VD-963", Quantity="1", Units="шт.")
    answer = ok(
        await client.post(
            api + "/import-json?names=false&articles=true",
            json=dict(
                file_name="проверка.xlsx",
                items=[
                    dict(source=dict(source, Article=code))
                    for code in ("", "SELLER-79125", "VD-963-X")
                ],
            ),
            headers={"Idempotency-Key": uuid4().hex},
        ),
        202,
    )
    job, _ = await c.jobs.claim(UUID(answer["job_id"]))
    await c.spec_pricing.execute(job)
    uri = f"{api}/{answer['job_id']}"
    data = ok(await client.get(uri + "/result.json"))["items"]
    price = data[0]["pricing"]
    assert price["match_status"] == "exact" and price["match_method"] == "article_in_name"
    assert price["product_mpn"] == "vd–963" and price["status"] == "no_price"
    assert not price["order_allowed"]
    for row in data[1:]:
        assert not row["pricing"]["product_id"] and not row["pricing"]["total"]
        extraction = row["characteristic_extraction"]
        assert extraction["article_decision"]["kind"] == "miss"
        assert extraction["query"]["articles"] == [row["source"]["Article"].lower()]
    assert all(r["characteristic_extraction"]["name_search"] for r in data)


async def test_specification_job_api_and_product_changes(flow):
    from app.infrastructure.database.schema import index_changes

    client, c = flow
    supplier, source = await create_supplier(client)
    product_id, offer_id, version_id = uuid4(), uuid4(), uuid4()
    code = "00" + uuid4().hex[:12]
    unpriced_id = uuid4()
    async with c.engine.begin() as conn:
        await conn.execute(
            insert(products).values(
                id=product_id,
                identity_key=code,
                name="Адаптер " + code,
                attributes={"brand": "Завод"},
                unit="шт.",
                mpn=code,
            )
        )
        await conn.execute(
            insert(products).values(
                id=unpriced_id,
                identity_key=code + "-нет",
                name="Адаптер без цены",
                attributes={"brand": "Завод"},
                mpn=code + "-нет",
            )
        )
        await unpriced_offers(conn, [unpriced_id])
        await conn.execute(
            insert(offers).values(
                id=offer_id,
                product_id=product_id,
                supplier_id=UUID(supplier["id"]),
                source_id=UUID(source["id"]),
                source_item_key=code,
                supplier_article="0007-П",
                mpn_raw=code,
                original_brand="Завод",
                original_name="Наименование в прайсе поставщика",
            )
        )
        await conn.execute(
            insert(versions).values(
                id=version_id,
                offer_id=offer_id,
                listed_price=Decimal(345),
                currency="RUB",
                price_quantity=1,
                price_unit="шт.",
                price_status="numeric",
                vat_mode="unknown",
                value_hash=code,
                source_type="price_list",
            )
        )
        await conn.execute(
            update(offers).where(offers.c.id == offer_id).values(current_version_id=version_id)
        )
        tick = await conn.scalar(
            select(index_changes.c.changed_at).where(index_changes.c.product_id == product_id)
        )
        await conn.execute(
            update(versions).where(versions.c.id == version_id).values(listed_price=Decimal(346))
        )
        assert tick == await conn.scalar(
            select(index_changes.c.changed_at).where(index_changes.c.product_id == product_id)
        )
    api = "/api/v1/specification-pricing"
    item = {
        "source": {
            "Caption": "Адаптер",
            "Brand": "Завод",
            "Article": code,
            "Quantity": "2",
            "Units": "шт.",
        },
        "onec": {"name": "Не исходное описание"},
    }
    doc = {
        "file_name": "исходник.pdf",
        "items": [
            item,
            item,
            item | {"source": item["source"] | {"Article": code + "-нет"}},
            item | {"source": item["source"] | {"Article": "несуществующий-" + code}},
        ],
    }
    key = {"Idempotency-Key": code}
    url = api + "/import-json?names=false&refresh=false"
    answer = ok(await client.post(url, json=doc, headers=key), 202)
    for repeat in (
        url,
        url.replace("false&refresh=false", "false&refresh=true"),
        url.split("&refresh")[0],
    ):
        assert (
            ok(await client.post(repeat, json=doc, headers=key), 202)["job_id"] == answer["job_id"]
        )
    assert (
        await client.post(url, json=doc | {"file_name": "иная.pdf"}, headers=key)
    ).status_code == 409
    uri = f"{api}/{answer['job_id']}"
    assert (await client.get(uri + "/result.xlsx")).status_code == 409
    claimed = await c.jobs.claim(UUID(answer["job_id"]))
    assert claimed and not claimed[1]
    await c.spec_pricing.execute(claimed[0])
    state = ok(await client.get(uri))["progress"]
    assert (state["by_article"], state["priced"], state["unpriced"]) == (3, 2, 2)
    data = ok(await client.get(uri + "/result.json"))
    assert data["items"][0]["source"] == item["source"] and data["items"][0]["onec"] == item["onec"]
    assert (
        data["items"][0]["pricing"]["total"] == "692.00"
        and data["items"][-1]["pricing"]["status"] == "not_found"
    )
    chosen, _, unpriced, missing = [r["pricing"] for r in data["items"]]
    assert chosen["product_id"] == str(product_id) and chosen["offer_id"] == str(offer_id)
    assert (chosen["product_name"], chosen["product_article"], chosen["product_mpn"]) == (
        "Адаптер " + code,
        "0007-П",
        code,
    )
    assert chosen["product_card_url"] == f"{c.settings.catalog_origin}/?product={product_id}"
    assert unpriced["status"] == "no_price" and unpriced["source_description"] is None
    assert (unpriced["product_name"], unpriced["product_article"], unpriced["product_mpn"]) == (
        "Адаптер без цены",
        None,
        code + "-нет",
    )
    assert unpriced["product_card_url"] == f"{c.settings.catalog_origin}/?product={unpriced_id}"
    assert all(
        missing[k] is None
        for k in ("product_name", "product_article", "product_mpn", "product_card_url")
    )
    book = load_workbook(BytesIO((await client.get(uri + "/result.xlsx")).content))
    sheet = book.active
    assert (sheet["Z2"].value, sheet["AA2"].value, sheet["AC2"].hyperlink.target) == (
        chosen["offers"][0]["product_name"],
        "0007-П / " + code,
        chosen["product_card_url"],
    )
    assert tuple(cell.value for cell in sheet["Z4:AC4"][0]) == (
        unpriced["product_name"],
        code + "-нет",
        "Завод",
        unpriced["product_card_url"],
    )
    assert sheet["AC4"].hyperlink.target == unpriced["product_card_url"]
    assert all(cell.value is None and cell.hyperlink is None for cell in sheet["Z5:AE5"][0])
    book.close()
    assert (
        await client.get(uri, headers={"X-API-Key": c.settings.onec_api_key.get_secret_value()})
    ).status_code == 404
    other = ok(await client.post(url, json=doc), 202)
    assert ok(await client.post(f"{api}/{other['job_id']}/cancel"))["status"] == "cancelled"
    assert not await c.jobs.claim(UUID(other["job_id"]))
    async with c.engine.begin() as conn:
        await conn.execute(
            update(products).where(products.c.id == product_id).values(name="Адаптер новый")
        )
        assert tick < await conn.scalar(
            select(index_changes.c.changed_at).where(index_changes.c.product_id == product_id)
        )
        # Обогащение не инвалидирует существующую точку активного векторного индекса.
        after_edit = await conn.scalar(
            select(index_changes.c.changed_at).where(index_changes.c.product_id == product_id)
        )
        await conn.execute(
            update(products)
            .where(products.c.id == product_id)
            .values(
                attributes=products.c.attributes.op("||")(
                    {"characteristics": [{"name": "Материал", "value": "сталь", "unit": None}]}
                )
            )
        )
        assert after_edit == await conn.scalar(
            select(index_changes.c.changed_at).where(index_changes.c.product_id == product_id)
        )


async def test_price_only_preserves_structured_observation(flow, xlsx):
    client, container = flow
    _, src = await create_supplier(client)
    code = "CHAR-" + uuid4().hex[:12]
    evidence = []
    for price, tech in ((180, "20 мм"), (210, "20 мм")):
        data = xlsx(
            [
                [
                    "Код товара",
                    "Наименование",
                    "Артикул",
                    "Бренд",
                    "Технические характеристики",
                    "Цена",
                ],
                ["000011", "Прибор измерительный", code, "Марка", tech, price],
            ]
        )
        job = await consume(container, ok(await upload(client, src["id"], data), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        async with container.engine.connect() as conn:
            product_id, attrs = (
                await conn.execute(
                    select(products.c.id, products.c.attributes)
                    .join(offers)
                    .where(offers.c.source_id == UUID(src["id"]))
                )
            ).one()
        assert any(f["value"] == tech for f in attrs["characteristics"])
        evidence.append(attrs["characteristic_provenance"]["sources"][0])
    assert evidence[0] == evidence[1] and evidence[0]["observation_id"]
    found = await container.spec_catalog.additional_candidates(
        {"row": ([code], [("Прибор измер", ())])}
    )
    assert str(product_id) in found["row"]


async def test_indexed_search_finds_size_outside_initial_top_and_normalizes_variants(flow):
    from app.domain.specification_evidence import validate_row
    from app.domain.specification_strategies import expansion
    from app.infrastructure.database.specification import strategy_query
    from tests.test_specification_pricing import query

    _, container = flow
    q = query("Болт М24х120 ГОСТ 7798-70")
    plan = expansion(q, validate_row(q, [])[0])
    target, structured = uuid4(), uuid4()
    facts = [
        dict(name="Диаметр резьбы", value="М24", unit=None),
        dict(name="Длина", value="0.12", unit="м"),
    ]
    data = [(uuid4(), f"Болт М12х120 ГОСТ 7798-70 {i}", []) for i in range(75)]
    data.extend(
        [
            (target, "Комплект, болт поля допуска M24 * 120 ГОСТ7798—70", []),
            (structured, "Болт DIN 931", facts),
        ]
    )
    async with container.engine.connect() as conn:
        await conn.execute(
            insert(products),
            [
                dict(id=pid, identity_key=str(pid), name=n, attributes=dict(characteristics=f))
                for pid, n, f in data
            ],
        )
        await unpriced_offers(conn, [pid for pid, _, _ in data])
        found = set(await conn.scalars(strategy_query(plan)))
        assert {target, structured} <= found


async def test_postgres_word_boundaries_and_structured_ranking(flow):
    from app.domain.specification_candidates import search_terms
    from app.infrastructure.database.specification import candidate_query

    _, container = flow
    fact = {"name": "Условный проход", "value": "32", "unit": None}
    target = uuid4()
    fake = uuid4()
    async with container.engine.connect() as conn:
        entries = [(uuid4(), f"А трубка Пито серия {i}", []) for i in range(60)]
        generic = {uuid4() for _ in range(32)}
        entries.extend((pid, "Устройство отборное Ду32", [fact]) for pid in generic)
        entries.extend(
            [
                (target, "Я трубка Пито", [fact]),
                (fake, "Пропиточный лак для дома с питомцем", [fact]),
            ]
        )
        await conn.execute(
            insert(products),
            [
                dict(
                    id=pid, identity_key=str(pid), name=name, attributes={"characteristics": facts}
                )
                for pid, name, facts in entries
            ],
        )
        await unpriced_offers(conn, [pid for pid, _, _ in entries])
        found = (
            await conn.scalars(
                candidate_query(dict(anchors=["пито"], hints=["пито"], facts=[fact]))
            )
        ).all()
        assert target in found[:2] and fake not in found and len(found) == 24
        _, plan = search_terms(
            {"name": "Устройство отборное (трубка Пито) Ду32"},
            [{"name": "Тип изделия", "value": "Устройство отборное", "unit": None}, fact],
        )
        ranked = (await conn.scalars(candidate_query(plan))).all()
        assert target in ranked[:2] and generic.isdisjoint(ranked)


@pytest.mark.asyncio
async def test_econ_identity_partial_series_and_revisions(flow):
    from app.infrastructure.database.enrichment_inputs import inputs
    from tests.test_econ import FIXTURE

    client, c = flow
    supplier, first = await create_supplier(client, "Контроль ЭКОН")
    other, third = await create_supplier(client, "Другой поставщик ЭКОН")
    sid = UUID(supplier["id"])
    second = ok(
        await client.post(
            f"/api/v1/suppliers/{sid}/sources",
            json={"code": "econ_valves_filters", "name": "Дополнительные фильтры"},
        ),
        201,
    )
    for src in (first, second, third):
        data = ok(
            await client.patch(
                "/api/v1/sources/" + src["id"],
                json={"config": {"parser": "econ_pdf"}, "full_catalog": False},
            )
        )
        assert data["config"]["structured_only"]

    async def publish(source, data):
        response = await client.post(
            "/api/v1/price-lists/upload",
            data={"source_id": source["id"]},
            files={"file": ("Исходный прайс.pdf", data, "application/pdf")},
        )
        job = await consume(c, ok(response, 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    async def active(supplier_id):
        async with c.engine.connect() as conn:
            rows = await conn.execute(
                select(offers.c.mpn_raw, offers.c.id, offers.c.product_id).where(
                    offers.c.supplier_id == supplier_id, offers.c.is_available_in_source
                )
            )
            return {r.mpn_raw: (r.id, r.product_id) for r in rows}

    pdf = FIXTURE.read_bytes()
    await publish(first, pdf)
    original = await active(sid)
    assert len(original) == 2
    await publish(second, pdf.replace(b".015", b".115").replace(b".020", b".120"))
    four = await active(sid)
    assert len(four) == 4 and original.items() <= four.items()
    await publish(third, pdf)
    matching = await active(UUID(other["id"]))
    assert {k: v[1] for k, v in matching.items()} == {k: v[1] for k, v in original.items()}
    assert (await publish(first, pdf))["unchanged_file"]
    changed = pdf.replace(b"40.11", b"45.22").replace(b"01.06.2026", b"02.06.2026")
    await publish(first, changed)
    assert await active(sid) == four
    current_supplier = next(
        s for s in ok(await client.get("/api/v1/suppliers")) if s["id"] == str(sid)
    )
    assert sorted(f["source_id"] for f in current_supplier["files"]) == sorted(
        [first["id"], first["id"], second["id"]]
    )
    oid, pid = original["Ф999.015"]
    async with c.engine.connect() as conn:
        actual = (
            await conn.execute(
                select(
                    versions.c.listed_price,
                    versions.c.price_with_vat,
                    versions.c.currency,
                    versions.c.vat_mode,
                    versions.c.vat_rate,
                )
                .where(versions.c.offer_id == oid)
                .order_by(versions.c.listed_price)
            )
        ).all()
        assert actual == [
            (Decimal(v), Decimal(v), "EUR", "included", None) for v in ("40.11", "45.22")
        ]
        assert oid in await inputs(conn, [pid], offer_ids=[oid])
        assert (
            await conn.scalar(
                select(func.count()).select_from(observations).where(observations.c.offer_id == oid)
            )
            == 2
        )


@pytest.mark.asyncio
async def test_krats_repeat_and_moc_only_revision(flow, tmp_path):
    from tests.test_krats import config, workbook

    client, c = flow
    supplier, source = await create_supplier(client, "Контроль KRATS")
    source = ok(
        await client.patch(
            "/api/v1/sources/" + source["id"], json={"config": config(), "full_catalog": False}
        )
    )
    assert source["config"]["structured_only"]
    path = tmp_path / "Баки.xlsx"

    async def publish():
        job = await consume(c, ok(await upload(client, source["id"], path.read_bytes()), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    workbook(path)
    await publish()
    assert (await publish())["unchanged_file"]
    workbook(path, moc=112.27)
    await publish()
    async with c.engine.connect() as conn:
        selected = (
            await conn.execute(
                select(offers.c.id, offers.c.mpn_raw, offers.c.product_id).where(
                    offers.c.supplier_id == UUID(supplier["id"])
                )
            )
        ).all()
        assert len(selected) == len({o.product_id for o in selected}) == 2
        for o in selected:
            history = (
                (
                    await conn.execute(
                        select(versions)
                        .where(versions.c.offer_id == o.id)
                        .order_by(versions.c.created_at)
                    )
                )
                .mappings()
                .all()
            )
            if o.mpn_raw == "ZB-0008-LO":
                assert [
                    Decimal(v["source_terms"]["additional_prices"]["МОЦ"]) for v in history
                ] == [Decimal(105), Decimal("112.27")]
                assert all(
                    v["listed_price"] == Decimal("101.125") and v["retail_price"] == 150
                    for v in history
                )
            else:
                assert len(history) == 1 and history[0]["price_status"] == "on_request"
                assert history[0]["listed_price"] is None


@pytest.mark.asyncio
async def test_ekomera_partial_withdrawal_and_return(flow):
    from tests.test_ekomera import workbook

    client, c = flow
    _, source = await create_supplier(client, "Контроль ЭКОМЕРА")
    _, other = await create_supplier(client, "Второй продавец приборов")
    for src in (source, other):
        ok(
            await client.patch(
                "/api/v1/sources/" + src["id"],
                json={
                    "full_catalog": False,
                    "config": {"parser": "ekomera_xlsx", "structured_only": True},
                },
            )
        )
    code = "TEST-" + uuid4().hex[:8]
    name = "Манометр Экомера МД93-63мм 0..10бар G1/4"
    a = [code, name, 100, 89]
    b = [code + "-B", "Гильза L100", None, None]

    async def publish(src, lines):
        data = workbook([(0, ["Приборы"]), *((1, row) for row in lines)])
        job = await consume(c, ok(await upload(client, src["id"], data), 202)["id"])
        assert job["status"] == "succeeded", job["error"]

    async def snapshot(src):
        async with c.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.is_available_in_source,
                        versions.c.price_with_vat,
                        versions.c.retail_price,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(src["id"]))
                )
            }

    await publish(source, [a, b])
    await publish(other, [a])
    first = (await snapshot(source))[code]
    await publish(source, [[code, name + " выведен", 100, 89]])
    after = await snapshot(source)
    withdrawn = after[code]
    assert withdrawn.id == first.id and withdrawn.product_id == first.product_id
    assert (withdrawn.is_available_in_source, withdrawn.price_with_vat, withdrawn.retail_price) == (
        False,
        89,
        100,
    )
    assert after[code + "-B"].is_available_in_source
    remaining, _ = await c.spec_catalog.commercial([first.product_id])
    assert [str(o["source_id"]) for o in remaining[str(first.product_id)]] == [other["id"]]
    await publish(source, [[code, name, 100, 88]])
    restored = (await snapshot(source))[code]
    assert restored.id == first.id and restored.product_id == first.product_id
    assert restored.is_available_in_source and restored.price_with_vat == 88
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.offer_id == first.id)
            )
            == 3
        )
    solo = after[code + "-B"]
    for title, expected in (("Гильза L100 выведен", False), ("Гильза L100", True)):
        await publish(source, [[code + "-B", title, None, None]])
        async with c.engine.connect() as conn:
            attrs = await conn.scalar(
                select(products.c.attributes).where(products.c.id == solo.product_id)
            )
            assert bool(attrs["characteristics"]) == expected


@pytest.mark.asyncio
async def test_vector_doc_history_and_atomic_publication(flow):
    from tests.test_vector_boilers import original

    binary = original().read_bytes()
    client, container = flow
    _, source = await create_supplier(client, "Испытание котлов ВЕКТОР")
    sid = source["id"]
    ok(
        await client.patch(
            "/api/v1/sources/" + sid,
            json={
                "config": {"parser": "vector_boilers_doc"},
                "full_catalog": False,
            },
        )
    )

    async def publish(body):
        response = await client.post(
            "/api/v1/price-lists/upload",
            data={"source_id": sid},
            files={"file": ("котлы.doc", body, "application/msword")},
        )
        return await consume(container, ok(response, 202)["id"])

    async def snapshot():
        async with container.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        versions.c.listed_price,
                        versions.c.price_status,
                        versions.c.source_terms,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    first = await publish(binary)
    assert first["status"] == "succeeded", first["error"]
    initial = await snapshot()
    assert len(initial) == len({r.product_id for r in initial.values()}) == 104
    key = "vector:kv-0.1:100kw:coal"
    assert initial[key].listed_price == 162000
    compound = initial["vector:kv-0.6:600kw:auger_automation"]
    assert compound.listed_price is None and compound.price_status == "missing"
    assert compound.source_terms["components_rub"] == ["740000", "200000"]
    repeat = await publish(binary)
    assert repeat["progress"]["unchanged_file"]
    assert (await publish(binary[:64]))["status"] in {"failed", "quarantined"}
    assert await snapshot() == initial

    token = "\x070.1\x07162\x07168\x07"
    assert binary.count(token.encode("utf-16le")) == 1
    for new_price in (163, 164):
        changed = binary.replace(
            token.encode("utf-16le"), token.replace("162", str(new_price)).encode("utf-16le")
        )
        result = await publish(changed)
        assert result["status"] == "succeeded", result["error"]
    latest = await snapshot()
    assert {k: (r.id, r.product_id) for k, r in initial.items()} == {
        k: (r.id, r.product_id) for k, r in latest.items()
    }
    assert latest[key].listed_price == 164000
    history = ok(await client.get(f"/api/v1/offers/{initial[key].id}/history"))
    assert sorted(Decimal(h["listed_price"]) for h in history) == [162000, 163000, 164000]
    files = ok(await client.get("/api/v1/price-lists", params={"source_id": sid}))
    assert len(files) == 3 and sum(f["retained"] for f in files) == 2
    (current,) = [f for f in files if f["is_current"]]
    response = await client.get(f"/api/v1/price-lists/{current['id']}/file")
    assert response.content == changed and current["price_date"] is None


@pytest.mark.asyncio
async def test_meter_kits_reprice_and_resolve_conflict(flow, xlsx):
    from tests.test_ld_vzlet import HEADERS

    client, container = flow
    _, source = await create_supplier(client, "Испытание комплектов арматуры")
    sid = source["id"]
    config = {"parser": "vzlet_armatura_xlsx", "commercial": {"currency": "RUB"}}
    ok(await client.patch("/api/v1/sources/" + sid, json={"config": config, "full_catalog": False}))
    names = [f"К-т арматуры №3 Ду {dn} для ТЭР (нерж. сталь)" for dn in (40, 50, 80)]

    def workbook(second_name):
        return xlsx(
            [
                HEADERS,
                [None, names[0], 3000, "=E2/C2", 8300, None],
                [None, second_name, 4000, 2.65, 10600, None],
                [None, names[2], 5000, 3, 15000, None],
            ]
        )

    async def publish(body):
        job = await consume(container, ok(await upload(client, sid, body), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    async def snapshot():
        async with container.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.is_available_in_source,
                        versions.c.listed_price,
                        versions.c.source_terms,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    original = workbook(names[0])
    assert (await publish(original))["product_rows"] == 3
    prior = await snapshot()
    blocked, single = sorted(prior)
    assert prior[blocked].is_available_in_source
    assert prior[blocked].source_terms["conflicting_prices"] == {"2": "8300", "3": "10600"}
    assert prior[single].listed_price is None and prior[single].is_available_in_source
    assert (await publish(original))["unchanged_file"]
    config["kit_price_role"] = "purchase"
    ok(await client.patch("/api/v1/sources/" + sid, json={"config": config}))
    await publish(original)
    confirmed = await snapshot()
    assert confirmed[single].listed_price == 15000 and confirmed[blocked].listed_price == 10600
    await publish(workbook(names[1]))
    resolved = await snapshot()
    assert len(resolved) == 3 and all(r.is_available_in_source for r in resolved.values())
    assert sorted(r.listed_price for r in resolved.values()) == [8300, 10600, 15000]
    for key in prior:
        assert (
            resolved[key].id == prior[key].id and resolved[key].product_id == prior[key].product_id
        )
    history = ok(await client.get(f"/api/v1/offers/{prior[single].id}/history"))
    assert {"private_calculation", "cost_without_vat", "coefficient"}.isdisjoint(
        word for record in history for word in (*record, *(record.get("source_terms") or {}))
    )
    assert len(history) >= 2


@pytest.mark.asyncio
async def test_ld_source_article_search_and_specification(flow, xlsx):
    client, container = flow
    _, source = await create_supplier(client, "Испытание латунных фитингов")
    sid = source["id"]
    ok(
        await client.patch(
            "/api/v1/sources/" + sid,
            json={"config": {"parser": "ld_pride_xls"}, "full_catalog": False},
        )
    )
    code = "LD.65.999.65х28.0"
    book = xlsx(
        [
            [None, "Цены указаны на 01.10.2026"],
            [None, "Номенклатура", "Артикул", "Латунь 48,5%", "Розничные"],
            [None, 'Муфта переходная DN65х28 (2" ВР х 1" ВР) латунь', code, 74.18, 144],
        ]
    )
    result = await consume(container, ok(await upload(client, sid, book), 202)["id"])
    assert result["status"] == "succeeded", result["error"]
    spellings = {code.replace("х", ch).lower() for ch in ("x", "х", "×")}
    matches = await container.spec_catalog.articles(spellings)
    for spelling in spellings:
        page = ok(await client.get("/api/v1/products", params={"q": spelling, "source": sid}))
        assert page["total"] == 1 and matches[spelling] == {page["items"][0]["id"]}
    assert not await container.spec_catalog.articles({code.lower().removesuffix(".0")})


@pytest.mark.asyncio
async def test_grandfar_parallel_observations_and_price_history(flow, xlsx):
    from tests.test_grandfar import HEADERS, PROFILE, PUMP, UNITS

    client, container = flow
    _, source = await create_supplier(client, "Испытание GRANDFAR")
    sid = source["id"]
    config = {**PROFILE, "structured_only": True}
    ok(await client.patch("/api/v1/sources/" + sid, json={"config": config, "full_catalog": False}))

    async def publish(data):
        job = await consume(container, ok(await upload(client, sid, data), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    def workbook(price):
        line = [*PUMP[:-1], price]
        return xlsx([HEADERS, UNITS, [*line, None, "ACS-50", "DN50", '1"', "#N/A"], line])

    async def snapshot():
        async with container.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.is_available_in_source,
                        versions.c.listed_price,
                        versions.c.currency,
                        versions.c.vat_mode,
                        versions.c.vat_rate,
                        versions.c.price_with_vat,
                        versions.c.price_without_vat,
                        versions.c.price_status,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    data = workbook(296)
    first = await publish(data)
    assert first["product_rows"] == 3 and first["new_offers"] == 2
    original = await snapshot()
    pump = original[PUMP[0]]
    coupling = original["ACS-50"]
    assert pump.price_with_vat == pump.listed_price == 296
    assert (pump.currency, pump.vat_mode, pump.vat_rate) == ("USD", "included", None)
    assert pump.price_without_vat is None
    assert coupling.price_status == "invalid" and coupling.listed_price is None
    assert coupling.is_available_in_source and coupling.product_id != pump.product_id
    assert (await publish(data))["new_versions"] == 0
    assert (await publish(workbook(300)))["new_versions"] == 1
    after = await snapshot()
    assert after[PUMP[0]].id == pump.id and after[PUMP[0]].product_id == pump.product_id
    assert after[PUMP[0]].listed_price == 300 and after["ACS-50"] == coupling
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count()).select_from(versions).where(versions.c.offer_id == pump.id)
            )
            == 2
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.offer_id == pump.id)
            )
            == 4
        )


@pytest.mark.asyncio
async def test_manual_publication_repeat_and_history(flow):
    from tests.test_pump_books import encode, shimbook

    client, container = flow
    _, src = await create_supplier(client, "Тест серии SHIMGE")
    sid = src["id"]
    ok(
        await client.patch(
            "/api/v1/sources/" + sid, json={"config": {"parser": "shimge"}, "full_catalog": False}
        )
    )

    async def publish(body):
        job = await consume(container, ok(await upload(client, sid, body), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")
        return job["progress"]

    original = encode(shimbook())
    first = await publish(original)
    assert first["new_offers"] == 8
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count(offers.c.product_id.distinct())).where(
                    offers.c.source_id == UUID(sid)
                )
            )
            == 8
        )
    assert (await publish(original))["new_versions"] == 0
    changed = await publish(encode(shimbook(73)))
    assert changed["new_versions"] == 1 and changed["new_offers"] == changed["new_products"] == 0


@pytest.mark.asyncio
async def test_vzlet_ter_independent_updates_and_primary_observations(flow):
    from tests.test_vzlet_ter import LINE, meter_book

    client, container = flow
    supplier, prior = await create_supplier(client, "Проверка ВЗЛЕТ")

    async def publish(sid, body):
        job = await consume(container, ok(await upload(client, sid, body), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")
        return job["progress"]

    async def snapshot(sid):
        async with container.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.source_item_key,
                        offers.c.id,
                        offers.c.product_id,
                        offers.c.current_version_id,
                        offers.c.is_available_in_source,
                        versions.c.price_without_vat,
                        versions.c.vat_mode,
                        versions.c.vat_rate,
                        products.c.attributes["characteristics"].label("facts"),
                    )
                    .join(products, products.c.id == offers.c.product_id)
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    async def source(code):
        return ok(
            await client.post(
                f"/api/v1/suppliers/{supplier['id']}/sources",
                json=dict(name=code, code=code, config={"parser": "vzlet_ter"}, full_catalog=False),
            ),
            201,
        )["id"]

    prior_id = prior["id"]
    ok(await client.patch("/api/v1/sources/" + prior_id, json={"config": {"parser": "vzlet_ter"}}))
    # Изолируем маркировку этого запуска и заранее публикуем одно точное совпадение.
    line = LINE + "ОПЦИЯ-" + uuid4().hex + "/"
    await publish(prior_id, meter_book([(32, line, 9000), (40, line, 3500)]))
    prior_offers = await snapshot(prior_id)
    small, large = await source("small"), await source("large")
    a, b = (40, line, 3000), (40, line + "МП5", 3000)
    body = meter_book([a, b, a], True)
    p = await publish(small, body)
    assert p["new_products"] == 1 and p["new_offers"] == 2 and p["repeat_rows"] == 1
    original = await snapshot(small)
    (common,) = original.keys() & prior_offers.keys()
    assert original[common].product_id == prior_offers[common].product_id
    assert len({r.product_id for r in original.values()}) == 2
    for r in original.values():
        assert r.vat_mode == "excluded" and r.price_without_vat == 3000 and r.vat_rate is None
        assert {"name": "Рабочее давление", "value": "1.6", "unit": "МПа"} in r.facts
        assert {"name": "Поворот индикатора", "value": "90", "unit": "град"} in r.facts
    other = meter_book([(500, line, 7000)])
    assert (await publish(large, other))["new_products"] == 1
    saved = await snapshot(large)
    for sid, book in ((small, body), (large, other)):
        assert (await publish(sid, book))["unchanged_file"]
    assert original == await snapshot(small)
    changed = await publish(small, meter_book([b, (40, line, 3999)], True))
    assert changed["new_versions"] == 1 and changed["new_products"] == changed["new_offers"] == 0
    values = await snapshot(small)
    assert {r.price_without_vat for r in values.values()} == {3000, 3999}
    for k, r in values.items():
        prev = original[k]
        assert (r.id, r.product_id, r.facts) == (prev.id, prev.product_id, prev.facts)
    assert saved == await snapshot(large) and prior_offers == await snapshot(prior_id)
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.source_id == UUID(small))
            )
            == 5
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(price_lists)
                .where(price_lists.c.source_id == UUID(small))
            )
            == 2
        )


async def test_imp_pumps_publication_discount_history_and_distinct_articles(flow):
    from tests.test_imp_pumps import PROFILE, book

    client, container = flow
    _, source = await create_supplier(client, "Испытание индивидуального прайса IMP")
    sid = source["id"]
    ok(
        await client.patch(
            "/api/v1/sources/" + sid, json={"config": PROFILE, "full_catalog": False}
        )
    )

    async def publish(body):
        return await consume(container, ok(await upload(client, sid, body), 202)["id"])

    async def snapshot():
        async with container.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(
                        offers.c.id,
                        offers.c.source_item_key,
                        offers.c.product_id,
                        versions.c.price_with_vat,
                        versions.c.price_without_vat,
                        versions.c.valid_from,
                        versions.c.currency,
                        versions.c.discount_included,
                        versions.c.vat_rate,
                        versions.c.price_status,
                        versions.c.retail_price,
                        versions.c.source_terms,
                    )
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    body = book()
    initial = await publish(body)
    assert initial["status"] == "succeeded", initial["error"]
    assert initial["progress"]["new_offers"] == 8
    first = await snapshot()
    pump = first["9876543210"]
    assert pump.product_id != first["9876543210-1"].product_id
    assert len(first) == 8 and "444000" not in first
    assert pump.price_without_vat == 5103 and pump.price_with_vat == Decimal("6123.60")
    assert pump.vat_rate == 20 and pump.discount_included and pump.retail_price is None
    assert pump.currency == "RUB" and pump.valid_from.isoformat() == "2025-03-04"
    assert first["Z-10"].price_status == first["Z-20"].price_status == "invalid"
    assert first["CL 100-50/4/1.0Z"].price_status == "on_request"
    assert first["NONE"].price_status == "missing"
    assert (await publish(body))["progress"]["new_versions"] == 0
    assert (await publish(book(caches={"J6": 1})))["status"] == "failed"
    assert (await snapshot()) == first
    changed = await publish(book(rate=96, discount=0.1, vat=12))
    assert changed["status"] == "succeeded" and changed["progress"]["new_offers"] == 0
    current = (await snapshot())["9876543210"]
    assert current.product_id == pump.product_id and current.id == pump.id
    assert current.price_without_vat == 7776 and current.price_with_vat == Decimal("8709.12")
    assert current.source_terms["discount_percent"] == "10"
    async with container.engine.connect() as conn:
        assert (
            await conn.scalar(
                select(func.count()).select_from(versions).where(versions.c.offer_id == pump.id)
            )
            == 2
        )


@pytest.mark.asyncio
async def test_equipment_matrix_reparse_and_selection(flow, monkeypatch):
    from datetime import date

    from openpyxl import Workbook

    from app.domain.energy_request import request
    from app.domain.specification_candidates import search_terms
    from app.domain.specification_prices import choose_price
    from app.domain.structured_matching import evaluate
    from app.infrastructure.sources.energy import EnergyParser

    client, c = flow
    before = await c.catalog.totals()
    _, source = await create_supplier(client, "Тестовая матрица")
    ok(
        await client.patch(
            "/api/v1/sources/" + source["id"],
            json={"config": {"parser": "energotehnomash_xlsx"}, "full_catalog": False},
        )
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "РК сталь 350С"
    for addr, v in {
        "A1": "Прайс-лист с 02.03.2026",
        "H2": 30,
        "A3": "Клапаны регулирующие с ЭИМ",
        "A4": "Сталь 25Л, пар до 350С",
        "C4": "Цена за ед., руб с НДС",
        "C6": 40,
        "D6": 32,
        "E6": 50,
        "C7": 1000,
        "D7": 2000,
        "E7": 3000,
        "A8": "Трехпозиционные, 220В",
        "B8": "LEA-2500-9",
        "C8": 700,
        "D8": 1400,
        "A9": "Дилерская скидка - 30%",
    }.items():
        sheet[addr] = v
    sheet.row_dimensions[7].hidden = True
    buf = BytesIO()
    book.save(buf)

    async def publish():
        job = await consume(c, ok(await upload(client, source["id"], buf.getvalue()), 202)["id"])
        assert job["status"] == "succeeded", job["error"]
        return job["progress"]

    async def snapshot():
        async with c.engine.connect() as conn:
            return set(
                (
                    await conn.execute(
                        select(
                            offers.c.source_item_key,
                            offers.c.id,
                            offers.c.product_id,
                            offers.c.current_version_id,
                        ).where(offers.c.source_id == UUID(source["id"]))
                    )
                ).all()
            )

    assert (await publish())["new_offers"] == 2
    original = await snapshot()
    assert len(original) == 2 and (await publish())["unchanged_file"]
    monkeypatch.setattr(EnergyParser, "version", "energotehnomash-v2-test")
    stats = await publish()
    assert (
        stats["unchanged_prices"] == 2
        and stats["new_versions"] == 0
        and await snapshot() == original
    )
    assert (await c.catalog.totals())["suppliers"] == before["suppliers"] + 1
    query = (
        "Клапан регулирующий Энерготехномаш Ду40, сталь 25Л, пар до 350 °C, с приводом LEA-2500-9"
    )
    for text, expected in [
        (query, "exact"),
        (query + ", Kvy=25", "preliminary"),
        (query.replace("Ду40", "Ду50"), None),
        (query.replace("пар", "вода"), None),
        (query.replace("350", "150"), None),
    ]:
        row = dict(name=text, brand="", article="", note="", quantity="1", unit="шт")
        facts = request(row)[1]
        ids = (await c.spec_catalog.additional_candidates({"1": search_terms(row, facts)}))["1"]
        cards = await c.spec_catalog.cards(ids, structured=True)
        choice, diag = evaluate(row, dict(verified=facts), [(i, None) for i in ids], cards)
        if expected is None:
            assert not choice
            continue
        assert choice, diag
        valid = {o["id"]: o for r in diag for o in r["offers"] if o["accepted"]}
        prices, rules = await c.spec_catalog.commercial([choice[0]])
        estimates = [
            o | dict(technical_match=valid[str(o["offer_id"])])
            for o in prices[choice[0]]
            if str(o["offer_id"]) in valid
        ]
        for mode, amount in [("with_vat", "700"), ("without_vat", "573.77")]:
            picked = choose_price(
                row,
                estimates,
                rules,
                dict(
                    tax_comparison_mode=mode,
                    date=date(2026, 12, 15),
                    comparison_currency="RUB",
                    quote_errors={},
                ),
            )
            assert picked and picked["match_status"] == expected
            assert Decimal(picked["purchase_price"]).quantize(Decimal("0.01")) == Decimal(amount)


@pytest.mark.asyncio
async def test_automatic_source_updates(flow, xlsx, monkeypatch):
    client, c = flow
    _, src = await create_supplier(client, "Проверка кода")
    sid = src["id"]

    def book(day, article, price, *, more=False, duplicate=False):
        rows = [
            [f"Прайс {day:02d}.12.2026"],
            ["ЕНС", "Наименование", "Артикул", "Цена с НДС", "Ед. изм."],
        ]
        for j in range(1, 11):
            number = j if day == 1 or j != 10 else 11
            code = article if j == 1 else ("X2" if more and j == 2 else f"A{number}")
            rows.append(
                [
                    f"{number:03d}",
                    f"Деталь {sid[:6]} {code}",
                    code,
                    price if j == 1 else (200 if day > 1 and j == 2 else j),
                    "шт.",
                ]
            )
        if duplicate:
            rows.append(["001", "Другой вариант", "X08", 515, "шт."])
        return xlsx(rows)

    async def publish(doc):
        job = ok(await upload(client, sid, doc), 202)
        return await consume(c, job["id"])

    async def active():
        async with c.engine.connect() as conn:
            return {
                r.source_item_key: r
                for r in await conn.execute(
                    select(offers, versions.c.price_with_vat)
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(offers.c.source_id == UUID(sid))
                )
            }

    assert (await publish(book(1, "A1", 100)))["status"] == "succeeded"
    old = (await active())["001"]
    document = book(2, "B1", 110, more=True)
    with monkeypatch.context() as patch:

        async def fail(*args, **kwargs):
            raise SourceFormatError("Сбой записи")

        patch.setattr(c.import_store.publisher, "apply_batch", fail)
        assert (await publish(document))["error"] == "Сбой записи"
    assert (await active())["001"] == old
    stats = (await publish(document))["progress"]
    assert stats["conflicts"] == 0 and stats["published_codes"] == 10
    current = await active()
    assert not current["010"].is_available_in_source
    item = current["001"]
    assert item.id == old.id and item.product_id == old.product_id
    assert (
        item.supplier_article == "B1" and item.is_available_in_source and item.price_with_vat == 110
    )
    assert (await publish(document))["progress"]["unchanged_file"]
    assert (await active())["001"] == item
    assert (await publish(book(1, "A1", 100)))["status"] == "failed"
    assert (await publish(book(3, "B2", 210, duplicate=True)))["progress"][
        "duplicate_selections"
    ] == 1
    item = (await active())["001"]
    assert (item.id, item.product_id, item.supplier_article, item.price_with_vat) == (
        old.id,
        old.product_id,
        "X08",
        515,
    )
    assert (await client.get("/prices/review")).status_code == 404
    assert "Позиции на проверке" not in (await client.get("/prices")).text
    async with c.engine.connect() as conn:
        assert not await conn.scalar(
            select(source_conflicts.c.id).where(source_conflicts.c.source_id == UUID(sid))
        )
        assert await conn.scalar(
            select(operations.c.id).where(
                operations.c.source_id == UUID(sid), operations.c.action == "source_duplicate"
            )
        )
        assert (
            await conn.scalar(select(products.c.name).where(products.c.id == item.product_id))
            == "Другой вариант"
        )
        assert (
            await conn.scalar(
                select(func.count())
                .select_from(observations)
                .where(observations.c.offer_id == old.id)
            )
            == 4
        )
    assert ok(await client.get("/api/v1/products", params={"q": "X08"}))["total"] >= 1


@pytest.mark.asyncio
async def test_shared_product_and_search(flow, xlsx):
    """Два источника одного продавца, три разных продавца и смена размера на общей карточке."""
    from app.infrastructure.database.schema import suppliers

    client, c = flow
    tag = "Z" + uuid4().hex[:8]
    a, one = await create_supplier(client, "А" + tag)
    b, two = await create_supplier(client, "Б" + tag)
    d, three = await create_supplier(client, "В" + tag)
    extra = ok(
        await client.post(
            f"/api/v1/suppliers/{a['id']}/sources", json={"code": "second", "name": "Вторая серия"}
        ),
        201,
    )

    async def send(source, length=80, title="", price=25):
        data = xlsx(
            [
                [
                    "ЕНС",
                    "Наименование",
                    "Артикул",
                    "Бренд",
                    "Производитель",
                    "Цена с НДС",
                    "Ед. изм.",
                ],
                [
                    "001",
                    f"Болт М20×{length} {tag} {title}".strip(),
                    tag + "B",
                    tag,
                    tag,
                    price,
                    "шт.",
                ],
                ["002", f"Гайка {tag}", tag + "X", tag, tag, price, "шт."],
            ]
        )
        job = await consume(c, ok(await upload(client, source["id"], data), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")
        async with c.engine.connect() as conn:
            return (
                await conn.execute(
                    select(
                        offers,
                        products.c.name,
                        products.c.manufacturer_id,
                        versions.c.price_with_vat,
                    )
                    .join(products, products.c.id == offers.c.product_id)
                    .join(versions, versions.c.id == offers.c.current_version_id)
                    .where(
                        offers.c.source_id == UUID(source["id"]), offers.c.source_item_key == "001"
                    )
                )
            ).one()

    async def count(n, **filters):
        params = dict(q=tag, multi_supplier=1, size=1, **filters)
        data = ok(await client.get("/api/v1/products", params=params))
        assert data["total"] == n and len(data["items"]) == min(n, 1), data
        page = await client.get("/", params=params)
        assert f"Найдено товаров · {n}<" in page.text
        if n > 1:
            page2 = ok(await client.get("/api/v1/products", params=dict(params, page=2)))
            assert page2["total"] == n and page2["items"][0]["id"] != data["items"][0]["id"]

    await count(0)
    original = await send(one)
    await count(0)
    other = await send(two, price=50)
    assert original.product_id == other.product_id and original.id != other.id
    assert original.manufacturer_id
    await count(2, source=one["id"], supplier=a["id"], maker=original.manufacturer_id)
    changed = await send(one, title="оцинкованный", price=30)
    assert changed.product_id == original.product_id
    updated = await send(one, length=100, price=100)
    assert updated.id == original.id and updated.product_id != original.product_id
    assert "100" in updated.name and updated.price_with_vat == 100
    await count(1, source=one["id"])
    async with c.engine.connect() as conn:
        assert (
            await conn.scalar(select(products.c.name).where(products.c.id == other.product_id))
            == other.name
        )
        assert await conn.scalar(
            select(observations.c.id).where(
                observations.c.offer_id == updated.id,
                observations.c.original_payload["_previous_product_id"].astext
                == str(other.product_id),
            )
        )
    await send(extra, length=100)
    await count(1)
    await send(three, length=100)
    await count(2, supplier=a["id"])
    await count(1, supplier=b["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(suppliers).where(suppliers.c.id == UUID(d["id"])).values(archived_at=func.now())
        )
    await count(1)
    await count(0, source=three["id"])
    async with c.engine.begin() as conn:
        await conn.execute(
            update(offers)
            .where(offers.c.supplier_id == UUID(b["id"]))
            .values(is_available_in_source=False)
        )
    await count(0)


@pytest.mark.asyncio
async def test_recover_and_resume_source_rows(flow, xlsx, monkeypatch):
    from app.domain.catalog import fingerprint, json_value
    from app.infrastructure.database.conflict_review import apply_source_updates
    from app.infrastructure.database.source_conflicts import item_key

    client, c = flow
    _, src = await create_supplier(client, "Восстановление")
    sid = UUID(src["id"])
    tag = uuid4().hex[:8]

    async def upload_price(day, n=3):
        doc = xlsx(
            [
                [f"Прайс {day:02d}.12.2026"],
                ["ЕНС", "Наименование", "Артикул", "Цена с НДС", "Ед. изм."],
                *[
                    [f"0{i}", f"Изделие {tag} {i} {day}", f"{tag}-{i}-{day}", i + day, "шт."]
                    for i in range(1, n + 1)
                ],
            ]
        )
        job = await consume(c, ok(await upload(client, str(sid), doc), 202)["id"])
        assert job["status"] == "succeeded", job.get("error")
        return UUID(job["progress"]["price_list_id"])

    await upload_price(1)
    async with c.engine.begin() as conn:
        old_id = await conn.scalar(
            select(offers.c.product_id).where(
                offers.c.source_id == sid, offers.c.source_item_key == "01"
            )
        )
        await conn.execute(
            insert(mappings).values(
                id=uuid4(),
                product_id=old_id,
                onec_guid=uuid4(),
                mapping_method="manual",
                confirmed_by="test",
                evidence={"code": "01"},
            )
        )
    ok(
        await client.post(
            "/api/v1/agreements",
            json={
                "supplier_id": src["supplier_id"],
                "name": "Старое изделие",
                "rules": [
                    {
                        "discount_type": "percentage",
                        "discount_value": "5",
                        "scopes": [{"product_id": str(old_id)}],
                    }
                ],
            },
        ),
        201,
    )
    store = c.import_store
    original = store.publisher.publish

    async def legacy(conn, source, parsed, pid, previous):
        for row in parsed.rows:
            key = item_key(row)
            old = (
                await conn.execute(
                    select(offers).where(offers.c.source_id == sid, offers.c.source_item_key == key)
                )
            ).one()
            version = old.current_version_id
            row["values"].update(model="Новая серия", unit="м", pack_quantity="12")
            if key == "02":
                row["values"]["is_available_in_source"] = False
            evidence = json_value(
                dict(
                    rows=[row],
                    source_revision=source["revision"],
                    before=dict(version_id=version, product_id=old.product_id),
                )
            )
            sign = fingerprint(
                [version, old.product_id, [dict(row, row=None, primary=None)], source["revision"]]
            )
            await conn.execute(
                insert(source_conflicts).values(
                    id=uuid4(),
                    revision=uuid4(),
                    offer_id=old.id,
                    product_id=old.product_id,
                    version_id=version,
                    source_id=sid,
                    source_item_key=key,
                    fingerprint=sign,
                    evidence=evidence,
                    price_list_id=pid,
                )
            )
        await conn.execute(
            update(offers).where(offers.c.source_id == sid).values(is_available_in_source=False)
        )
        return {
            **parsed.counts,
            "conflicts": 3,
            "unique_codes": 3,
            "published_codes": 0,
            "pending_conflicts": 3,
        }

    with monkeypatch.context() as patch:
        patch.setattr(store.publisher, "publish", legacy)
        pid = await upload_price(2)

    async def fail(*args):
        await original(*args)
        raise Conflict("Отказ после применения")

    with monkeypatch.context() as patch:
        patch.setattr(store.publisher, "publish", fail)
        with pytest.raises(Conflict, match="Отказ после"):
            await apply_source_updates(store, 1)
    outcome = await apply_source_updates(store, 2)
    assert outcome["applied"] == 3 and outcome["new_versions"] == 3 and outcome["new_offers"] == 0
    assert (await apply_source_updates(store, 1))["new_versions"] == 0
    async with c.engine.connect() as conn:
        summary = await conn.scalar(select(price_lists.c.summary).where(price_lists.c.id == pid))
        assert (
            summary["conflicts"] == 3
            and summary["pending_conflicts"] == 0
            and summary["auto_applied"] == 3
        )
        result = (
            await conn.execute(
                select(
                    offers,
                    versions.c.price_unit,
                    versions.c.pack_quantity,
                    products.c.attributes,
                    source_conflicts.c.product_id.label("old_card"),
                    source_conflicts.c.offer_id.label("old_offer"),
                )
                .join_from(offers, versions, versions.c.id == offers.c.current_version_id)
                .join(products, products.c.id == offers.c.product_id)
                .join(source_conflicts, source_conflicts.c.result_offer_id == offers.c.id)
                .where(offers.c.source_id == sid)
            )
        ).all()
        assert len(result) == 3
        for row in result:
            assert row.old_card == row.product_id and row.old_offer == row.id
            assert row.is_available_in_source == (row.source_item_key != "02")
            assert (
                row.price_unit == "м"
                and row.pack_quantity == 12
                and row.attributes["model"] == "Новая серия"
            )

        assert await conn.scalar(
            select(mappings.c.revoked_at).where(mappings.c.product_id == old_id)
        )
        assert await conn.scalar(select(scopes.c.retired_at).where(scopes.c.product_id == old_id))
    # В новой частичной публикации первый код заменён, остальные ждут применения принятого файла.
    ok(await client.patch(f"/api/v1/sources/{sid}", json={"full_catalog": False}))
    with monkeypatch.context() as patch:
        patch.setattr(store.publisher, "publish", legacy)
        previous = await upload_price(3)
    await upload_price(4, n=1)
    assert (await apply_source_updates(store, 2))["applied"] == 2
    async with c.engine.connect() as conn:
        statuses = dict(
            (
                await conn.execute(
                    select(source_conflicts.c.source_item_key, source_conflicts.c.decision).where(
                        source_conflicts.c.price_list_id == previous
                    )
                )
            ).all()
        )
        assert statuses == {"01": "superseded", "02": "applied", "03": "applied"}
        assert (
            await conn.scalar(
                select(offers.c.supplier_article).where(
                    offers.c.source_id == sid, offers.c.source_item_key == "01"
                )
            )
            == f"{tag}-1-4"
        )
    await upload_price(5, n=1)
    async with c.engine.connect() as conn:
        assert await conn.scalar(
            select(offers.c.is_available_in_source).where(
                offers.c.source_id == sid, offers.c.source_item_key == "03"
            )
        )
