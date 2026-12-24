# tests/test_adl_postgres.py
"""Задания АДЛ, смена редакций и отказ отдельной серии в изолированной PostgreSQL."""

import json
import os
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from lxml import etree
from sqlalchemy import func, literal, select, text, update

from app.application.source_ports import SourceAccessError
from app.domain.adl_pricing import evaluate
from app.infrastructure.database.adl import source_record
from app.infrastructure.database.adl_models import reparse
from app.infrastructure.database.adl_names import rename
from app.infrastructure.database.adl_registration import register
from app.infrastructure.database.jobs import Conflict, NotFound
from app.infrastructure.database.schema import adl_files, jobs, offers, sources, versions
from app.infrastructure.sources.adl.publication import AdlClient, discover
from tests.test_fiztech_postgres import db as db

_ROOT = Path("examples/ADL_Codex")
_DAY = date(2026, 12, 21)
_BOOK = "Price_ADL_Valves_Tork.xlsx"
_PDF = "Price_ADL_Pumps.pdf"
_VALVE = "IJ03A109039"
_PUMP = "NE02A396966"
pytestmark = pytest.mark.skipif(
    not os.getenv("PPC_TEST_POSTGRES_PORT") or not (_ROOT / "manifest.json").is_file(),
    reason="Нужны отдельная PostgreSQL procurement_quality и контрольные оригиналы АДЛ",
)


class _Site:
    """Изменяем только ответы транспорта. Оригиналы, проверки формата и разбор настоящие."""

    def __init__(self) -> None:
        self.items = discover((_ROOT / "price_fixture.html").read_text(encoding="utf-8"))
        self.keys = {item["filename"]: key for key, item in self.items.items()}
        self.calls: list[str] = []
        self.changed: dict[str, bytes] = {}
        self.failed: set[str] = set()

    def restrict(self, *files: str) -> None:
        self.items = {self.keys[name]: self.items[self.keys[name]] for name in files}

    def shift(self, filename: str, **delta: int) -> str:
        item = self.items[self.keys[filename]]
        stamp = datetime.fromisoformat(item["stamp"]) + timedelta(**delta)
        if filename.lower().endswith(".pdf"):
            item.update(stamp=stamp.date().isoformat(), raw_stamp=stamp.strftime("%d.%m.%Y"))
        else:
            item.update(stamp=stamp.isoformat(), raw_stamp=stamp.strftime("%d.%m.%Y %H:%M:%S"))
        return item["stamp"]

    def listing(self) -> dict:
        self.calls.append("html")
        return deepcopy(self.items)

    def download(self, client: AdlClient, item: dict, path: Path) -> str:
        name = item["filename"]
        self.calls.append(name)
        if name in self.failed:
            raise SourceAccessError("Поставщик вернул HTTP 404", 404)
        data = self.changed.get(name) or (_ROOT / "adl" / name).read_bytes()
        path.write_bytes(data)
        client.validate(path, item)
        return sha256(data).hexdigest()


@pytest.fixture
def site(monkeypatch):
    site = _Site()
    monkeypatch.setattr(AdlClient, "listing", lambda _: site.listing())
    monkeypatch.setattr(
        AdlClient, "download", lambda client, item, path: site.download(client, item, path)
    )
    monkeypatch.setattr("app.infrastructure.database.adl.today", lambda *_: _DAY)
    monkeypatch.setattr("app.infrastructure.database.adl_rates.today", lambda *_: _DAY)
    monkeypatch.setattr(
        "app.infrastructure.database.adl_rates.fetch_eur",
        lambda day, timeout: (Decimal(100), day, "https://www.cbr.ru/scripts/XML_daily.asp"),
    )
    return site


async def _run(c, ident):
    job, source = await c.jobs.claim(ident)
    assert await c.jobs.claim(ident) is None
    await c.import_price.execute(job, source, c.jobs.progress)
    result = await c.jobs.get(ident)
    assert result["status"] == "succeeded", result["error"]
    return result["progress"]


async def _initial(c, conn, site):
    sid = await register(c.jobs, c.settings.supplier_timezone)
    source = (
        await conn.execute(select(sources.c.id).where(sources.c.supplier_id == sid))
    ).scalar_one()
    bootstrap = select(jobs.c.id).where(jobs.c.source_id == source, jobs.c.actor == "bootstrap")
    result = await _run(c, (await conn.execute(bootstrap)).scalar_one())
    assert not result.get("incomplete"), result["series"]
    assert result["html_requests"] == 1
    assert result["downloads"] == result["parses"] == len(site.items)
    assert site.calls[0] == "html"
    assert sorted(site.calls[1:]) == sorted(v["filename"] for v in site.items.values())
    assert await _stamps(c, source) == {k: v["stamp"] for k, v in site.items.items()}
    site.calls.clear()
    return source


async def _stamps(c, source):
    return {k: v["stamp"] for k, v in (await c.adl.accepted(source)).items()}


async def _current(conn, source, sku):
    query = (
        select(
            offers.c.id,
            offers.c.product_id,
            offers.c.current_version_id,
            versions.c.price_status,
            versions.c.retail_price,
            versions.c.source_terms,
        )
        .select_from(offers.join(versions, versions.c.id == offers.c.current_version_id))
        .where(
            offers.c.source_id == source,
            offers.c.is_available_in_source,
            (offers.c.sku == sku) | (offers.c.supplier_article == sku),
        )
    )
    return (await conn.execute(query)).one()


async def _history(conn, source):
    query = (
        select(func.count())
        .select_from(versions.join(offers, offers.c.id == versions.c.offer_id))
        .where(offers.c.source_id == source)
    )
    return await conn.scalar(query)


def _partial(report, key):
    assert report["incomplete"] and report["message"].startswith("Частично обновлено")
    (line,) = [v for v in report["series"] if v["key"] == key]
    assert line["reason"]
    return line["reason"]


async def test_all_originals_unchanged_and_back_to_request(db, site):
    c, conn = db
    manifest = json.loads((_ROOT / "manifest.json").read_text(encoding="utf-8"))
    assert len(site.items) == len(manifest) == 14
    for key, item in site.items.items():
        data = (_ROOT / "adl" / item["filename"]).read_bytes()
        assert sha256(data).hexdigest() == manifest[key]["sha256"]
    source = await _initial(c, conn, site)
    (supplier,) = await c.catalog.supplier_list("7718625072")
    originals = supplier["files"]
    assert len(originals) == len(manifest)
    for entry in originals:
        name = entry["filename"]
        expected = manifest[site.keys[name]]
        assert entry["price_date"] == date.fromisoformat(expected["stamp"][:10])
        assert "path" not in entry
        info = await c.catalog.filespec(entry["id"])
        assert info["filename"] == name
        assert sha256(c.storage.path(info["path"]).read_bytes()).hexdigest() == expected["sha256"]
    before = await _history(conn, source)
    pump = await _current(conn, source, _PUMP)
    assert pump.price_status == "numeric" and pump.retail_price == Decimal("5408.01")
    terms = pump.source_terms
    assert terms["adl"] and terms["base"]["price_cell"] == "T11"
    assert evaluate(terms, day=_DAY)["stamp"] == "2026-11-03"
    promos = sorted(terms["promos"], key=lambda p: p["stamp"], reverse=True)
    assert [p["stamp"] for p in promos] == ["2026-11-03", "2026-10-14"]
    assert {p["code"] for p in promos} == {"396966"}
    # Ручная заявка, поступившая до выполнения задания планировщика, присоединяется к нему.
    await conn.execute(
        update(sources).where(sources.c.id == source).values(next_refresh_at=func.now())
    )
    await c.jobs.schedule_due()
    await c.jobs.schedule_due()
    scheduled = select(jobs.c.id).where(jobs.c.source_id == source, jobs.c.actor == "scheduler")
    ident = (await conn.execute(scheduled)).scalar_one()
    assert await c.jobs.enqueue(source, "operator") == ident
    result = await _run(c, ident)
    assert result["message"] == "Цены актуальны. Обновлений на сайте нет"
    assert result["html_requests"] == 1 and site.calls == ["html"]
    assert result["downloads"] == result["parses"] == result["new_versions"] == 0
    assert await _history(conn, source) == before

    assert await _current(conn, source, _PUMP) == pump
    site.calls.clear()
    # Завершение основной кампании оставляет вторую, затем действует исходное «по запросу».
    for promo, stamp in zip(promos, ["2026-10-14", terms["base"]["stamp"]], strict=True):
        ident = await c.adl.enqueue("end", series=promo["series"], line_id=promo["line_id"])
        await _run(c, ident)
        row = await _current(conn, source, _PUMP)
        assert row[:2] == pump[:2] and evaluate(row.source_terms, day=_DAY)["stamp"] == stamp
    assert row.price_status == "on_request" and row.retail_price is None
    assert not site.calls and await _history(conn, source) > before


async def test_titles_only_reparse_undo_and_repeat(db, site):
    """Имитируем прежнюю публикацию. Проверяем адресный перенос и последующую смену серии."""
    c, conn = db
    book = "Price_ADL_Equipment_for_steam.xlsx"
    site.restrict(book)
    sid = await _initial(c, conn, site)
    before = await _history(conn, sid)
    sku = "BL01B404993"
    original = await _current(conn, sid, sku)
    pid = str(original.product_id)
    title = "Шаровой кран BV17.04.065.40., Нерж. сталь"
    heading = "Шаровой кран полнопроходной BV17 (р/р) или BV17 (с/c), DN 8-100"
    full = "Шаровые краны " + heading + " " + title

    async def verify():
        card = (await c.spec_catalog.cards([pid]))[pid]
        assert card["name"] == full and card["names"] == [full]
        assert card["model"] == "BV17.04.065.40"
        data = (await c.spec_catalog.cards([pid], structured=True))[pid]
        assert data["name"] == data["offer_facts"][0]["name"] == title
        assert data["names"] == [title]
        assert "8-100" not in str(data["common"])
        assert await _current(conn, sid, sku) == original
        assert await _history(conn, sid) == before

    await verify()
    files = adl_files.c
    cached = await conn.scalar(select(files.records).where(files.source_id == sid))
    await conn.execute(
        update(adl_files)
        .where(files.source_id == sid)
        .values(records=[source_record(row) for row in cached])
    )
    await conn.execute(
        text("""UPDATE supplier_offers o SET original_name=i.original_payload->>'name'
                FROM price_list_items i WHERE i.offer_id=o.id AND o.source_id=:sid"""),
        dict(sid=sid),
    )
    await conn.execute(
        text("""UPDATE products p SET name=o.original_name
                FROM supplier_offers o WHERE o.product_id=p.id AND o.source_id=:sid"""),
        dict(sid=sid),
    )

    async def step(action, proof=""):
        return await rename(conn, c.storage, c.settings, action, proof)

    # При чужом якоре даже одинаковое старое имя общей карточки остаётся прежним.
    async def anchor(value):
        await conn.execute(
            text("""UPDATE products SET attributes=(attributes - 'identity_anchor') ||
                    CAST(:attributes AS jsonb) WHERE id=:pid"""),
            dict(pid=original.product_id, attributes=json.dumps(value)),
        )

    await anchor({"identity_anchor": [str(sid), "other"]})
    foreign = await step("preview")
    controlled = next(x for x in foreign["offers"] if x["sku"] == sku)
    assert controlled["target"] == full and controlled["target_card"] == title
    await anchor({})
    plan = await step("preview")
    assert plan["offers_changed"] == plan["cards_changed"] > 0
    with pytest.raises(Conflict, match="план"):
        await step("apply", "устаревший план")
    result = await step("apply", plan["proof"])
    await verify()
    assert (await step("preview"))["offers_changed"] == 0
    with pytest.raises(Conflict, match="Снимок"):
        await step("undo", "чужой снимок")
    assert (await step("undo", result["after"]))["after"] == plan["before"]
    await step("apply", plan["proof"])
    await verify()
    assert not site.calls
    site.shift(book, seconds=1)
    report = await _run(c, await c.adl.enqueue("refresh"))
    assert report["new_versions"] == report["new_offers"] == 0
    await verify()


async def test_section_from_current_book_and_promo_cache(db, site, monkeypatch):
    """Формат предыдущей поставки, проверка повтора, откат и переиздание без смены цен."""
    c, conn = db
    book = "Price_ADL_Valves_HVAC.XLSX"
    site.restrict(book, "Price_ADL.pdf")
    with monkeypatch.context() as legacy:
        legacy.setattr("app.domain.adl_offers.full_title", lambda section, title: title)
        sid = await _initial(c, conn, site)
    pdf = (
        await conn.execute(
            select(adl_files.c.id, adl_files.c.records).where(
                adl_files.c.source_id == sid, adl_files.c.series.like("promo/%")
            )
        )
    ).one()
    await conn.execute(
        update(adl_files)
        .where(adl_files.c.id == pdf.id)
        .values(records=[source_record(row) for row in pdf.records])
    )
    old = await _current(conn, sid, "CE02A454656")
    history = await _history(conn, sid)

    async def step(action, proof=""):
        return await rename(conn, c.storage, c.settings, action, proof)

    plan = await step("preview")
    assert plan["files_changed"] == 1 and not plan["review"]
    air = next(r for r in plan["offers"] if r["sku"] == "CE02A454656")
    assert air["target"] == "Расширительные баки " + air["name"]
    assert air["model"] == "Airfix R 25"
    assert air["match_before"] == air["match_after"] == old.product_id
    assert any(r["section"] == "Электрооборудование" for r in plan["offers"])
    result = await step("apply", plan["proof"])
    assert (await step("undo", result["after"]))["after"] == plan["before"]
    await step("apply", plan["proof"])
    repeat = await step("preview")
    assert not any(
        repeat[k] for k in ("offers_changed", "cards_changed", "files_changed", "review")
    )
    site.shift(book, seconds=1)
    report = await _run(c, await c.adl.enqueue("refresh"))
    assert report["new_versions"] == report["new_offers"] == 0
    assert await _current(conn, sid, "CE02A454656") == old
    assert await _history(conn, sid) == history
    assert (await step("preview"))["offers_changed"] == 0


async def test_reparse_accepted_models_and_rollback(db, site, monkeypatch):
    """Все оригиналы, включая акции, без изменения версии цены или ключа товара."""
    c, conn = db
    with monkeypatch.context() as legacy:
        legacy.setattr("app.domain.adl_offers.product_model", lambda row, _: row["name"])
        sid = await _initial(c, conn, site)
    before = await _history(conn, sid)
    sku = "DP02A116030"
    original = await _current(conn, sid, sku)
    pid = str(original.product_id)

    async def model():
        return (await c.spec_catalog.cards([pid]))[pid]["model"]

    async def step(action, proof="", saved=None):
        return await reparse(conn, c.storage, c.settings, action, proof, saved)

    legacy_name = "466-01/166EС-01-0, L=160 мм"
    assert await model() == legacy_name
    await conn.execute(
        text("""UPDATE products SET attributes=attributes ||
            '{"identity_anchor":["foreign","owner"]}'::jsonb WHERE id=:pid"""),
        dict(pid=original.product_id),
    )
    guarded = await step("preview")
    selected = next(t for t in guarded["plan"]["targets"] if t["product_id"] == pid)
    assert selected["card_after"] == legacy_name and selected["new"] != legacy_name
    await conn.execute(
        text("UPDATE products SET attributes=attributes - 'identity_anchor' WHERE id=:pid"),
        dict(pid=original.product_id),
    )
    plan = await step("preview")
    assert plan["facts_changed"] == plan["cards_changed"] > 0
    assert plan["without_model"] and plan["checked"] == plan["products"]
    with pytest.raises(Conflict, match="план"):
        await step("apply", "устаревший")
    result = await step("apply", plan["proof"])
    assert await model() == "466-01/166EС-01-0"
    assert await _current(conn, sid, sku) == original
    current = await step("preview")
    assert current["facts_changed"] == current["cards_changed"] == 0
    assert (await step("apply", current["proof"]))["after"] == result["after"]
    with pytest.raises(Conflict, match="Снимок"):
        await step("undo", result["after"], {"targets": []})
    saved = json.loads(json.dumps(plan["plan"]))
    assert (await step("undo", result["after"], saved))["after"] == plan["before"]
    assert await model() == legacy_name
    await step("apply", plan["proof"])
    assert await _history(conn, sid) == before
    assert not site.calls
    report = await _run(c, await c.adl.enqueue("refresh"))
    assert report["downloads"] == report["parses"] == report["new_versions"] == 0
    assert await model() == "466-01/166EС-01-0"
    assert await _history(conn, sid) == before


async def test_same_bytes_one_file_at_a_time_and_missing_series(db, site):
    c, conn = db
    site.restrict(_BOOK, _PDF)
    source = await _initial(c, conn, site)
    for name, shift in ((_BOOK, dict(seconds=1)), (_PDF, dict(days=1))):
        stamp = site.shift(name, **shift)
        report = await _run(c, await c.adl.enqueue("refresh"))
        assert not report.get("incomplete"), report["series"]
        assert report["downloads"] == 1 and report["parses"] == 0
        assert site.calls == ["html", name]
        assert (await _stamps(c, source))[site.keys[name]] == stamp
        site.calls.clear()
    before = await _stamps(c, source)
    valve = await _current(conn, source, _VALVE)
    site.shift(_BOOK, seconds=-1)
    del site.items[site.keys[_PDF]]
    report = await _run(c, await c.adl.enqueue("refresh"))
    _partial(report, site.keys[_BOOK])
    _partial(report, site.keys[_PDF])
    assert site.calls == ["html"] and report["downloads"] == report["parses"] == 0
    assert await _stamps(c, source) == before
    assert await _current(conn, source, _VALVE) == valve


def _changed_book() -> bytes:
    """Изменение только I5 листа с клапаном IJ03A109039. Все остальные части книги сохраняются."""
    output = BytesIO()
    with ZipFile(_ROOT / "adl" / _BOOK) as original, ZipFile(output, "w") as edited:
        for member in original.infolist():
            data = original.read(member)
            if member.filename == "xl/worksheets/sheet2.xml":
                sheet = etree.fromstring(data, parser=etree.XMLParser(resolve_entities=False))
                value = sheet.find('.//{*}c[@r="I5"]/{*}v')
                assert value is not None and Decimal(value.text) == Decimal("56.92")
                value.text = "60"
                data = etree.tostring(sheet, encoding="utf-8", xml_declaration=True)
            edited.writestr(member, data)
    return output.getvalue()


async def test_retry_after_404_html_and_database_error_then_rollback(db, site, monkeypatch):
    c, conn = db
    site.restrict(_BOOK, _PDF)
    source = await _initial(c, conn, site)
    before = await _stamps(c, source)
    original = await _current(conn, source, _VALVE)
    assert original.retail_price == Decimal("5976.60")
    key = site.keys[_BOOK]
    new_stamp = site.shift(_BOOK, seconds=1)
    pdf_stamp = site.shift(_PDF, days=1)
    site.failed.add(_BOOK)
    report = await _run(c, await c.adl.enqueue("refresh"))
    assert "404" in _partial(report, key)
    accepted = {**before, site.keys[_PDF]: pdf_stamp}
    assert await _stamps(c, source) == accepted
    assert await _current(conn, source, _VALVE) == original
    site.failed.clear()
    site.calls.clear()
    site.changed[_BOOK] = b"<html>Internal server error</html>"
    report = await _run(c, await c.adl.enqueue("refresh"))
    _partial(report, key)
    assert site.calls == ["html", _BOOK] and await _stamps(c, source) == accepted
    assert await _current(conn, source, _VALVE) == original
    site.calls.clear()
    site.changed[_BOOK] = _changed_book()
    stage = c.adl.stage
    writes = []

    async def fail(*args, **kwargs):
        # Имитируем отказ БД после записи серии внутри откатываемой транзакции.
        async with conn.begin_nested():
            await stage(*args, **kwargs)
            writes.append(key)
            await conn.scalar(select(literal(1) / 0))

    with monkeypatch.context() as patch:
        patch.setattr(c.adl, "stage", fail)
        report = await _run(c, await c.adl.enqueue("refresh"))
    _partial(report, key)
    assert writes == [key] and site.calls == ["html", _BOOK]
    assert await _stamps(c, source) == accepted
    assert await _current(conn, source, _VALVE) == original
    site.calls.clear()
    report = await _run(c, await c.adl.enqueue("refresh"))
    assert site.calls == ["html", _BOOK] and not report.get("incomplete")
    assert await _stamps(c, source) == {**accepted, key: new_stamp}
    changed = await _current(conn, source, _VALVE)
    assert changed[:2] == original[:2] and changed.retail_price == Decimal(6300)
    assert changed.current_version_id != original.current_version_id
    site.calls.clear()
    await _run(c, await c.adl.enqueue("rollback", series=key))
    assert not site.calls and await _stamps(c, source) == accepted
    restored = await _current(conn, source, _VALVE)
    assert restored[:2] == original[:2] and restored.retail_price == original.retail_price
    assert await conn.scalar(
        select(versions.c.retail_price).where(versions.c.id == changed.current_version_id)
    ) == Decimal(6300)


async def test_manual_pdf_staging_and_identical_force(db, site):
    c, conn = db
    site.restrict(_BOOK, _PDF)
    source = await _initial(c, conn, site)
    before = await _history(conn, source)
    # От оператора приходит временный путь .xlsx даже для PDF.
    from uuid import uuid4

    ident = uuid4()
    path = c.storage.staging(ident)
    data = (_ROOT / "adl" / _PDF).read_bytes()
    path.write_bytes(data)
    await c.jobs.enqueue(
        source, "operator", job_id=ident, filename=_PDF, request_sha256=sha256(data).hexdigest()
    )
    report = await _run(c, ident)
    assert not report["incomplete"] and site.calls == ["html"]
    assert report["message"] == "Серия проверена без изменений"
    site.calls.clear()
    report = await _run(c, await c.adl.enqueue("force", series=_PDF))
    assert site.calls == ["html", _PDF] and report["parses"] == 0 and not report["incomplete"]
    assert report["message"] == "Серия проверена без изменений"
    assert await _history(conn, source) == before


async def test_resume_first_publication_validates_original_again(db, site, monkeypatch):
    c, conn = db
    site.restrict(_BOOK, _PDF)
    sid = await register(c.jobs, c.settings.supplier_timezone)
    source_id = await conn.scalar(select(sources.c.id).where(sources.c.supplier_id == sid))
    ident = await conn.scalar(select(jobs.c.id).where(jobs.c.source_id == source_id))
    job, source = await c.jobs.claim(ident)

    async def fail(*args):
        raise RuntimeError("Отказ перед фиксацией")

    with monkeypatch.context() as patch:
        patch.setattr(c.adl, "_publish", fail)
        with pytest.raises(RuntimeError, match="Отказ перед фиксацией"):
            await c.import_price.execute(job, source, c.jobs.progress)
    await c.import_store.finish(job, error="Отказ перед фиксацией")
    assert await c.adl.accepted(source_id) == {}
    staged = await conn.scalar(select(adl_files.c.id).where(adl_files.c.job_id == ident))
    assert staged is not None
    with pytest.raises(NotFound):
        await c.catalog.filespec(staged)
    site.calls.clear()
    result = await _run(c, await c.adl.enqueue("resume"))
    assert site.calls == ["html"]
    assert result["restored"] == result["parses"] == 2
    assert result["downloads"] == 0 and len(await c.adl.accepted(source_id)) == 2
