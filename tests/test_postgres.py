# tests/test_postgres.py
"""Сквозные операции HTTP над отдельной тестовой PostgreSQL."""

import os
import re
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, update

from app.application.source_ports import SourceFormatError
from app.infrastructure.database.schema import jobs, observations, offers, versions
from app.main import create_app

pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT"),
    reason="Нужна отдельная PostgreSQL procurement_quality с применёнными миграциями",
)


@pytest.fixture
async def flow(settings):
    settings.postgres_port = int(os.environ["PPC_TEST_POSTGRES_PORT"])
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
        await container.import_price.execute(job, source, container.jobs.progress)
    except SourceFormatError as error:
        await container.import_store.finish(job, error=str(error))
    await container.import_store.rotate(source["id"])
    return await container.jobs.get(job["id"])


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
