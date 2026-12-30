# app/infrastructure/sources/ridan/edition.py
"""Контроль редакции до переключения цен. Пара RP.HE принимается целиком."""

import gzip
import json
import re
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_STORED, ZipFile

from app.application.source_ports import SourceAccessError, SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.domain.cnp import activation
from app.infrastructure.sources.ridan import cold, merge, publication, special, thermal
from app.infrastructure.storage import digest

COLD = {
    "controls",
    "scroll",
    "piston_r",
    "industrial_cold",
    "bphe",
    "mche",
    "cross_pl01",
    "cross_pl40",
}
PAIR = {"thermal_pdf", "thermal_zip"}


def check(directory: Path, item: dict, fmt: str) -> Path:
    sha = item["sha256"]
    if not re.fullmatch("[a-f0-9]{64}", sha) or fmt not in {"pdf", "zip", "xls", "xlsx", "json.gz"}:
        raise SourceFormatError("Ридан · недопустимое имя файла")
    path = directory / f"{sha}.{fmt}"
    if not path.is_file() or path.stat().st_size != item["size"] or digest(path) != sha:
        raise SourceFormatError("Ридан · нарушена целостность сохранённого файла")
    return path


def parse(key: str, paths: dict) -> dict:
    if key == "thermal":
        if paths.keys() != PAIR:
            raise SourceFormatError("Ридан · для сверки требуются PDF и ZIP одной редакции")
        books = publication.books(paths["thermal_zip"])
        result = thermal.parse(paths["thermal_pdf"], books)
        result["report"]["attachments"] = {
            name: sha256(body).hexdigest() for name, body in books.items()
        }
        return result
    if key in COLD:
        return cold.parse(key, paths[key])
    return special.parse(key, paths[key])


def _save(directory: Path, doc: dict) -> dict:
    with NamedTemporaryFile(dir=directory, delete=False) as out:
        path = Path(out.name)
    try:
        with gzip.open(path, "wt", encoding="utf-8", compresslevel=2) as stream:
            json.dump(doc, stream, ensure_ascii=False, default=str, allow_nan=False)
        sha = digest(path)
        size = path.stat().st_size
        path.replace(directory / f"{sha}.json.gz")
        return dict(sha256=sha, size=size)
    finally:
        path.unlink(missing_ok=True)


def prepare(directory: Path, key: str, files: dict, old: list[dict]) -> dict:
    paths = {k: check(directory, i, i["format"]) for k, i in files.items()}
    content = fingerprint([merge.VERSION, key, sorted((k, i["sha256"]) for k, i in files.items())])
    previous = next((x for x in old if x["content"] == content), None)
    if previous:
        try:
            check(directory, previous["snapshot"], "json.gz")
        except SourceFormatError:
            previous = None
    if not previous:
        data = parse(key, paths)
        rows = data["rows"]
        visible = [r for r in rows if not r.get("hidden")]
        if key.startswith("cross_"):
            if not data["links"]:
                raise SourceFormatError("Ридан · нет строк справочника")
        elif not visible or not any(r["status"] == "numeric" for r in visible):
            raise SourceFormatError("Ридан · нет строк с действующей ценой")
        previous = dict(
            content=content,
            version=merge.VERSION,
            document_date=data.get("date"),
            count=len(rows) or len(data["links"]),
            visible=len(visible),
            priced=sum(r["status"] == "numeric" for r in visible),
            sheets=sorted({r["sheet"].strip() for r in rows if r.get("sheet")}),
            attachments=len(data.get("report", {}).get("attachments", {})),
            snapshot=_save(directory, data),
        )
    labels = {i["stamp"] for i in files.values() if i.get("stamp")}
    if len(labels) > 1:
        raise SourceFormatError("Ридан · разные даты в подписях одной редакции")
    stamp = previous["document_date"] or next(iter(labels), None)
    signature = fingerprint([content, stamp, sorted((k, i["section"]) for k, i in files.items())])
    return dict(previous, stamp=stamp, signature=signature, files=files)


def validate(old: dict, new: dict) -> None:
    if not old:
        return
    if (new["stamp"] or "") < (old["stamp"] or ""):
        raise SourceFormatError("Ридан · на сайте более ранняя или недатированная редакция")
    if set(old["sheets"]) - set(new["sheets"]) or new["attachments"] < old["attachments"]:
        raise SourceFormatError("Ридан · пропал лист или вложение")
    for field in ("count", "visible", "priced"):
        if new[field] * 100 < old[field] * 95:
            raise SourceFormatError(
                "Ридан · неожиданно сократилось покрытие, оставлена прежняя серия"
            )


def report(item: dict, status: str, reason: str = "", entry: dict | None = None) -> dict:
    return dict(
        item,
        vendor="ridan",
        status=status,
        reason=reason,
        stamp=entry["stamp"] if entry else item.get("stamp"),
        count=entry["count"] if entry else 0,
    )


def activate(active: dict, pending: dict, reports: list, moment: datetime) -> None:
    """Ранее полностью проверенные будущие серии можно активировать и при отказе сайта."""
    for key, versions in list(pending.items()):
        for stamp, entry in sorted(versions.items()):
            if activation(stamp) > moment:
                continue
            del versions[stamp]
            try:
                validate(active.get(key, {}), entry)
            except SourceFormatError as exc:
                reports.extend(report(i, "error", str(exc), entry) for i in entry["files"].values())
                continue
            active[key] = entry
            reports.extend(
                report(i, "accepted", "Вступила в силу сохранённая редакция", entry)
                for i in entry["files"].values()
            )
        if not versions:
            del pending[key]


def _accept(key: str, entry: dict, active: dict, pending: dict, moment: datetime) -> str:
    before = active.get(key, {})
    validate(before, entry)
    stamp = entry["stamp"]
    if stamp and activation(stamp) > moment:
        pending.setdefault(key, {})[stamp] = entry
        return "pending"
    active[key] = entry
    return "unchanged" if entry["signature"] == before.get("signature") else "accepted"


def collect(
    client: publication.Client,
    items: list,
    active: dict,
    pending: dict,
    reports: list,
    moment: datetime,
) -> None:
    grouped = defaultdict(list)
    for item in items:
        key = "thermal" if item["key"] in PAIR else item["key"]
        grouped[key, item.get("stamp") or ""].append(item)
    for key, entry in list(active.items()):
        if not any(k == key for k, _ in grouped):
            reports.extend(
                report(i, "error", "Нет серии в реестре. Сохранена прежняя редакция", entry)
                for i in entry["files"].values()
            )
    for (key, _), batch in sorted(grouped.items()):
        files = {}
        failure = ""
        for item in batch:
            try:
                info = client.fetch(item)
                if info["key"] in files:
                    failure = "Неоднозначная редакция"
                files[info["key"]] = info
                item.update(info)
            except (SourceAccessError, SourceFormatError) as exc:
                item.update(http_status=exc.http_status)
                failure = str(exc)
        try:
            if failure or key == "unknown":
                raise SourceFormatError(failure or "Требуется проверка нового формата")
            old = ([active[key]] if key in active else []) + list(pending.get(key, {}).values())
            entry = prepare(client.directory, key, files, old)
            status = _accept(key, entry, active, pending, moment)
        except (SourceAccessError, SourceFormatError) as exc:
            reports.extend(report(i, "error", str(exc)) for i in batch)
        except Exception as exc:
            # Любой неожиданный формат локализован собственной серией. Содержимое
            # ячеек и подробности локальных путей не попадают в журнал пользователя.
            reports.extend(
                report(i, "error", f"Ошибка разбора {key} · {type(exc).__name__}") for i in batch
            )
        else:
            reports.extend(report(i, status, entry=entry) for i in batch)


def read(directory: Path, active: dict, archive: Path) -> SourcePriceList:
    docs = {}
    with ZipFile(archive, "w", compression=ZIP_STORED) as out:
        for key, entry in sorted(active.items()):
            for name, info in entry["files"].items():
                fmt = info["format"]
                out.write(check(directory, info, fmt), f"{name}/{name}.{fmt}")
            with gzip.open(
                check(directory, entry["snapshot"], "json.gz"), "rt", encoding="utf-8"
            ) as inp:
                docs[key] = json.load(inp)
        out.writestr("manifest.json", json.dumps(active, ensure_ascii=False, indent=2))
    return merge.build(docs, active)
