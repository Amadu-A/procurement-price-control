# app/domain/terms.py
"""Один индекс точных имён. Область применения и объект измерения независимы."""

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType
from uuid import NAMESPACE_URL, uuid5


@lru_cache(maxsize=50000)
def key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).casefold().replace("ё", "е").split())


def stable(*parts):
    return str(uuid5(NAMESPACE_URL, "procurement/terms/" + "\x1f".join(parts)))


def area_for(text):
    """Из вида изделия. Упоминание шкафа после «для» не меняет тип лампы."""
    head = re.split(r"\b(?:для|кроме|под)\b", key(text or ""), maxsplit=1)[0]
    m = re.search(
        r"\b(шкаф|кабель|провод|лампа|светильник|щит|насос|клапан|кран|автомат|коробка|фланец|лоток|датчик|двигатель|контактор|реле|выключатель|счетчик)\b",
        head,
    )
    return m[1] if m else (head.split()[0][:64] if head.split() else "")


@dataclass(frozen=True, slots=True)
class Term:
    id: str
    name: str
    relation: str = "canonical"
    alias_id: str | None = None
    area: str = ""
    role: str = ""
    scope: str = ""
    source: str = "dictionary"
    spelling: str = ""

    def metadata(self):
        return dict(
            definition_id=self.id,
            alias_id=self.alias_id,
            resolution=self.relation,
            resolution_source=self.source,
            area=self.area,
        )


class ExactIndex:
    def __init__(self, definitions, aliases):
        canonical = {}
        links = {}
        points = {}
        for d in definitions:
            entry = Term(
                str(d["id"]),
                d["name"],
                area=d["area"],
                role=d["spec"].get("role", ""),
                scope=d["spec"].get("scope", ""),
                source=d["source"],
                spelling=d["name"],
            )
            k = key(entry.name), entry.area
            if k in canonical:
                raise ValueError(f"Дублирующееся имя {entry.name}")
            canonical[k] = points[entry.id] = entry
        for a in aliases:
            d = points.get(str(a["definition_id"]))
            k = key(a["name"]), a["area"]
            if not d or (d.area and d.area != k[1]) or k in canonical or (k[0], "") in canonical:
                raise ValueError(f"Конфликт алиаса {a['name']}")
            alias = Term(
                d.id,
                d.name,
                a["relation"],
                str(a["id"]),
                a["area"],
                a["role"] or d.role,
                a["scope"] or d.scope,
                a["source"],
                a["name"],
            )
            if k in links:
                raise ValueError(f"Конфликт алиаса {a['name']}")
            links[k] = points[alias.alias_id] = alias
        self.points = MappingProxyType(points)
        self._canonical = MappingProxyType(canonical)
        self._links = MappingProxyType(links)

    def find(self, name, area=""):
        k = key(name)
        context = k, key(area)
        return (
            self._canonical.get(context)
            or self._canonical.get((k, ""))
            or self._links.get(context)
            or self._links.get((k, ""))
        )
