# app/domain/specification_characteristic_matching.py
"""Проверка обязательных фрагментов по одному описанию изделия."""

import html
import re
import unicodedata
from functools import lru_cache

from app.domain.characteristics import dictionary

_SPACES = re.compile(r"\s+")
# Размеры и обозначения проверяются целиком даже при неполном ответе модели.
_TECH = re.compile(
    r"(?<!\w)(?:dn\s*\d+(?:[.,]\d+)?|pn\s*\d+(?:[.,]\d+)?|ст\s*\d+|"
    r"(?:m\s*)?\d+(?:[.,]\d+)?(?:x\d+(?:[.,]\d+)?)+|"
    r"\d+(?:[.,]\d+)?\s*(?:мм|квт|мпа|бар|вт|ма|кв|гц|см|кг|в|а)|"
    r"гост\s*[\d.]+-\d+|[а-яa-z]{2,}[-\w./]*\d[\w./-]*)"
    r"(?![\w]|[.,]\d)"
)
_EXECUTIONS = (
    ("плоский", "воротниковый"),
    ("левый", "правый"),
    ("прямой", "угловой"),
    ("стальной", "латунный", "чугунный", "полипропиленовый"),
    ("паронитовая", "резиновая"),
)
_TYPES = set(
    "адаптер металлорукав кабель провод фланец труба болт гайка шайба прокладка насос выключатель клапан кран тиски рамка счетчик термометр".split()
)


def product_type(name: str) -> str:
    return next((w for w in re.findall(r"\w+", canonical(name)) if w in _TYPES), "")


def canonical(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    text = re.sub(r"(?<=\d)\s+(?=(?:мм|см|квт|мпа|бар|вт|ма|кв|гц|кг|в|а)\b)", "", text)
    text = re.sub(r"(?<=\d)\s*[хx×*]\s*(?=\d)", "x", text)
    text = re.sub(r"(?<!\w)[мm]\s*(?=\d+x)", "m", text)
    for pattern, replacement in ((r"(?:ду|dn)", "dn"), (r"(?:ру|pn)", "pn"), (r"ст\.?", "ст")):
        text = re.sub(r"(?<!\w)" + pattern + r"\s*(?=\d)", replacement, text)
    return _SPACES.sub(
        " ", text.translate(str.maketrans({"‑": "-", "‐": "-", "–": "-", "—": "-"}))
    ).strip()


def contains(text: str, fragment: str) -> bool:
    return bool(fragment and re.search(r"(?<!\w)" + re.escape(fragment) + r"(?!\w|[.,]\d)", text))


def essentials(name: str) -> set[str]:
    text = canonical(name)
    return set(_TECH.findall(text)) | {
        word for family in _EXECUTIONS for word in family if contains(text, word)
    }


@lru_cache(maxsize=8192)
def organization(value: str) -> str:
    """Убирает оформление юридического имени только при поиске и сравнении."""
    value = canonical(html.unescape(value))
    value = re.sub(r"""[«»"“”„']""", " ", value)
    value = re.sub(
        r"\b(?:ооо|зао|оао|пао|ао|общество с ограниченной ответственностью|акционерное общество)\b",
        " ",
        value,
    )
    return _SPACES.sub(" ", value).strip()


def brand_agrees(brand: str, candidate: dict) -> bool:
    if not brand:
        return True
    wanted = organization(brand)
    identity = [
        organization(str(candidate.get(k) or "")) for k in ("brand", "manufacturer", "name")
    ]
    if wanted and any(contains(x, wanted) for x in identity):
        return True
    for relation in dictionary().data["normalization"]["brand_relations"]:
        if wanted == relation["organization"] and contains(identity[-1], relation["series"]):
            if any(
                contains(x, relation["manufacturer"]) or x == relation["brand"] for x in identity
            ):
                return True
    return False


def descriptions(candidate: dict) -> list[str]:
    structured = " ".join(
        str(candidate.get(k) or "") for k in ("model", "mpn", "technical_characteristics")
    )
    return [
        canonical(f"{name} {structured}")
        for name in (candidate["name"], *candidate.get("names", []))
    ]


def name_match(source: dict, features: dict, ranked: list, cards: dict) -> tuple | None:
    kind = canonical(features.get("product_type", ""))
    required = {canonical(x) for x in features.get("characteristics", []) if x.strip()}
    if not kind or not required:
        return None
    required |= essentials(source["name"]) | essentials(source.get("note", ""))
    accepted = []
    for ident, score in ranked:
        card = cards.get(ident)
        if not card or not brand_agrees(source.get("brand", ""), card):
            continue
        for description in descriptions(card):
            if contains(description, kind) and all(contains(description, x) for x in required):
                signature = (
                    essentials(description),
                    canonical(str(card.get("brand") or "")),
                    canonical(str(card.get("model") or "")),
                )
                accepted.append((ident, score, signature))
                break
    # Различающиеся исполнения кандидатов требуют дополнительного исходного признака.
    if not accepted or any(item[2] != accepted[0][2] for item in accepted[1:]):
        return None
    return max(accepted, key=lambda row: row[1])[:2]
