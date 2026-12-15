# app/domain/specification_article_matching.py
"""Пакетный поиск явных артикулов и полных обозначений в исходном наименовании."""

import re
import unicodedata

from app.domain.product_identity import CodeIndex
from app.domain.specification_characteristic_matching import (
    brand_agrees,
    canonical,
    descriptions,
    essentials,
    product_type,
)

_TOKEN = re.compile(r"[\w]+(?:[-‐‑./+][\w]+)*")


def article(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).lower().split())


def possible_codes(name: str) -> set[str]:
    tokens = list(_TOKEN.finditer(article(name)))
    return {
        " ".join(t[0] for t in tokens[start:end])
        for start in range(len(tokens))
        for end in range(start + 1, min(start + 4, len(tokens)) + 1)
        if any(c.isdigit() for t in tokens[start:end] for c in t[0])
    }


def exact_match(row: dict, hits: dict, cards: dict) -> str | None:
    code = article(row["article"])
    name = article(row["name"])
    codes = (
        {code}
        if code
        else {
            k
            for k, strong in CodeIndex(possible_codes(name) & hits.keys()).mentions(name).items()
            if strong
        }
    )
    selected = set()
    for key in codes:
        for ident in hits.get(key, []):
            card = cards.get(ident)
            if not card or card.get("configuration_key") or not brand_agrees(row["brand"], card):
                continue
            needed = essentials(name) - {canonical(key)}
            kind = product_type(name)
            if any(
                needed <= essentials(description)
                and (not kind or not product_type(description) or product_type(description) == kind)
                for description in descriptions(card)
            ):
                selected.add(ident)
    return selected.pop() if len(selected) == 1 else None
