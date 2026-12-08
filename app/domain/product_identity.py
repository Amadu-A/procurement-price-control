# app/domain/product_identity.py
"""Точное сопоставление изделий по независимым признакам предложений поставщиков."""

import re
from collections import Counter, defaultdict
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations

from app.domain.catalog import normalized
from app.domain.xlsx_profile import normalize_unit

FIELDS = (
    "name",
    "article",
    "mpn",
    "brand",
    "manufacturer",
    "unit",
    "model",
    "series",
    "mark",
    "technical_characteristics",
    "size",
    "variant",
    "execution",
    "configuration",
    "kit",
)
CONSTRAINTS = FIELDS[2:]
_LIMIT = 96
_TOKEN = re.compile(r"\w+|[^\w\s]|\s+")
_PART = re.compile(r"[\w./+‐‑–-]")
_MARKER = re.compile(r"(?:\bарт(?:икул)?\.?|\bmpn|\bкод изделия)\s*[:№#]?\s*$")
_MEASURE = re.compile(r"^\s*(?:мм|см|м|шт|кг|гр|л|mm|cm|bar)\b|^\s*[″\"%×]")
_REFERENCE = re.compile(r"\b(?:для|аналог|совместим\w*|кроме|подходит|взамен)\b[^.;:]{0,100}$")
_EMPTY = {"", "-", "—", "б/а", "нет", "без артикула", "n/a", "н/д"}
_GENERIC = {
    "товар",
    "изделие",
    "модель",
    "позиция",
    "прайс",
    "шт",
    "арт",
    "артикул",
    "код",
    "mpn",
    "деталь",
    "кран",
    "труба",
}
_END = None


def known(values: Mapping) -> dict[str, str]:
    """Отбирает исходные непустые значения без подмены колонок."""
    return {
        key: str(values[key]).strip()
        for key in FIELDS
        if values.get(key) is not None and normalized(values[key]) not in _EMPTY
    }


@dataclass(frozen=True, slots=True)
class Evidence:
    values: dict[str, str]
    codes: frozenset[str]
    source: Hashable | None

    @classmethod
    def from_values(cls, values: Mapping, source: Hashable | None = None) -> "Evidence":
        """Нормализует фактические признаки одного предложения, сохраняя границы полей."""
        facts = {k: normalized(v) for k, v in known(values).items()}
        if unit := facts.get("unit"):
            facts["unit"] = normalized(normalize_unit(unit))
        codes = {facts[k] for k in ("mpn", "article") if k in facts}
        model = facts.get("model", "")
        if (
            model != facts.get("series")
            and any(c.isdigit() for c in model)
            and any(c.isalpha() for c in model)
        ):
            if len(model) >= 3 and " " not in model:
                codes.add(model)
        return cls(facts, frozenset(codes), source)


def conflict(left: Evidence, right: Evidence) -> str | None:
    """Возвращает первый известный конфликт, пропуская отсутствующие признаки."""
    return next(
        (
            k
            for k in CONSTRAINTS
            if left.values.get(k) and right.values.get(k) and left.values[k] != right.values[k]
        ),
        None,
    )


def bounded(text: str, start: int, end: int) -> bool:
    """Не обрезает слово или составной код перед точкой, дефисом и суффиксом."""
    for edge, step in ((start - 1, -1), (end, 1)):
        if 0 <= edge < len(text):
            char = text[edge]
            if char.isalnum() or char in "_/+‐‑–-":
                return False
            following = edge + step
            if (
                _PART.fullmatch(char)
                and 0 <= following < len(text)
                and _PART.fullmatch(text[following])
            ):
                return False
    return True


@lru_cache(maxsize=4096)
def literal(value: str) -> re.Pattern:
    return re.compile(re.escape(value))


def remove_literal(name: str, value: str) -> str:
    if not value:
        return name
    return literal(value).sub(lambda m: " " if bounded(name, *m.span()) else m[0], name)


def meaningful(name: str, code: str, brands: set[str]) -> str:
    rest = remove_literal(name, code)
    for brand in sorted(brands):
        rest = remove_literal(rest, brand)
    rest = re.sub(r"\b(?:арт(?:икул)?\.?|mpn|код изделия)\s*[:№#]?(?=\s|$)", " ", rest)
    rest = " ".join(re.sub(r"\(\s*\)|\[\s*\]", " ", rest).strip(" .,;:–—-").split())
    if any(len(word) >= 3 and word not in _GENERIC for word in re.findall(r"[^\W\d_]+", rest)):
        return rest
    return ""


class CodeIndex:
    """Префиксный индекс токенов только тех кодов, которые явно указаны в каталоге."""

    def __init__(self, codes: set[str]) -> None:
        self.root = {}
        for code in codes:
            if len(code) > 240:
                continue
            node = self.root
            for token in _TOKEN.findall(code):
                node = node.setdefault(token, {})
            node[_END] = code

    def mentions(self, name: str) -> dict[str, bool]:
        """Находит целые явно известные коды, отбрасывая размеры и ссылки на совместимость."""
        tokens = list(_TOKEN.finditer(name))
        found = {}
        for n, first in enumerate(tokens):
            node = self.root.get(first[0])
            j = n
            while node is not None:
                if code := node.get(_END):
                    start, end = first.start(), tokens[j].end()
                    if bounded(name, start, end):
                        marked = bool(_MARKER.search(name[:start]))
                        if not marked and _REFERENCE.search(name[:start]):
                            pass
                        elif marked or (not code.isdecimal() and len(code) >= 3):
                            found[code] = True
                        elif code.isdecimal() and not _MEASURE.search(name[end:]):
                            found.setdefault(code, False)
                j += 1
                node = node.get(tokens[j][0]) if j < len(tokens) else None
        return found


def decision(a: Evidence, b: Evidence, code: str, strong: bool) -> str:
    """Применяет матрицу к двум предложениям с общим полным кодом."""
    if reason := conflict(a, b):
        return reason
    left, right = a.values, b.values
    brands = {r[k] for r in (left, right) for k in ("brand", "manufacturer") if r.get(k)}
    an, bn = left.get("name", ""), right.get("name", "")
    if a.source is not None and a.source == b.source:
        # Разные ключи одного прайса с разными описаниями могут означать исполнения одного артикула.
        if not meaningful(an, code, brands) or meaningful(an, code, brands) != meaningful(
            bn, code, brands
        ):
            return "source_variants"
    if strong:
        same_origin = any(
            left.get(k) and left[k] == right.get(k) for k in ("brand", "manufacturer")
        )
        if same_origin:
            return "match"
        if any(
            r.get("model") == code and code not in (r.get("article"), r.get("mpn"))
            for r in (left, right)
        ):
            return "insufficient_evidence"
        for brand, other in ((left.get("brand"), bn), (right.get("brand"), an)):
            if brand and remove_literal(other, brand) != other:
                return "match"
        if (
            left.get("mpn") == right.get("mpn") == code
            and left.get("article")
            and right.get("article")
            and left["article"] != right["article"]
        ):
            return "match"
    if not left.get("brand") or not right.get("brand") or not strong:
        same = meaningful(an, code, brands)
        if same and same == meaningful(bn, code, brands):
            return "match"
    return "insufficient_evidence"


@dataclass(slots=True)
class Groups:
    members: list[tuple]
    reasons: Counter = field(default_factory=Counter)
    comparisons: int = 0


def group_products(records: Mapping[Hashable, Evidence]) -> Groups:
    """Строит однозначные группы. Промежуточная позиция не связывает разные исполнения."""
    anchors = defaultdict(set)
    for ident, item in records.items():
        for code in item.codes:
            anchors[code].add(ident)
    index = CodeIndex(set(anchors))
    named = defaultdict(dict)
    for ident, item in records.items():
        for code, strong in index.mentions(item.values.get("name", "")).items():
            if ident not in anchors[code]:
                # Несколько разных кодов в описании с собственным артикулом не подтверждают заменяемость.
                name = item.values.get("name", "")
                if any(remove_literal(name, own) != name for own in item.codes):
                    continue
                named[code][ident] = strong
    edges = defaultdict(set)
    rejected = Counter()
    compared = 0
    candidates = set()
    for code, explicit in sorted(anchors.items()):
        mentioned = named.get(code, {})
        bucket = explicit | mentioned.keys()
        if len(bucket) > _LIMIT:
            rejected["frequent_code"] += 1
            # Слабые упоминания в названиях не исключают точное сравнение явных артикулов.
            bucket = explicit
        if len(bucket) > _LIMIT:
            continue
        for a, b in combinations(sorted(bucket), 2):
            left, right = records[a], records[b]
            if not any(
                code in (item.values.get("mpn"), item.values.get("article"))
                for item in (left, right)
            ):
                continue
            candidates.update((a, b))
            if b in edges.get(a, ()):
                continue
            compared += 1
            result = decision(
                records[a], records[b], code, mentioned.get(a, True) and mentioned.get(b, True)
            )
            if result == "match":
                edges[a].add(b)
                edges[b].add(a)
            else:
                rejected[result] += 1
    ambiguous = set()
    for key, neighbors in edges.items():
        if len(neighbors) > _LIMIT or any(
            not (neighbors - {n}).issubset(edges[n]) for n in neighbors
        ):
            ambiguous.add(key)
    rejected["ambiguous"] += len(ambiguous)
    rejected["no_common_code"] = len(records.keys() - candidates)
    groups = []
    seen = set()
    for key in sorted(records):
        if key in seen:
            continue
        group = {key} if key in ambiguous else {key} | (edges.get(key, set()) - ambiguous)
        seen.update(group)
        groups.append(tuple(sorted(group)))
    return Groups(groups, +rejected, compared)
