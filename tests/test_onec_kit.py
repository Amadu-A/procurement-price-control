# tests/test_onec_kit.py
"""Исполняемые примеры 1С, видимость тарифов и совместимость API v1."""

import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from app.domain.specification_offers import safe_url
from app.domain.specification_review import (
    InvalidSelection,
    choice,
    initial,
    make_registry,
    present,
)
from app.main import create_app
from app.presentation.onec_contract import (
    Accepted,
    Job,
    MapperDocument,
    PricedDocument,
    Problem,
    Review,
)
from app.presentation.onec_examples import demonstration
from app.presentation.specification_pricing_api import FinalApproval, Selection

BASE = "/api/v1/specification-pricing"


def test_api_v1_contract(settings):
    schema = create_app(settings).openapi()
    models = schema["components"]["schemas"]
    for path, method, status, name in (
        ("/import-json", "post", 202, "Accepted"),
        ("/{job_id}", "get", 200, "Job"),
        ("/{job_id}/review", "get", 200, "Review"),
        ("/{job_id}/cancel", "post", 200, "Job"),
        ("/{job_id}/selection", "patch", 200, "Review"),
        ("/{job_id}/approve", "post", 200, "Review"),
        ("/{job_id}/result.json", "get", 200, "PricedDocument"),
    ):
        route = schema["paths"][BASE + path][method]
        assert route["security"] == [{"OneCKey": []}]
        responses = route["responses"]
        assert {"401", "403", "404", "409", "410", "413", "422", "429", "503"} <= responses.keys()
        assert (
            responses[str(status)]["content"]["application/json"]["schema"]["$ref"]
            == "#/components/schemas/" + name
        )
    for model, key in (("ReviewRow", "choices"), ("Pricing", "offers")):
        field = models[model]["properties"][key]
        assert key in models[model]["required"] and field["maxItems"] == 3
        assert field["items"]["$ref"] == "#/components/schemas/Offer"
    for model, fields, kind in (
        (
            "Offer",
            "product_id product_name product_article product_mpn supplier_id supplier_name supplier_sku offer_id offer_version_id product_card_url offer_url source_url web_offer_url price_type source_type price_date purchase_price raw_price raw_unit supplier_unit supplier_quantity currency vat_basis vat_rate source_unit source_unit_price effective_unit_price total pack_size actual_quantity excess_quantity quantity_note reason calculation_error",
            "string?",
        ),
        (
            "Offer",
            "manual_only selectable is_estimated order_allowed requires_confirmation",
            "boolean",
        ),
        ("Offer", "match_status pricing_eligibility status", "string"),
        ("Offer", "warnings differences", "array"),
        (
            "Pricing",
            "total source_unit_price purchase_price effective_unit_price offer_id",
            "string?",
        ),
        ("ReviewRow", "selected_offer_id", "string?"),
        ("ReviewRow", "row_id", "string"),
        ("Selection", "row_id action", "string"),
        ("Selection", "revision", "integer"),
        ("Job", "ready", "boolean"),
        ("Job", "approval_status", "string?"),
        ("Job", "revision", "integer?"),
        ("Review", "revision", "integer"),
    ):
        for key in fields.split():
            assert key in models[model]["required"]
            definition = models[model]["properties"][key]
            types = {t["type"] for t in definition.get("anyOf", [definition])}
            assert types == ({kind[:-1], "null"} if kind.endswith("?") else {kind})


@pytest.mark.parametrize(
    ("prices", "mapper", "price_host", "mapper_host"),
    [
        (
            "http://192.168.55.3:8094",
            "http://192.168.55.3:8087",
            '"192.168.55.3", 8094, "", "http"',
            '"192.168.55.3", 8087, "", "http"',
        ),
        (
            "https://prices.example:8443",
            "http://mapper.example:8007",
            '"prices.example", 8443, "", "https"',
            '"mapper.example", 8007, "", "http"',
        ),
        (
            "http://cost.example",
            "https://json.example",
            '"cost.example", 80, "", "http"',
            '"json.example", 443, "", "https"',
        ),
    ],
)
def test_independent_connection_settings(settings, prices, mapper, price_host, mapper_host):
    settings.app_public_origin = prices
    settings.onec_mapper_origin = mapper
    with TestClient(create_app(settings), base_url="http://untrusted.invalid") as client:
        response = client.get("/onec/pricing.zip")
        assert "no-store" in response.headers["cache-control"]
        panel = client.get("/specification-pricing").text
        schema = client.get("/openapi.json").json()
    with ZipFile(BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert (manifest["origin"], manifest["mapper_origin"]) == (prices, mapper)
        assert "/onec/pricing.zip?v=" + manifest["git_sha"] in panel
        intro = archive.read("README.md").decode()
        module = archive.read("bsl/pricing.bsl").decode()
        assert module.count("ВызватьHTTPМетод(") == 1
        assert module.count("Новый HTTPСоединение(") == 2
        assert "СертификатыУдостоверяющихЦентровОС" in module
        assert "192.168.55.3" not in module
        connection = archive.read("examples/connection.bsl").decode()
        for name, host in [("Цен", price_host), ("Mapper", mapper_host)]:
            line = f"Адрес{name} = ЦеныСервер.АдресСервиса({host});"
            assert line in intro and line in connection
        for text in [intro, panel, schema["paths"][BASE + "/import-json"]["post"]["description"]]:
            assert prices + BASE in text and mapper + "/api/v1/specifications" in text
            assert "untrusted.invalid" not in text
        for name in archive.namelist():
            content = archive.read(name).decode()
            assert "prices.example.org" not in content
            assert "только по HTTPS" not in content
            assert "Не передавайте ключ по HTTP" not in content
        raw = json.loads(archive.read("examples/basic/automatic.json"))
        assert raw["items"][0]["pricing"]["offer_url"].startswith(prices + "/?")
        assert (
            raw
            == schema["paths"][BASE + "/{job_id}/result.json"]["get"]["responses"]["200"][
                "content"
            ]["application/json"]["examples"]["automatic"]["value"]
        )
        review = json.loads(archive.read("examples/04-review.json"))
        assert review["rows"][0]["choices"][0]["product_card_url"].startswith(prices + "/?")


def test_package_replays_real_contract(settings):
    with TestClient(create_app(settings)) as client:
        response = client.get("/onec/pricing.zip")
        assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
        schema = client.get("/openapi.json").json()
    with ZipFile(BytesIO(response.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert set(archive.namelist()) == set(manifest["sha256"]) | {"manifest.json"}
        for path, digest in manifest["sha256"].items():
            data = archive.read(path)
            assert sha256(data).hexdigest() == digest
            assert settings.onec_api_key.get_secret_value().encode() not in data
        assert json.loads(archive.read("openapi.json")) == schema
        assert {k for k in archive.namelist() if k.startswith("bsl/")} == {
            f"bsl/{name}.bsl" for name in ("pricing", "links", "form", "demo")
        }
        module = archive.read("bsl/pricing.bsl").decode()
        assert "Idempotency-Key" in module and "web_mode" not in module
        assert module.index('Поле(О.Интернет,"status") = "paused" И Не') < module.index(
            'Статус = "succeeded"'
        )
        assert 'О.Ожидание = "Опрос"' in module and "О.Попытки >= 4" in module
        for stage in ("running", "paused", "ready"):
            status = Job.model_validate_json(archive.read("examples/web-" + stage + ".json"))
            assert status.ready == status.web_complete == (stage == "ready")
            assert status.web["processed"] <= status.web["total"] == 2
            assert status.web["skipped"] == 3
            if stage == "paused":
                assert status.web["paused"] and status.web["retry_at"]
                assert not status.available_versions and status.revision == 0
        assert "ЗначениеЦены(" not in archive.read("bsl/demo.bsl").decode()
        files = {
            k: json.loads(archive.read("examples/" + k + ".json"))
            for k in demonstration(settings.catalog_origin)
        }
    assert files == demonstration(settings.catalog_origin)
    MapperDocument.model_validate(files["01-request"])
    Accepted.model_validate(files["02-accepted"])
    for name in ("03-ready", "13-status"):
        Job.model_validate(files[name])
    for name in ("terms-409", "stale-409"):
        Problem.model_validate(files[name])
    rows = {}
    revision = 0

    def snapshot(key):
        doc = files[key]
        PricedDocument.model_validate(doc)
        for i, item in enumerate(doc["items"]):
            current = item.pop("pricing")
            row = rows[str(i)]
            assert current["revision"] == revision and current["row_id"] == str(i)
            assert current["offers"] == row["choices"]
            assert current["offer_id"] == row["selected_offer_id"]
            assert "variants" not in current and "choices" not in current
            if row["selected_offer_id"]:
                assert row["choices"][0]["offer_id"] == row["selected_offer_id"]
        summary = doc.pop("pricing_summary")
        assert doc == files["01-request"]
        return summary["budget_total"]

    def receive(key):
        view = files[key]
        Review.model_validate(view)
        assert view["job_id"] == files["02-accepted"]["job_id"]
        assert view["revision"] == revision
        rows.update({r["row_id"]: r for r in view["rows"]})

    receive("04-review")
    assert snapshot("05-automatic") == "10000.00"
    assert [len(r["choices"]) for r in rows.values()] == [3, 0, 0, 2, 1]
    cable = rows["0"]["choices"]
    assert (
        len({v["supplier_id"] for v in cable}) == 3 and len({v["product_id"] for v in cable}) == 1
    )
    assert len({v["source_url"] for v in cable}) == 3
    for prefix in ("06-switch", "07-clear", "08-reset", "09-raw", "10-reference"):
        request = Selection.model_validate(files[prefix + "-request"])
        assert request.revision == revision
        if request.action == "select":
            assert any(
                o["offer_id"] == str(request.offer_id) and o["selectable"]
                for o in rows[request.row_id]["choices"]
            )
        revision += 1
        receive(prefix + "-response")
        if prefix == "09-raw":
            selected = rows["3"]["choices"][0]
            assert (
                selected["total"] is selected["source_unit_price"] is selected["source_url"] is None
            )
            assert selected["raw_price"] == "950.00" and selected["raw_unit"] == "упак"
        if prefix == "07-clear":
            assert rows["0"]["selected_offer_id"] is None and len(rows["0"]["choices"]) == 3
    assert rows["4"]["selected_offer_id"] is None
    assert snapshot("11-current") == "10700.00"
    assert revision == FinalApproval.model_validate(files["12-approve"]).revision
    assert (
        FinalApproval.model_validate(files["terms-confirm"]).confirmation
        == files["terms-409"]["confirmation"]
    )
    revision += 1
    receive("13-approved-review")
    assert snapshot("14-approved") == "10700.00"
    assert not any(v["selectable"] for r in rows.values() for v in r["choices"])


def test_nearest_with_or_without_valid_tariff(settings):
    files = demonstration(settings.catalog_origin)
    item = files["05-automatic"]["items"][3]
    price = item["pricing"]
    v = dict(price["offers"][0], technical_key="test", selectable=False)
    for reason in (
        {"offer_version_id": None},
        {"refresh_status": "withdrawn"},
        {"offer_id": None},
        {},
    ):
        price.update(variants=[dict(v, **reason)] * 2, nearest=dict(v, **reason))
        row = make_registry(dict(items=[item]), [2])[0]
        view = present(row, initial())
        if reason:
            assert not view["choices"]
            if reason.get("refresh_status") == "withdrawn":
                assert view["nearest"] is None and view["display_offer"] is None
            else:
                assert not view["nearest"]["selectable"]
                assert "offer_id" not in view["nearest"]
            with pytest.raises(InvalidSelection):
                choice(row, v["offer_id"])
        else:
            assert len(view["choices"]) == 1 and view["nearest"] is None
            assert view["choices"][0]["manual_only"] and view["choices"][0]["selectable"]


@pytest.mark.parametrize(
    "link",
    [
        "https://example.org/",
        "javascript:alert(1)",
        "https://u@h/path",
        "https://seller.example/product?access_token=x",
        "https://bad:bad/123",
    ],
)
def test_links_are_scoped_to_products(link):
    assert safe_url(link) is None
