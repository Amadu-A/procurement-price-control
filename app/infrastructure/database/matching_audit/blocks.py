# app/infrastructure/database/matching_audit/blocks.py
"""Поиск пересечений исходных строк на разных карточках. Ключ не доказывает тождество."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator

from app.domain.product_identity import CodeIndex, bounded
from app.domain.specification_article_codes import article, valid_code
from app.domain.specification_measurements import NUMBER, OP, PAIR, measurements, operator
from app.domain.terms import area_for

_LIMIT = 96
_WEAK_LIMIT = 24
_EMPTY = {"", "-", "б/а", "нет", "без артикула", "n/a", "н/д", "б/н"}
_DIGIT = re.compile(r"\d")
_LETTER = re.compile(r"[^\W\d_]")
_CODE = re.compile(r"\w+(?:[-./+]\w+)*\**")
_STANDARD = re.compile(r"\b(?:гост|gost|дин|din|iso|iec|ту|ост|рал|ral|en)\s*(?:р\s*)?$")
_UNIT = re.compile(r'\s*(?:мм|см|м|кг|шт|вт|гц|л|в|а)\b|[×%″"]')
_TECH = re.compile(r"\d\s*(?:[xх×*]\s*\d|мм|см|квт|вт|кв|ка|ма|м[³3]/ч|[ав]\b|°)")
_NOMINAL = re.compile(rf"\b(dn|ду|pn|ру)\s*[:=]?\s*({OP})\s*({PAIR})(?!\d)")
_THREAD = re.compile(rf"\b[мm]\s*({NUMBER})\s*[xх×*]\s*({NUMBER})(?!\d)")
_MODEL = re.compile(r"\b(?:модель|марка|тип|серия)\s*[:=]?\s*([\w./+-]+)")

# До второго попадания ключ хранит лишь порядковый номер строки. В памяти нет payload,
# цен, карточек и декартова произведения пар. Один номер в нескольких индексах допустим.
type Index = dict[str | tuple, int | list[int]]


def _add(index: Index, key: str | tuple, position: int) -> None:
    value = index.get(key)
    if value is None:
        index[key] = position
    elif isinstance(value, int):
        if value != position:
            index[key] = [value, position]
    elif value[-1] != position:
        value.append(position)


def _codes(name: str) -> Iterator[str]:
    """Полные обозначения в названии. Составные коды с пробелами ищем вторым проходом в памяти."""
    for token in _CODE.finditer(name):
        value = token[0]
        if len(value) < 3 or not _DIGIT.search(value):
            continue
        if value.isdecimal():
            if len(value) < 5 or _UNIT.match(name, token.end()):
                continue
        elif not _LETTER.search(value):
            continue
        if valid_code(value) and bounded(name, *token.span()):
            if not _STANDARD.search(name[: token.start()]):
                yield value


def _facts(name: str, family: str) -> tuple:
    """Номиналы храним отдельно. Оси, единицы, диапазоны и операторы даёт общий разбор."""
    facts = []
    for kind, prefix, value in _NOMINAL.findall(name):
        role = "dn" if kind in {"ду", "dn"} else "pn"
        facts.append((role, operator(prefix), value.replace(",", ".")))
    for width, step in _THREAD.findall(name):
        facts.append(("резьба", width.replace(",", "."), step.replace(",", ".")))
    if _TECH.search(name):
        for item in measurements(name, family):
            facts.append(
                (item["role"], item.get("scope", ""), item["operator"], item["value"], item["unit"])
            )
    return tuple(sorted(facts))


def _index(rows: Iterable[dict], stats: dict) -> tuple[list[tuple], dict[str, Index]]:
    indices: dict[str, Index] = defaultdict(dict)
    offers = []
    names = []
    phrases = set()
    without_code = without_key = too_long = 0
    for pos, row in enumerate(rows):
        offers.append((str(row["id"]), str(row["product_id"]), str(row["supplier_id"])))
        name = article(row.get("original_name"))
        names.append(name)
        codes = set()
        for field in ("mpn_raw", "supplier_article"):
            raw = row.get(field) or ""
            code = article(raw)
            if code in _EMPTY:
                continue
            _add(indices[field], raw, pos)
            _add(indices["normalized"], code, pos)
            codes.add(code)
            if len(code) > 240:
                too_long += 1
            elif (
                not _CODE.fullmatch(code)
                or not _DIGIT.search(code)
                or (not _LETTER.search(code) and not code.isdecimal())
            ):
                phrases.add(code)
        without_code += not codes
        if not name:
            without_key += not codes
            continue
        _add(indices["title"], name, pos)
        if not _DIGIT.search(name):
            continue
        models = set(_codes(name))
        for model in models:
            _add(indices["designation"], model, pos)
        family = area_for(name)
        facts = _facts(name, family)
        if not facts or not family:
            continue
        if len(facts) > 1 or facts[0][0] == "резьба":
            _add(indices["type_parameters"], (family, facts), pos)
        # У буквенной марки без отдельного артикула важен хотя бы один явный параметр.
        for model in models | codes | set(_MODEL.findall(name)):
            _add(indices["type_model_parameters"], (family, model, facts), pos)
    if phrases:
        known = CodeIndex(phrases)
        for pos, name in enumerate(names):
            for model in known.mentions(name):
                _add(indices["designation"], model, pos)
    stats.update(
        scanned_offers=len(offers),
        no_explicit_code=without_code,
        no_key=without_key,
        fields_over_title_match_limit=too_long,
    )
    return offers, indices


def candidates(rows: Iterable[dict], stats: dict) -> Iterator[tuple[str, list[str]]]:
    """Читает по одной строке на активное предложение. Объединяет только равные наборы UUID."""
    offers, indices = _index(rows, stats)
    groups = defaultdict(set)
    by_kind = {}
    frequent = set()
    for kind, index in indices.items():
        limit = (
            _LIMIT
            if kind in {"mpn_raw", "supplier_article", "normalized", "title"}
            else _WEAK_LIMIT
        )
        counts = Counter(keys=len(index), limit=limit, frequent_keys=0, eligible_keys=0)
        for key, positions in index.items():
            # Упоминание в названии проверяется и против отдельных полей. Частая модель
            # не подавляет самостоятельное совпадение полных артикулов в других индексах.
            if (
                kind == "designation"
                and (direct := indices.get("normalized", {}).get(key)) is not None
            ):
                members = set(positions if isinstance(positions, list) else [positions])
                members.update(direct if isinstance(direct, list) else [direct])
                positions = sorted(members)
            if isinstance(positions, int) or len(positions) == 1:
                counts["singletons"] += 1
            elif len({offers[n][1] for n in positions}) == 1:
                counts["one_card"] += 1
            elif len(positions) > limit:
                counts["frequent_keys"] += 1
                counts["frequent_memberships"] += len(positions)
                counts["largest_skipped_key"] = max(counts["largest_skipped_key"], len(positions))
                frequent.update(positions)
            else:
                groups[tuple(positions)].add(kind)
                counts["eligible_keys"] += 1
        by_kind[kind] = dict(counts)
    indices.clear()
    covered = {n for group in groups for n in group}
    one_seller = sum(len({offers[n][2] for n in group}) == 1 for group in groups)
    stats.update(
        by_kind=by_kind,
        groups=len(groups),
        same_supplier_groups=one_seller,
        cross_supplier_groups=len(groups) - one_seller,
        frequent_offers=len(frequent),
        skipped_frequent_without_candidate=len(frequent - covered),
        candidate_offers=len(covered),
        candidate_products=len({offers[n][1] for n in covered}),
        no_candidate=len(offers) - len(covered),
    )
    for ids, labels in sorted(
        (sorted(offers[n][0] for n in group), kinds) for group, kinds in groups.items()
    ):
        yield "+".join(sorted(labels)), ids
