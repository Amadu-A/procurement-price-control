# app/domain/product_identity.py
"""Точное сопоставление изделий по независимым признакам предложений поставщиков."""

import re
from collections import Counter, defaultdict
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from itertools import combinations, product

from app.domain.catalog import normalized
from app.domain.dreno import inlet
from app.domain.ld_fittings import fitting_conflict, ld_marking, normalize_ld, valve_medium
from app.domain.ldrf_identity import ldrf_conflict, technical_identity
from app.domain.rosma_identity import rosma_brand, rosma_code, rosma_conflict
from app.domain.rotorica import tool_model
from app.domain.source_conflicts import distinct_size, identity_measures, measure_conflict
from app.domain.vzlet_ter import supplied_signature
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
    "configuration_key",
    "kit",
)
CONSTRAINTS = FIELDS[2:]
_COMPARISONS = (*CONSTRAINTS, "ld_medium", "dreno_inlet")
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
# Для сопоставления свободного текста используем только полностью определённый дюймовый размер.
_INCH_VALUE = r"(?:\d+[\s‐‑–-])?\d+\s*/\s*\d+|\d+"
_INCH = re.compile(
    rf'(?<![\w./])(?:[rg]\s*)?({_INCH_VALUE})(?:\s*(["″]|дюйм\w*)|(?=\s|[,;)]|$)(?!\s*(?:мм|см|м|mm|cm|m)\b))(?![\w/])'
)
_SINGLE_INCH = re.compile(rf'({_INCH_VALUE})\s*(?:["″]|дюйм\w*)')
_EXECUTION = (
    re.compile(r"\b(прав|лев)(?:ый|ая|ое|ого|ой|ые)\b"),
    re.compile(r"\b(прям|углов)(?:ой|ый|ая|ое|ого|ые)\b"),
    re.compile(r"\b(несъ[её]мн|съ[её]мн)(?:ый|ая|ое|ого|ой|ым)\b"),
)
_BRAND_SECTION = re.compile(r"^\s*(?:бренд|марка(?:\s*\(бренд\))?)\s*:\s*(.+?)\s*$", re.I)
_CUTWOOL_MARK = re.compile(
    r"(?<![\w-])(?:cutwool[®\s]*)?((?:cl|mt|mp)(?:-[a-z]+)*(?:\s+(?:outside|\(нф\)))?)"
    r"\s+[мm](\d+)\s*[-–]\s*(\d+)\.(\d+)\.(\d+)(?![\w./-])"
)


def cutwool_marking(facts):
    """Принимает только полную маркировку производителя с тремя размерами и известным брендом."""
    brand = facts.get("brand", "")
    fields = [facts.get(k, "") for k in ("mpn", "model", "name")]
    if brand not in ("", "cutwool") or not (brand or any("cutwool" in value for value in fields)):
        return None
    for value in fields:
        if match := _CUTWOOL_MARK.search(value):
            if not _REFERENCE.search(value[: match.start()]):
                return match.groups()
    return None


def vector_boiler(facts: Mapping) -> bool:
    """Модель КВ без производителя и исполнения не идентифицирует котёл."""
    return facts.get("manufacturer") in {"ооо «вектор»", 'ооо "вектор"', "вектор"} and bool(
        re.fullmatch(r"кв-\d+(?:[.,]\d+)?", facts.get("model", ""))
    )


def boiler_marking(facts: Mapping) -> tuple | None:
    if not vector_boiler(facts):
        return None
    power = facts.get("technical_characteristics", "")
    if facts.get("execution") and re.fullmatch(r"\d+(?:[.,]\d+)?\s+квт", power):
        return ("vector_kv", facts["model"], power, facts["execution"])
    return None


def meter_kit_marking(facts: Mapping) -> tuple | None:
    """Без артикула считаем только подтверждённые исполнения комплектов заданного изготовителя."""
    if (
        "арматуры" not in facts.get("name", "")
        or "комплект" not in facts.get("name", "")
        or not re.fullmatch(r"[1-4](?:-ф)?", facts.get("execution", ""))
    ):
        return None
    fields = ("manufacturer", "execution", "size", "variant", "configuration")
    if all(facts.get(k) for k in fields):
        return ("vzlet_meter_kit", *(facts[k] for k in fields))
    return None


_VEDA_DRIVE = re.compile(
    r"^Преобразователь частоты (?:VEDA )?"
    r"(VF-(?:11|51|101)-P[A-Z0-9]+-\d{4}(?:-[A-ZА-Я0-9]+){4,})(?=\s|$)",
    re.I,
)


def known(values: Mapping) -> dict[str, str]:
    """Отбирает исходные непустые значения без подмены колонок."""
    result = {
        key: str(values[key]).strip()
        for key in FIELDS
        if values.get(key) is not None and normalized(values[key]) not in _EMPTY
    }
    if (
        values.get("param")
        and "configuration_key" not in result
        and "ТЭР" in result.get("name", "").upper()
    ):
        if signature := supplied_signature(values["param"]):
            result["configuration_key"] = signature
    result.update(identity_measures(values))
    if values.get("_ldrf"):
        result.update(
            (k, v) for k, v in values.items() if k.startswith("_ldrf") and k != "_ldrf_reason"
        )
    elif values.get("ldrf") or values.get("ldrf_peer"):
        result.update(technical_identity(values))
    if "brand" not in result:
        for section in reversed(values.get("category_path") or []):
            match = _BRAND_SECTION.fullmatch(section) if isinstance(section, str) else None
            if match and normalized(match[1]) not in _EMPTY:
                result["brand"] = match[1].strip()
                break
    # У дистрибьютора код заказа может совпасть при разном токе в полном обозначении.
    if "model" not in result and normalized(result.get("brand")) == "veda":
        if drive := _VEDA_DRIVE.match(result.get("name", "")):
            result["model"] = drive[1]
    if normalized(result.get("brand")) == "rotorica" and (model := tool_model(result)):
        result["model"] = model
    labels = {normalized(result[k]) for k in ("brand", "manufacturer") if k in result}
    for code_field in ("article", "mpn"):
        if code_field in result and normalized(result[code_field]) in labels:
            del result[code_field]
    return result


@dataclass(frozen=True, slots=True)
class Evidence:
    values: dict[str, str]
    codes: frozenset[str]
    source: Hashable | None

    @classmethod
    def from_values(cls, values: Mapping, source: Hashable | None = None) -> "Evidence":
        """Нормализует фактические признаки одного предложения, сохраняя границы полей."""
        facts = {k: normalized(v) for k, v in known(values).items()}
        normalize_ld(facts)
        if medium := valve_medium(facts):
            facts["ld_medium"] = medium[0]
        if size := inlet(facts):
            facts["dreno_inlet"] = size
        if facts.get("brand") and rosma_brand(facts["brand"]):
            facts["brand"] = "росма"
            for key in ("article", "mpn"):
                if article := rosma_code(facts.get(key)):
                    facts[key] = article.casefold()
        if vector_boiler(facts):
            facts["manufacturer"] = "ооо «вектор»"
            facts["model"] = facts["model"].replace(",", ".")
        if unit := facts.get("unit"):
            facts["unit"] = normalized(normalize_unit(unit))
        codes = {facts[k] for k in ("mpn", "article") if k in facts}
        if facts.get("configuration_key") and not complete_configuration(facts):
            # Артикул базовой номенклатуры не является кодом комплектации.
            return cls(facts, frozenset(), source)
        model = facts.get("model", "")
        if (
            model != facts.get("series")
            and any(c.isdigit() for c in model)
            and any(c.isalpha() for c in model)
        ):
            if len(model) >= 3 and " " not in model:
                codes.add(model)
        return cls(facts, frozenset(codes), source)


def complete_configuration(values: Mapping) -> tuple | None:
    """Сверяет явно заданное исполнение, не пытаясь восстановить его из базового кода."""
    fields = ("brand", "model", "execution", "size", "configuration")
    if all(values.get(k) for k in fields):
        return tuple(values[k] for k in fields)
    return None


def differences(left: Evidence, right: Evidence) -> dict[str, tuple[str, str]]:
    """Все известные расхождения по одному коду источника, без потери суффиксов."""
    return {
        k: (left.values[k], right.values[k])
        for k in (*_COMPARISONS, "article")
        if left.values.get(k) and right.values.get(k) and left.values[k] != right.values[k]
    }


def conflict(left: Evidence, right: Evidence) -> str | None:
    """Возвращает первый известный конфликт, пропуская отсутствующие признаки."""
    if reason := ldrf_conflict(left.values, right.values):
        return reason
    if left.values.get("_ldrf") == right.values.get("_ldrf") == "source":
        return "ldrf_distinct_ids"
    if ("dreno_inlet" in left.values) != ("dreno_inlet" in right.values):
        # Неполное обозначение B4 не позволяет выбрать вход даже при одном кандидате.
        return "insufficient_evidence"
    if distinct_size(left.values.get("name", ""), right.values.get("name", "")):
        return "size"
    if reason := measure_conflict(left.values, right.values):
        return reason
    return next(
        (
            k
            for k in _COMPARISONS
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


def inch_size(value: str) -> str:
    """Сохраняет целую часть смешанной дроби при разных обозначениях в каталогах."""
    return re.sub(r"[\s‐‑–-]+", " ", re.sub(r"\s*/\s*", "/", value))


def size_in_field(values: Mapping) -> str | None:
    value = values.get("technical_characteristics", "").replace("′′", '"').replace("⁄", "/")
    match = _SINGLE_INCH.fullmatch(value)
    return inch_size(match[1]) if match else None


def sizes_in_title(title: str) -> set[str]:
    title = title.replace("⁄", "/").replace("′′", '"')
    return {inch_size(m[1]) for m in _INCH.finditer(title) if m[2] or "/" in m[1]}


def matching_variant(spec: Mapping, other: Mapping, code: str, brands: set[str]) -> bool:
    """Сверяет одиночный типоразмер с названием второго предложения и описанием изделия."""
    size = size_in_field(spec)
    if not size:
        return False
    title = meaningful(spec.get("name", ""), code, brands)
    other_title = meaningful(other.get("name", ""), code, brands)
    if (
        not title
        or not other_title
        or _REFERENCE.search(title)
        or _REFERENCE.search(other_title)
        or bool(re.search(r"\b(?:набор|комплект)\b", title))
        != bool(re.search(r"\b(?:набор|комплект)\b", other_title))
        or re.search(r"\bбез\b|\d\s*[xх×]\s*\d", other_title)
    ):
        return False
    if sizes_in_title(other_title) != {size}:
        return False
    words = set(re.findall(r"[^\W\d_]{4,}", title)) - _GENERIC
    return len(words.intersection(re.findall(r"[^\W\d_]{4,}", other_title))) >= 2


def grandfar_conflict(spec: Mapping, other: Mapping, code: str) -> bool:
    """Проверяет полное обозначение и явно указанные исполнения насоса в чужом названии."""
    if (
        spec.get("brand") != "grandfar"
        or spec.get("manufacturer") != "grandfar group"
        or not spec.get("model")
    ):
        return False
    title = other.get("name", "")
    if code != spec.get("model") or (not code.endswith("*") and code + "*" in title):
        return True
    if not (
        other.get("brand") == "grandfar"
        or other.get("manufacturer") == "grandfar group"
        or re.search(r"\bgrandfar\b", title)
    ):
        return True
    if re.search(r"\bнасос\b" if code.startswith("acs-") else r"\bмуфта\b", title):
        return True
    text = remove_literal(title, code)
    if variant := spec.get("variant"):
        voltage = re.findall(r"\b(\d{3})\s*[вv]\b", text)
        if voltage and set(voltage) != {variant.split()[0]}:
            return True
    power = spec.get("configuration", "")
    if re.fullmatch(r"\d+(?:\.\d+)? вт", power):
        for value, prefix in re.findall(r"\b(\d+(?:[.,]\d+)?)\s*(к?)вт\b", text):
            if Decimal(value.replace(",", ".")) * (1000 if prefix else 1) != Decimal(
                power.split()[0]
            ):
                return True
    if size := spec.get("size"):
        pairs = re.findall(r"\b(\d+)\s*[хx×]\s*(\d+)\s*мм\b", text)
        if pairs and any(f"{a}×{b} мм" != size for a, b in pairs):
            return True
    wheel = spec.get("execution", "")
    if wheel.startswith("материал рабочего колеса"):
        material = re.search(r"рабочее колесо(?: из)?\s*[:–-]?\s*(чугун|нержав)", text)
        if material and material[1] not in wheel:
            return True
    return False


def shimge_conflict(spec: Mapping, other: Mapping, code: str) -> bool:
    """Артикул дистрибьютора не заменяет полную модель и напряжение SHIMGE."""
    model = spec.get("model")
    if spec.get("brand") != "shimge" or not model or spec.get("mpn") != model:
        return False
    title = other.get("name", "")
    if (
        code == spec.get("article")
        and model not in (other.get("model"), other.get("mpn"))
        and remove_literal(title, model) == title
    ):
        return True
    voltage = re.fullmatch(r"(\d{3}) в", spec.get("variant", ""))
    if not voltage:
        return False
    stated = set(re.findall(r"(?<!\d)(\d{3})\s*[вv]\b", remove_literal(title, model)))
    return bool(stated and voltage[1] not in stated)


def decision(a: Evidence, b: Evidence, code: str, strong: bool) -> str:
    """Применяет матрицу к двум предложениям с общим полным кодом."""
    if reason := conflict(a, b):
        return reason
    left, right = a.values, b.values
    if reason := rosma_conflict(left, right, code):
        return reason
    if left.get("configuration_key") or right.get("configuration_key"):
        full = complete_configuration(left)
        if not full or full != complete_configuration(right) or a.source == b.source:
            return "insufficient_evidence"
    if grandfar_conflict(left, right, code) or grandfar_conflict(right, left, code):
        return "execution"
    if shimge_conflict(left, right, code) or shimge_conflict(right, left, code):
        return "execution"
    if (mark := ld_marking(left)) and (other := ld_marking(right)):
        if mark != other or fitting_conflict(left, right):
            return "execution"
    if vector_boiler(left) or vector_boiler(right):
        marking = boiler_marking(left)
        if not marking or marking != boiler_marking(right):
            return "insufficient_evidence"
    brands = {r[k] for r in (left, right) for k in ("brand", "manufacturer") if r.get(k)}
    an, bn = left.get("name", ""), right.get("name", "")
    if a.source is not None and a.source == b.source:
        # Разные ключи одного прайса с разными описаниями могут означать исполнения одного артикула.
        if not meaningful(an, code, brands) or meaningful(an, code, brands) != meaningful(
            bn, code, brands
        ):
            return "source_variants"
    if strong:
        for spec, name in ((left, bn), (right, an)):
            if size := size_in_field(spec):
                named_sizes = sizes_in_title(remove_literal(name, code))
                if named_sizes and named_sizes != {size}:
                    return "size"
        for pattern in _EXECUTION:
            first, second = set(pattern.findall(an)), set(pattern.findall(bn))
            if first and second and first.isdisjoint(second):
                return "execution"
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
        if (
            a.source != b.source
            and len(code) >= 5
            and any(c.isalpha() for c in code)
            and any(c.isdigit() for c in code)
            and (left.get("article") == code or right.get("article") == code)
            and (
                matching_variant(left, right, code, brands)
                or matching_variant(right, left, code, brands)
            )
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


def join_order_pairs(
    groups: Groups,
    records: Mapping[Hashable, Evidence],
    pairs: list[tuple[Hashable, Hashable]],
    ambiguous: set[Hashable],
) -> None:
    """Соединяет однозначные группы двух серий по подтверждённым исходным кодам заказа."""
    participants = {key for pair in pairs for key in pair}
    positions = {
        key: i for i, group in enumerate(groups.members) for key in group if key in participants
    }
    distinct = [(a, b) for a, b in pairs if positions[a] != positions[b]]
    uses = Counter(positions[key] for pair in distinct for key in pair)
    for a, b in distinct:
        i, j = positions[a], positions[b]
        left, right = groups.members[i], groups.members[j]
        sources = {records[a].source, records[b].source}
        if (
            uses[i] > 1
            or uses[j] > 1
            or len(left) + len(right) > _LIMIT
            or any(
                key in ambiguous or (key not in (a, b) and records[key].source in sources)
                for key in (*left, *right)
            )
        ):
            groups.reasons["order_ambiguous"] += 1
            continue
        first, second = records[a].values, records[b].values
        if not all(first.get(k) and first[k] == second.get(k) for k in ("name", "brand")):
            continue
        if any(
            conflict(records[x], records[y])
            or (
                records[x].values.get("article")
                and records[y].values.get("article")
                and records[x].values["article"] != records[y].values["article"]
            )
            for x, y in product(left, right)
        ):
            groups.reasons["order_conflict"] += 1
            continue
        groups.members[i] = tuple(sorted((*left, *right)))
        groups.members[j] = ()
    groups.members = [g for g in groups.members if g]


def group_products(
    records: Mapping[Hashable, Evidence],
    *,
    order_pairs: list[tuple[Hashable, Hashable]] | None = None,
    established_order_pairs: tuple[tuple[Hashable, Hashable], ...] = (),
) -> Groups:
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
    marks = defaultdict(list)
    for ident, record in records.items():
        if signature := record.values.get("configuration_key"):
            marks["configuration", signature].append(ident)
            continue
        if (
            mark := cutwool_marking(record.values)
            or boiler_marking(record.values)
            or ld_marking(record.values)
            or meter_kit_marking(record.values)
        ):
            marks[mark].append(ident)
    for marking, marked in marks.items():
        if len(marked) > _LIMIT:
            continue
        for a, b in combinations(marked, 2):
            left, right = records[a], records[b]
            if marking[0] == "ld" and fitting_conflict(left.values, right.values):
                continue
            same_publication = (
                marking[0] == "ld"
                and left.values.get("name") == right.values.get("name")
                and left.codes == right.codes
            )
            if (left.source != right.source or same_publication) and not conflict(left, right):
                edges[a].add(b)
                edges[b].add(a)
                candidates.update((a, b))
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
    # Две проверенные публикации одного предложения уже принадлежат одной карточке.
    # Общий артикул в их названиях даёт одну альтернативу, если совпали все соседи.
    for a, b in established_order_pairs:
        neighbors = edges.get(a)
        if not neighbors or neighbors != edges.get(b) or len(neighbors) + 2 > _LIMIT:
            continue
        left, right = records[a], records[b]
        if (
            conflict(left, right)
            or not all(
                left.values.get(k) and left.values[k] == right.values.get(k)
                for k in ("name", "brand")
            )
            or (
                left.values.get("article")
                and right.values.get("article")
                and left.values["article"] != right.values["article"]
            )
            or any(records[n].source in (left.source, right.source) for n in neighbors)
        ):
            continue
        edges[a].add(b)
        edges[b].add(a)
    ambiguous = set()
    for key, neighbors in edges.items():
        if len(neighbors) > _LIMIT or any(
            not (neighbors - {n}).issubset(edges[n]) for n in neighbors
        ):
            ambiguous.add(key)
    rejected["ambiguous"] += len(ambiguous)
    if order_pairs:
        candidates.update(key for pair in order_pairs for key in pair)
    rejected["no_common_code"] = len(records.keys() - candidates)
    groups = []
    seen = set()
    for key in sorted(records):
        if key in seen:
            continue
        group = {key} if key in ambiguous else {key} | (edges.get(key, set()) - ambiguous)
        seen.update(group)
        groups.append(tuple(sorted(group)))
    result = Groups(groups, +rejected, compared)
    if order_pairs:
        join_order_pairs(result, records, order_pairs, ambiguous)
    return result
