# tests/test_audit_impact.py
"""Контроль суммы исходных партий, неполных снимков и пересечения групп риска."""

import json
import os
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func

from app.infrastructure.database.matching_audit.impact import _compare, _read, impact
from app.infrastructure.database.schema import jobs, mappings, products, suppliers
from tests.test_active_catalog import _add, _offer, _series
from tests.test_fiztech_postgres import db as db


def _priced(product, offer, amount, **values):
    return dict(
        product_id=product,
        offer_id=offer,
        total=amount,
        currency="RUB",
        purchase_price="9999999",
        **values,
    )


def test_frozen_budget_without_double_counting_or_price_reconstruction():
    rows = [
        dict(automatic=_priced("a", "1", "710.01"), choices=[dict(product_id="b")]),
        dict(automatic=_priced("other", "2", "88.80"), choices=[dict(product_id="a")] * 2),
        dict(automatic=_priced("other", "3", "0.19", status="reference"), choices=[]),
        dict(automatic=dict(product_id="a", total=None), choices=[]),
    ]
    job = dict(priced=3, budget_total="799", currency="RUB")
    before = deepcopy(rows)
    stats = _compare(rows, job, {"a"}, {"b"}, {"1": "a", "3": "b"})
    assert rows == before
    assert stats["rows_at_risk"] == 4 and stats["selected_at_risk"] == 3
    assert stats["alternatives_only"] == 1 and stats["both_rows"] == 1
    assert stats["split_rows"] == 3 and stats["merge_rows"] == 2
    assert stats["inactive_selected"] == 1 and stats["references"] == 1
    assert stats["amount_at_risk"] == "710.20" and stats["budget_if_excluded"] == "88.80"
    assert stats["priced_at_risk"] == 2 and stats["priced_if_excluded"] == 1
    for wrong in [dict(currency="EUR"), dict(priced=2), dict(budget_total="800")]:
        with pytest.raises(ValueError):
            _compare(rows, job | wrong, set(), set(), {})


def test_original_snapshot_before_decisions(tmp_path):
    ident, folder = uuid4(), uuid4()
    job = dict(id=ident, folder=str(folder))
    path = tmp_path / str(ident) / str(folder)
    path.mkdir(parents=True)
    price = dict(product_id="new", automatic_pricing={"product_id": "initial"})
    entry = dict(items=[dict(pricing=price)])
    (path / "result.json").write_text(json.dumps(entry), encoding="utf-8")
    rows, source = _read(tmp_path, job, 1)
    assert rows[0]["automatic"]["product_id"] == "initial" and source == "result.json"
    (path / "choices.json").write_text(json.dumps(rows), encoding="utf-8")
    assert _read(tmp_path, job, 1) == (rows, "choices.json")
    with pytest.raises(ValueError):
        _read(tmp_path, job, 2)
    with pytest.raises(ValueError):
        _read(tmp_path, dict(job, folder="../outside"), 1)


@pytest.mark.skipif(not os.getenv("PPC_TEST_POSTGRES_PORT"), reason="Нужна отдельная PostgreSQL")
async def test_specification_and_mapping_counts_in_isolated_database(db, monkeypatch, tmp_path):
    _, conn = db
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    pid = await _add(conn, products, name="Изделие", identity_key=uuid4().hex, attributes={})
    sid = await _add(conn, suppliers, name="Тест", slug=uuid4().hex)
    oid = await _offer(conn, await _series(conn, sid), pid, 300)
    for revoked in (None, func.now()):
        await _add(
            conn,
            mappings,
            product_id=pid,
            onec_guid=uuid4(),
            mapping_method="manual",
            confirmed_by="operator",
            evidence={},
            revoked_at=revoked,
        )
    token = str(uuid4())
    ident = await _add(
        conn,
        jobs,
        kind="spec_pricing",
        actor="test",
        status="succeeded",
        filename="spec_test_2.xlsx",
        finished_at=datetime.now(UTC),
        progress=dict(total=75, priced=1, currency="RUB", budget_total="20", result_path=token),
    )
    path = tmp_path / "specifications" / str(ident) / token
    path.mkdir(parents=True)
    rows = [dict(automatic=_priced(str(uuid4()), oid, "20"), choices=[], name="Секретная строка")]
    rows.extend(dict(automatic=dict(total=None), choices=[]) for _ in range(74))
    (path / "choices.json").write_text(json.dumps(rows), encoding="utf-8")
    findings = await impact(conn, {str(pid)}, {str(pid)})
    result = findings["specifications"]["75"]
    assert result["selected_at_risk"] == result["both_rows"] == 1
    assert result["amount_at_risk"] == "20"
    assert findings["onec"]["union"] == dict(
        links=1, revoked=1, products=1, candidates=0, order_lines=0
    )
    assert findings["onec"]["splits"] == findings["onec"]["merges"]
    raw = json.dumps(findings, ensure_ascii=False)
    assert str(pid) not in raw and str(UUID(oid)) not in raw and "Секретная" not in raw
