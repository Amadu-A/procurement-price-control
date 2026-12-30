# app/infrastructure/sources/kipa_bundle.py
"""Повторяемый архив оригиналов и координаты строк общего прайса КИПА."""

import json
import re
from collections import Counter
from pathlib import Path
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.domain.kipa import PARTS
from app.infrastructure.storage import digest


def edition(filename: str) -> str | None:
    match = re.search(r"(?<!\d)(\d{4}-\d+)(?!\d)", filename)
    return match[1] if match else None


def manual(filename: str, sha: str, size: int) -> dict:
    file = dict(filename=filename, sha256=sha, size=size, url=None)
    return dict(edition=edition(filename), url=None, files={code: dict(file) for code in PARTS})


def attach(document: SourcePriceList, manifest: dict) -> None:
    files = manifest["files"]
    rows, models = Counter(), Counter()
    manifest["fingerprint"] = fingerprint([(code, files[code]["sha256"]) for code in PARTS])
    for item in document.rows:
        raw = item["raw"]
        code = raw["kipa_part"]
        file = files[code]
        rows[code] += 1
        models[code] += int(item["primary"])
        origin = dict(
            code=code,
            edition=manifest["edition"],
            url=file["url"],
            filename=file["filename"],
            sha256=file["sha256"],
            sheet=raw["sheet"],
            row=raw["row"],
            cell=raw["price_cell"],
        )
        item["source_details"]["kipa"] = raw["kipa_file"] = origin
        raw["document_url"] = file["url"]
    for code in PARTS:
        files[code].update(rows=rows[code], models=models[code])
    document.counts["kipa"] = manifest
    if manifest["url"]:
        document.counts["file_format"] = "zip"


def _passport(manifest: dict) -> bytes:
    # Не включаем время загрузки и вычисляемую статистику конкретной версии парсера.
    fields = ("url", "final_url", "filename", "sha256", "size")
    files = {code: {k: info.get(k) for k in fields} for code, info in manifest["files"].items()}
    data = dict(edition=manifest["edition"], url=manifest["url"], files=files)
    return json.dumps(data, ensure_ascii=False, sort_keys=True).encode()


def save(path: Path, folder: Path, manifest: dict) -> None:
    """Фиксированные имена, порядок, атрибуты и дата ZIP независимо от ОС."""
    with ZipFile(path, "w") as archive:
        for name in ["manifest.json", *(f"{code}.xlsx" for code in PARTS)]:
            data = _passport(manifest) if name == "manifest.json" else (folder / name).read_bytes()
            info = ZipInfo(name)
            info.create_system = 3
            archive.writestr(info, data)


def unpack(path: Path, folder: Path, manifest: dict, limit: int) -> None:
    """Читаем только наши четыре имени, дополнительно сверяем размеры и контрольные суммы."""
    expected = ["manifest.json", *(f"{code}.xlsx" for code in PARTS)]
    try:
        with ZipFile(path) as archive:
            if (
                archive.namelist() != expected
                or any(info.compress_type != ZIP_STORED for info in archive.infolist())
                or archive.read("manifest.json") != _passport(manifest)
            ):
                raise SourceFormatError("Не совпадает состав архива КИПА")
            for code in PARTS:
                name = f"{code}.xlsx"
                details = manifest["files"][code]
                size = archive.getinfo(name).file_size
                if size != details["size"] or not 0 < size <= limit:
                    raise SourceFormatError(f"КИПА · неверный размер файла {code}")
                limit -= size
                target = folder / name
                target.write_bytes(archive.read(name))
                if digest(target) != details["sha256"]:
                    raise SourceFormatError(f"КИПА · нарушена целостность файла {code}")
    except BadZipFile as exc:
        raise SourceFormatError("Повреждён комплект КИПА") from exc
