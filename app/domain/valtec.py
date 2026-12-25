# app/domain/valtec.py
"""Исполнение из публичной таблицы VALTEC. Номер строки и буквы колонок остаются проверяемыми."""

import re
from datetime import date
from urllib.parse import urlsplit

VERSION = "valtec-public-xlsx-v1"
LIMITATION = (
    "Публичный прайс VALTEC. Закупочная цена, валюта, НДС и единица продажи не подтверждены."
)
_QUOTES = str.maketrans({ch: "″" for ch in '”„“″"'})
_DASH = re.compile(r"(?<=\d)\s*[-–—−]\s*(?=\d)")
_RANGE = r"\d+(?:[.,]\d+)?(?:–\d+(?:[.,]\d+)?)?"
_INCH = r"(?:\d+\s+)?\d+(?:/\d+)?\s*″"


def website(url: str | None) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and parts.hostname in ("valtec.ru", "www.valtec.ru")


def public_source(source: dict) -> bool:
    config = source.get("config") or {}
    return bool(
        source.get("adapter") == "generic"
        and website(source.get("url"))
        and not any(
            config.get(k)
            for k in ("sheet", "sheets", "columns", "parser", "commercial", "key_field")
        )
    )


def publication(file: dict) -> date | None:
    url = file.get("source_url")
    if file.get("origin") != "website" or not website(url):
        return None
    match = re.fullmatch(
        r"/document/valtec-full-price-(\d{4}-\d\d-\d\d)\.xlsx", urlsplit(url).path, re.I
    )
    if match:
        return date.fromisoformat(match[1])
    return None


def clean(text: str) -> str:
    return _DASH.sub("–", " ".join(text.split()).translate(_QUOTES))


def contains(name: str, part: str) -> bool:
    def norm(s):
        return re.sub(r"\s+", "", clean(s).casefold().replace("—", "–").replace("-", "–"))

    return bool(
        re.search(
            r"(?<![\w./])" + r"\s*".join(map(re.escape, norm(part))) + r"(?![\w./])",
            clean(name).casefold().replace("—", "–").replace("-", "–"),
        )
    )


def parts(variant: str) -> list[str]:
    return [s.strip() for s in re.split(r";|,(?!\d)", clean(variant)) if s.strip()]


def title(name: str, variant: str, article: str) -> str:
    chunks = []
    for part in parts(variant):
        if part in {"0", "-", "—"}:
            continue
        if not contains(name, part) and not contains(", ".join(chunks), part):
            chunks.append(part)
    if chunks:
        name += " " + ", ".join(chunks)
    if article and not contains(name, article):
        name += " · " + article
    return name


def parameters(name: str, variant: str) -> list[dict]:
    result = []

    def add(label, value, unit=None):
        result.append(dict(name=label, value=value, unit=unit))

    for part in parts(variant):
        if re.fullmatch(_INCH, part):
            add("Размер", part)
        elif (m := re.fullmatch(rf"({_RANGE})\s*кПа", part, re.I)) and re.search(
            r"перепад\w* давления", name, re.I
        ):
            add("Диапазон перепада давления" if "–" in m[1] else "Перепад давления", m[1], "кПа")
        elif m := re.fullmatch(rf"({_RANGE})\s*л/ч", part, re.I):
            add("Расход", m[1], "л/ч")
        elif m := re.fullmatch(
            r"с имп(?:\.|ульсной) трубкой(?:\s+(\d+(?:[.,]\d+)?)\s*(м|мм))?", part, re.I
        ):
            add("Импульсная трубка", "есть")
            if m[1]:
                add("Длина импульсной трубки", m[1], m[2])
        elif m := re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(мм|см|м)", part):
            add("Размер", m[1], m[2])
        elif m := re.fullmatch(r"(\d+)\s*В", part):
            add("Напряжение питания", m[1], "В")
        elif part not in {"0", "-", "—"}:
            add("Уточнение исполнения по прайсу", part)
    return result


def describe(row: dict, name_cell: str):
    raw = row["raw"]
    n = row["row"]
    row["source_details"] = dict(
        profile="valtec_public",
        name=raw["name"],
        variant=raw.get("technical_characteristics") or "",
        article=raw.get("article") or "",
        sheet=row["sheet"],
        row=n,
        cell=f"E{n}",
        name_cell=name_cell,
        article_cell=f"B{n}",
        variant_cell=f"D{n}",
        header="Размер/количество",
        group=" / ".join(row["values"]["category_path"]),
    )
    display(row)


def display(row: dict, prior: dict | None = None):
    info = row["source_details"]
    variant = info["variant"]
    if not variant and prior:
        variant = prior["variant"]
        info["evidence"] = {
            k: prior[k] for k in ("edition", "sheet", "variant_cell", "variant", "article_cell")
        }
    row["values"]["name"] = title(info["name"], variant, info["article"])
    info["params"] = parameters(info["name"], variant)
