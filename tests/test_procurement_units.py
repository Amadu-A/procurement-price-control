# tests/test_procurement_units.py
"""Путь от строки книги до неизменяемого плана на отдельной БД procurement_quality."""

from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select, update

from app.domain.catalog import fingerprint
from app.infrastructure.database.schema import sessions, versions
from tests import test_postgres as pg
from tests.test_order_units import box_book
from tests.test_postgres import ok

pytestmark = pg.pytestmark
flow = pg.flow


async def test_box_allocation_and_immutable_confirmation(flow, xlsx):
    client, container = flow
    supplier = ok(
        await client.post(
            "/api/v1/suppliers",
            json=dict(
                name="Контроль упаковки", onec_guid=str(uuid4()), create_default_source=False
            ),
        ),
        201,
    )
    sid = supplier["id"]
    source = ok(
        await client.post(
            f"/api/v1/suppliers/{sid}/sources",
            json=dict(
                name="Трубки", code="tube", config=dict(parser="kflex_xlsx", structured_only=True)
            ),
        ),
        201,
    )
    job = ok(await pg.upload(client, source["id"], box_book(xlsx)), 202)
    result = await pg.consume(container, job["id"])
    assert result["status"] == "succeeded", result.get("error")
    products = ok(await client.get("/api/v1/products", params=dict(q="R06006214403")))["items"]
    product = products[0]["id"]
    guid = str(uuid4())
    ok(
        await client.post(
            "/api/v1/product-mappings",
            json=dict(product_id=product, onec_guid=guid, evidence="Контроль единиц"),
        ),
        201,
    )
    request = dict(
        external_need_id=str(uuid4()),
        external_revision="1",
        organization_guid=str(uuid4()),
        items=[dict(external_line_id="1", name="Трубка", onec_guid=guid, quantity="53", unit="м")],
    )
    ident = ok(await client.post("/api/v1/procurements", json=request), 201)["id"]
    path = "/api/v1/procurements/" + ident
    matched = ok(await client.post(path + "/match"))
    selected = next(c for c in matched["items"][0]["candidates"] if c["supplier_id"] == sid)
    assert selected["match_status"] == "exact"
    vid = UUID(selected["offer_version_id"])
    async with container.engine.connect() as conn:
        original = (
            (await conn.execute(select(versions).where(versions.c.id == vid))).mappings().one()
        )
    assert original["pack_quantity"] == 52 and original["price_quantity"] == 1
    assert original["source_terms"]["package_conversion"]["quantity"] == "52"

    async def preview(revision, accept, *, unpaid=False):
        revision = ok(
            await client.put(
                path + "/allocations",
                json=dict(
                    revision=revision,
                    items=[
                        dict(candidate_id=selected["id"], quantity="53", excess_confirmed=accept)
                    ],
                ),
            )
        )["revision"]
        data = ok(
            await client.post(path + "/preview", json=dict(revision=revision, delivery={sid: "0"}))
        )
        line = data["plans"][0]["lines"][0]
        assert line["unit_code"] == "м"
        assert line["supplier_unit"] == line["price_unit"] == "коробка"
        assert line["conversion"]["source_unit"] == "м"
        assert [
            Decimal(line[k])
            for k in (
                "allocated_quantity",
                "purchase_quantity",
                "excess_quantity",
                "supplier_quantity",
                "pack_size",
                "source_price_quantity",
                "source_price",
                "goods_total",
            )
        ] == [53, 104, 51, 2, 52, 1, Decimal("2293.60"), Decimal("4587.20")]
        assert Decimal(line["unit_price"]) == Decimal("4587.20") / 104
        assert line["missing"] == (["Условия оплаты не указаны"] if unpaid else []) + (
            [] if accept else ["Подтвердите излишек упаковки"]
        )
        return dict(revision=revision, preview_hash=data["hash"]), line

    async def refused(body):
        assert (await client.post(path + "/confirm", json=body)).status_code == 409
        assert ok(await client.get(path + "/order-plans"))["plans"] == []

    unpaid, _ = await preview(matched["revision"], False, unpaid=True)
    await refused(unpaid)
    # В книге нет оплаты. Только для изолированного примера задаём известное условие.
    async with container.engine.begin() as conn:
        await conn.execute(
            update(versions).where(versions.c.id == vid).values(payment_terms="Предоплата")
        )
    first, line = await preview(unpaid["revision"], False)
    assert line["comparison_total"] is None
    await refused(first)
    approved, line = await preview(first["revision"], True)
    assert Decimal(line["comparison_total"]) == Decimal("4587.20")
    await refused(first)

    async def change(**values):
        # Имитируем изменение условий без смены UUID для проверки именно хеша снимка.
        async with container.engine.begin() as conn:
            await conn.execute(update(versions).where(versions.c.id == vid).values(**values))

    for changes in (
        dict(pack_quantity=51),
        dict(price_quantity=2),
        dict(price_with_vat=2222),
        dict(minimum_order_quantity=1),
    ):
        await change(**changes)
        await refused(approved)
        await change(**{k: original[k] for k in changes})

    async with container.engine.begin() as conn:
        key = sessions.c.id == UUID(ident)
        previous = await conn.scalar(select(sessions.c.preview).where(key))
        old = previous["plans"][0]["lines"][0]
        old.pop("conversion")
        old.update(purchase_quantity="53", goods_total="121560.80", excess_quantity="0")
        previous["hash"] = fingerprint(
            [
                previous["options"],
                {k: v for k, v in previous.items() if k not in ("options", "hash")},
            ]
        )
        await conn.execute(update(sessions).where(key).values(preview=previous))
    await refused({**approved, "preview_hash": previous["hash"]})
    data = ok(
        await client.post(
            path + "/preview", json=dict(revision=approved["revision"], delivery={sid: "0"})
        )
    )
    assert data["hash"] == approved["preview_hash"]
    response = ok(await client.post(path + "/confirm", json=approved))
    await change(price_with_vat=999)
    assert ok(await client.post(path + "/confirm", json=approved)) == response
    [plan] = ok(await client.get(path + "/order-plans"))["plans"]
    [saved] = plan["lines"]
    assert {k: saved[k] for k in line} == line
    assert Decimal(plan["snapshot"]["goods_total"]) == Decimal("4587.20")
