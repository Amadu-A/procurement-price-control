# app/infrastructure/sources/fiztech/publication.py
"""Выбор ссылки только своей серии на странице публикации ФИЗТЕХ."""

import re
from collections.abc import Callable
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit

from app.application.source_ports import SourceFormatError
from app.application.supplier_enrichment import supplier_url
from app.infrastructure.sources.http_auth import document
from app.infrastructure.sources.publication import Candidate, latest, local_text
from app.infrastructure.sources.santech.rules import dates

from .common import clean

_SERIES = {
    "gauges": ("манометры", "манометры"),
    "thermometers": ("термометры", "термометры"),
    "equipment": ("дополнительное оборудование", "дополнительное оборудование"),
    "spares": ("зип", "запасных частей"),
}
_INVISIBLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)


def series_code(source: dict) -> str:
    """Проверка подключения передаёт профиль, у импорта также есть ключ источника."""
    series = source["config"].get("fiztech_series")
    code = source.get("code") or f"fiztech-{series}"
    if code not in {f"fiztech-{k}" for k in _SERIES} or (series and code != f"fiztech-{series}"):
        raise SourceFormatError("Не определена серия ФИЗТЕХ")
    return code


def _normalized(text: str) -> str:
    return clean(re.sub(r"[-‐‑‒–—«»“”„\"'_\s]+", " ", clean(text))).casefold()


def _hidden(node) -> bool:
    return (
        node.tag in {"template", "script", "style", "noscript"}
        or "hidden" in node.attrib
        or "disabled" in node.attrib
        or node.get("aria-hidden", "").lower() == "true"
        or node.get("aria-disabled", "").lower() == "true"
        or not {"hidden", "visually-hidden", "d-none", "ss-d-none"}.isdisjoint(
            node.get("class", "").split()
        )
        or bool(_INVISIBLE.search(node.get("style", "")))
    )


def select_file(
    body: bytes, base: str, code: str, hosts: set[str], modified: Callable
) -> Candidate:
    """Сравниваем в NFC, запрос всегда по исходной форме пути и параметров."""
    title, filename = _SERIES[code.removeprefix("fiztech-")]
    page = document(body)
    for node in page.xpath(
        "//*[self::script or self::style or self::template or self::noscript or @class or @hidden or @disabled or @aria-hidden or @aria-disabled or @style]"
    ):
        if node.getparent() is not None and _hidden(node):
            node.drop_tree()
    candidates = []
    for node in page.xpath("//a[@href]"):
        label = clean(" ".join(node.itertext()))
        if not re.search(rf"\bскачать прайс лист {title} фт\b", _normalized(label)):
            continue
        href = node.get("href").strip()
        if not href or any(c == "\\" or ord(c) < 32 for c in href):
            continue
        try:
            raw = urldefrag(urljoin(base, href))[0]
            url = quote(raw, safe=":/?&=%+;,@!$'()*[]")
            parsed = urlsplit(url)
        except ValueError:
            continue
        if not supplier_url(url) or parsed.scheme != "https" or parsed.hostname not in hosts:
            continue
        name = unquote(parsed.path.rsplit("/", 1)[-1])
        if not name.lower().endswith(".pdf") or not re.search(
            rf"\bпрайс лист {filename}\b", _normalized(name)
        ):
            continue
        # Параметр t не определяет дату публикации.
        day = max(dates(f"{label} {name} {local_text(node)}"), default=None)
        candidates.append(Candidate(url, day, (1, 1, 1), extension="pdf"))
    return latest(candidates, modified)
