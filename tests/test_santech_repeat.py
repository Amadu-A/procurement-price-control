# tests/test_santech_repeat.py
"""Адресный повтор на синтетических предложениях, без сети, рабочей БД и вызовов shared."""

import asyncio
import json
import os
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.application.santech_repeat import read_result, repeat
from app.application.specification_name_matching import SearchUnavailable
from app.domain.catalog_enrichment import input_hash
from app.domain.characteristics import dictionary
from app.domain.santech_facts import SUPPLIER_VALIDATION_VERSION

SETTINGS = SimpleNamespace(spec_vlm_model="test", catalog_vlm_interval=0, catalog_vlm_timeout=1)
REVISION = "offline-gate"


def offer(n: int, title: str = "Термометр Дк80") -> dict:
    """Несколько самостоятельных предложений продавца с одной общей карточкой."""
    fields = dict(
        name=title,
        article=f"00{n}",
        brand="Тест",
        mpn=None,
        manufacturer=None,
        category=["Синтетика"],
        description="",
        catalog_name=title,
        structured=[],
    )
    return dict(
        offer_id=UUID(int=n),
        supplier_id=UUID(int=101),
        source_id=UUID(int=102),
        product_id=UUID(int=103),
        fields=fields,
        hash=input_hash({k: v for k, v in fields.items() if k != "catalog_name"}),
    )


class Store:
    """Ограниченные страницы, проверка доступности перед каждым пакетом."""

    def __init__(self, *pages):
        self.items = pages
        self.busy = AsyncMock(return_value=False)

    async def pages(self):
        for page in self.items:
            yield page


def entry(index: int, values=None) -> dict:
    return dict(row_id=index, characteristics=[] if values is None else values)


def response(*entries, cut: bool = False) -> dict:
    raw = json.dumps({"items": entries, "debug": "DO_NOT_RETAIN"})
    if cut:
        raw = raw.split('], "debug"')[0] + ',{"row_id":'
    return dict(
        content=raw,
        usage=dict(prompt_tokens=30, completion_tokens=7),
        finish="length" if cut else "stop",
    )


async def test_batch_across_pages_uses_only_offer_input_and_defers_to_live_work(tmp_path):
    a, b, c = offer(1), offer(2, "Манометр 0–10 бар"), offer(3, "ZZZ")
    store = Store([a], [b, c])
    store.busy.side_effect = [True, False, False]
    models = AsyncMock()
    models.extract_catalog.side_effect = [response(entry(1), entry(0)), response(entry(0))]
    result = await repeat(store, models, SETTINGS, tmp_path, 2, REVISION)
    assert result["status"] == "complete" and result["seen"] == result["written"] == 3
    assert result["busy_waits"] == 1 and store.busy.await_count == 3
    assert result["requests"] == 2 and result["sent"] == 3 and result["empty"] == 1
    assert result["prompt_tokens"] == 60 and result["completion_tokens"] == 14
    rows = models.extract_catalog.await_args_list[0].args[0]
    assert [r["article"] for r in rows] == ["001", "002"]
    assert all(r["catalog_name"] == r["name"] for r in rows)
    data = read_result(tmp_path, b, REVISION)
    assert data["hash"] == b["hash"] and data["input"] == b["fields"]
    for k in ("supplier_id", "source_id", "offer_id"):
        assert data[k] == str(b[k])
    assert data["model"] == "test"
    assert data["dictionary_version"] == dictionary().version
    assert data["dictionary_revision"] == dictionary().revision
    assert data["validation_version"] == SUPPLIER_VALIDATION_VERSION
    assert not data["incomplete"] and "extracted_at" in data
    values = {f["name"]: f["value"] for f in data["facts"]}
    assert (
        values["Тип изделия"] == "Манометр" and values["Верхний предел измерения давления"] == "1"
    )
    assert "Диаметр корпуса" not in values
    assert not read_result(tmp_path, c, REVISION)["facts"]
    files = list(tmp_path.rglob("*.json"))
    assert all("DO_NOT_RETAIN" not in p.read_text("utf-8") for p in files)
    if os.name == "posix":
        assert tmp_path.stat().st_mode & 0o777 == 0o700
        assert all(not p.stat().st_mode & 0o077 for p in files)


async def test_restart_reuses_exact_success_but_not_changed_inputs_or_revisions(tmp_path):
    a, b = offer(1), offer(2)
    models = AsyncMock()
    models.extract_catalog.side_effect = [response(entry(0)), asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await repeat(Store([a, b]), models, SETTINGS, tmp_path, 1, REVISION)
    assert read_result(tmp_path, a, REVISION)
    assert not read_result(tmp_path, b, REVISION)
    assert not read_result(tmp_path, a, "other")
    assert not read_result(tmp_path, dict(a, hash="other"), REVISION)
    assert not read_result(tmp_path, dict(a, supplier_id=UUID(int=202)), REVISION)
    assert not read_result(tmp_path, dict(a, source_id=UUID(int=203)), REVISION)
    assert not read_result(tmp_path, dict(a, offer_id=b["offer_id"]), REVISION)
    assert read_result(tmp_path, dict(a, product_id=UUID(int=222)), REVISION)
    changed = deepcopy(a)
    changed["fields"]["article"] = "009"
    assert not read_result(tmp_path, changed, REVISION)
    models = AsyncMock()
    models.extract_catalog.return_value = response(entry(0))
    result = await repeat(Store([a, b]), models, SETTINGS, tmp_path, 1, REVISION)
    assert result["written"] == 1 and result["reused"] == 1
    assert models.extract_catalog.await_args.args[0][0]["article"] == "002"
    result = await repeat(Store([a, b]), models, SETTINGS, tmp_path, 1, REVISION)
    assert result["requests"] == 0 and result["reused"] == 2
    result = await repeat(Store([changed, offer(3)]), models, SETTINGS, tmp_path, 1, REVISION)
    assert result["requests"] == 2 and result["seen"] == 2
    assert read_result(tmp_path, changed, REVISION)["input"]["article"] == "009"


async def test_only_absent_duplicate_and_malformed_rows_are_retried(tmp_path):
    offers = [offer(n) for n in range(1, 5)]
    models = AsyncMock()
    models.extract_catalog.side_effect = [
        response(entry(1), entry(0), entry(1), entry(3, [{}]), entry(50), cut=True),
        response(entry(1), entry(0)),
        response(entry(0)),
    ]
    result = await repeat(Store(offers), models, SETTINGS, tmp_path, 4, REVISION)
    assert result["requests"] == 3 and result["retries"] == 3 and result["complete"] == 4
    assert result["reasons"] == {"duplicate": 1, "missing": 1, "structure": 1}
    assert result["truncated"] == 1 and result["foreign_rows"] == 1
    retried = models.extract_catalog.await_args_list[1].args[0]
    assert [r["article"] for r in retried] == ["002", "003"]
    assert [r["row_id"] for r in retried] == [0, 1]
    assert models.extract_catalog.await_args_list[2].args[0][0]["article"] == "004"


async def test_unavailable_stops_before_next_batch_without_false_empty_results(tmp_path):
    a, b = offer(1), offer(2)
    models = AsyncMock()
    models.extract_catalog.side_effect = SearchUnavailable("synthetic private detail")
    result = await repeat(Store([a, b]), models, SETTINGS, tmp_path, 1, REVISION)
    assert result["status"] == "stalled" and result["requests"] == 3
    assert result["complete"] == result["empty"] == 0 and result["failed"] == 1
    assert not read_result(tmp_path, a, REVISION)
    assert not read_result(tmp_path, b, REVISION)
    errors = json.loads((tmp_path / "repeat_errors.json").read_text("utf-8"))
    assert errors["errors"] == {str(a["offer_id"]): "unavailable"}


async def test_corrupted_checkpoint_is_rejected(tmp_path):
    a = offer(1)
    models = AsyncMock()
    models.extract_catalog.return_value = response(entry(0))
    await repeat(Store([a]), models, SETTINGS, tmp_path, 1, REVISION)
    path = next((tmp_path / "extractions").rglob("*.json"))
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["result"]["facts"] = []
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert not read_result(tmp_path, a, REVISION)
    result = await repeat(Store([a]), models, SETTINGS, tmp_path, 1, REVISION)
    assert result["written"] == 1 and result["reused"] == 0


async def test_repeat_rejects_duplicate_offer_id(tmp_path):
    item = offer(1)
    models = AsyncMock()
    with pytest.raises(ValueError, match="offer_id"):
        await repeat(Store([item], [item]), models, SETTINGS, tmp_path, 2, REVISION)
    models.extract_catalog.assert_not_awaited()


async def test_context_from_shared_card_cannot_leak_into_the_model(tmp_path):
    item = offer(1)
    item["fields"]["catalog_name"] = "Имя объединённой карточки"
    models = AsyncMock()
    with pytest.raises(ValueError, match="собственное имя"):
        await repeat(Store([item]), models, SETTINGS, tmp_path, 1, REVISION)
    models.extract_catalog.assert_not_awaited()


async def test_bad_finish_never_counts_as_an_empty_result(tmp_path):
    item = offer(1, "ZZZ")
    models = AsyncMock()
    models.extract_catalog.side_effect = [
        dict(response(entry(0)), finish="content_filter"),
        response(entry(0)),
    ]
    report = await repeat(Store([item]), models, SETTINGS, tmp_path, 1, REVISION)
    assert report["reasons"] == {"finish": 1}
    assert report["requests"] == 2 and report["empty"] == 1


def test_compact_response_retains_duplicate_and_cut_row():
    from app.domain.santech_response import decode

    frames = decode('{"0":"Кран|М-04.00|-|-","1":"Насос|-|-|-","0":"Кран|-|-|-","2":"Кла')
    assert [f["row_id"] for f in frames] == [0, 1, 0, 2]
    assert frames[0]["characteristics"][1]["value"] == "М-04.00"
    assert "characteristics" not in frames[-1]
    assert decode('{"0":"Произвольный текст"}') == [{"row_id": 0}]
    assert decode("") == []


def test_changed_hash_cannot_preserve_stale_value():
    from app.domain.santech_facts import reconcile
    from app.domain.santech_response import supplier_row

    source = offer(8, "Кран латунный Ду25 Ру16")
    row = supplier_row(0, source["fields"])
    source.update(
        previous=dict(
            stale=True,
            hash="earlier",
            facts=[
                dict(name="Модель", value="R098C", unit=None, origin="vlm", evidence="R098C"),
                dict(name="Условный проход", value="15", unit=None, origin="rule", evidence="Ду15"),
            ],
        )
    )
    fs, issues = reconcile(
        row, [{}, dict(name="Тип изделия", value="Кран", unit=None, evidence="Кран")], source
    )
    assert any(f["name"] == "Условный проход" and f["value"] == "25" for f in fs)
    assert not {f["value"] for f in fs} & {"15", "R098C"}
    assert len([i for i in issues if i["category"] == "isolated"]) >= 3


async def test_cached_extraction_never_overrides_parallel_change(tmp_path):
    a = offer(4)
    models = AsyncMock()
    models.extract_catalog.return_value = response(entry(0))
    await repeat(Store([a]), models, SETTINGS, tmp_path, 1, REVISION)
    result = read_result(tmp_path, a, REVISION)
    assert result
    assert read_result(tmp_path, dict(a, previous=result), REVISION) == result
    assert read_result(tmp_path, dict(a, previous=dict(facts=[])), REVISION) is None
    assert read_result(tmp_path, dict(a, guard="changed"), REVISION) is None
