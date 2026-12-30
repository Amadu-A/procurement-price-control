# app/infrastructure/sources/cnp/edition.py
"""Сверенная редакция. Оригиналы, отчёт и строки сохраняются вне рабочей выборки."""

import gzip
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.domain.cnp import RETAIL
from app.infrastructure.sources.cnp import publication, retail, spares
from app.infrastructure.storage import digest

VERSION = "cnp-v1"
COURSE = "https://www.cnprussia.ru/course-history/"


def _check(directory: Path, info: dict, fmt: str) -> Path:
    checksum = info.get("sha256", "")
    if not re.fullmatch("[a-f0-9]{64}", checksum):
        raise SourceFormatError("CNP · неверная контрольная сумма")
    path = directory / f"{checksum}.{fmt}"
    if not path.is_file() or path.stat().st_size != info["size"] or digest(path) != checksum:
        raise SourceFormatError("CNP · нарушена целостность сохранённого файла")
    return path


def _files(client: publication.Client, code: str, urls: dict, old: dict) -> tuple[dict, str]:
    result = {}
    incomplete = []
    for fmt in ("pdf", "xlsx") if code == RETAIL else ("xlsx",):
        previous = old.get("files", {}).get(fmt)
        try:
            if fmt not in urls:
                raise SourceAccessError(f"CNP · нет ссылки {fmt.upper()}")
            result[fmt] = client.fetch(urls[fmt], fmt, previous)
        except SourceAccessError as error:
            if not previous or fmt in urls and urls[fmt] != previous["url"]:
                raise
            incomplete.append(fmt)
            result[fmt] = previous
            reason = str(error)
        _check(client.directory, result[fmt], fmt)
    if incomplete:
        if len(incomplete) == len(result) or any(
            old["files"][fmt]["sha256"] != info["sha256"] for fmt, info in result.items()
        ):
            raise SourceFormatError("CNP · недостаточно данных для сверки редакции")
        return result, "Неполная сверка, ранее проверенная пара · " + reason
    return result, ""


def _normalize(rows: list[dict]) -> dict:
    if not rows or len({r["source_key"] for r in rows}) != len(rows):
        raise SourceFormatError("CNP · пустой прайс или неоднозначный ключ позиции")
    sections = Counter()
    statuses = Counter()
    for row in rows:
        v = row["values"]
        terms = row["raw"]["source_terms"]
        # Закладка SJ укорочена в новом выпуске, заголовок самой таблицы сохранён.
        section = terms["sheet"].strip()
        if section == "Принадлежности для насосов" and "SJ" in terms["section"]:
            section = terms["section"]
        sections[section] += 1
        status = v["price_flags"]["listed_price"]
        if status in {"empty", "zero"}:
            terms["price_kind"] = status
            status = v["price_flags"]["listed_price"] = "missing"
        statuses[status] += 1
        if status == "numeric":
            # NUMERIC(24,8) хранит расчётную проекцию. Полная исходная запись остаётся
            # в тарифе и в исходных ячейках, в том числе двоичные хвосты из Excel.
            amount = Decimal(v["listed_price"])
            terms["original_usd"] = format(amount, "f")
            projected = amount.quantize(Decimal("0.00000001"))
            if not projected.is_finite() or projected <= 0:
                raise SourceFormatError("CNP · неподдерживаемая точность цены")
            v["listed_price"] = v["retail_price"] = format(projected, "f")
        elif status not in {"on_request", "missing"} or v["listed_price"] is not None:
            raise SourceFormatError("CNP · противоречивое состояние цены")
        if not v.get("name"):
            raise SourceFormatError("CNP · отсутствует название товара")
        terms.update(
            cnp=True,
            retail_only=True,
            unconfirmed_price_unit=not v.get("price_unit"),
            price_labels=dict.fromkeys(
                ("listed_price", "retail_price", "price_with_vat"), "Розничная цена · ориентир"
            ),
            vat_by_field={"retail_price": v["vat_mode"]},
            course_url=COURSE,
        )
    if not statuses["numeric"]:
        raise SourceFormatError("CNP · нет подтверждённых розничных цен")
    return dict(
        product_rows=len(rows),
        unique_items=len(rows),
        priced_rows=statuses["numeric"],
        price_statuses=dict(statuses),
        sections=dict(sections),
        errors=0,
    )


def _save(directory: Path, data: dict) -> dict:
    with NamedTemporaryFile(dir=directory, delete=False) as handle:
        temp = Path(handle.name)
    try:
        with gzip.open(temp, "wt", encoding="utf-8", compresslevel=2) as stream:
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"), default=str)
        info = dict(sha256=digest(temp), size=temp.stat().st_size)
        temp.replace(directory / (info["sha256"] + ".json.gz"))
        return info
    finally:
        temp.unlink(missing_ok=True)


def prepare(client: publication.Client, code: str, stamp: str, urls: dict, old: dict) -> dict:
    """Повтор проверяет присутствие и содержимое, не запускает парсер для тех же байтов."""
    directory = client.directory
    files, reason = _files(client, code, urls, old)
    signature = fingerprint(
        [VERSION, code, stamp, sorted((k, v["sha256"]) for k, v in files.items())]
    )
    if old.get("signature") == signature:
        try:
            for field in ("snapshot", "report"):
                _check(directory, old[field], "json.gz")
        except (OSError, SourceFormatError):
            pass
        else:
            return dict(old, files=files, reason=reason)
    if reason:
        raise SourceFormatError("CNP · нужна полная сверка для нового профиля")
    paths = {fmt: directory / (item["sha256"] + "." + fmt) for fmt, item in files.items()}
    report = {}
    effective = date.fromisoformat(stamp)
    rows = list(
        retail.parse(paths["pdf"], paths["xlsx"], effective, report)
        if code == RETAIL
        else spares.parse(paths["xlsx"], effective, report)
    )
    counts = _normalize(rows)
    report.update(
        coverage=dict(Counter(p["name"] for r in rows for p in r["raw"].get("param", []))),
        normalized=counts,
        files=files,
        effective=stamp,
        version=VERSION,
    )
    return dict(
        signature=signature,
        files=files,
        stamp=stamp,
        version=VERSION,
        counts=counts,
        snapshot=_save(directory, rows),
        report=_save(directory, report),
        reason=reason,
    )


def read(directory: Path, edition: dict, fmt: str) -> SourcePriceList:
    path = _check(directory, edition["snapshot"], "json.gz")
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        rows = json.load(stream)
    info = edition["files"][fmt]
    for row in rows:
        row["raw"]["source_terms"].update(
            effective=edition["stamp"],
            price_date=edition["stamp"],
            filename=info["filename"],
            url=info["url"],
            received_at=info["received_at"],
            xlsx_url=edition["files"]["xlsx"]["url"],
        )
    return SourcePriceList(
        date.fromisoformat(edition["stamp"]),
        rows,
        [],
        dict(edition["counts"], file_format=fmt),
        [],
        VERSION,
    )
