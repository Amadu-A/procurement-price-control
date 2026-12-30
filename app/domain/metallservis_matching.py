# app/domain/metallservis_matching.py
"""Размеры московского прайса. Сравнение ведётся по одному варианту конкретной строки."""

import re
from collections import defaultdict
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.domain.specification_characteristic_matching import canonical
from app.domain.specification_quantities import unit

_NUM = r"\d+(?:\.\d+)?"
_KIND = re.compile(
    r"\b(труба|лист|анкер|болт|круг|шестигранник|квадрат|фланец|профнастил|двутавр|сетка|проволока|трос)\b"
)
_DN = "Номинальный диаметр"
_OD = "Наружный диаметр"
_WALL = "Толщина стенки"
_DIAMETER = "Диаметр"
_PRESSURE = "Номинальное давление"
_MEASURES = {
    _DN: r"dn",
    _OD: r"наружный\s+диаметр|дн",
    _PRESSURE: r"pn|[рp][уy]",
    _WALL: r"толщин[аы]\s+стенки(?:\s+трубы)?|стенк[аи]",
    "Толщина": r"толщин[аыой]+|толщ\.?",
    "Ширина": r"ширин[аы]",
    "Высота": r"высот[аы]",
    "Длина": r"длин[аы]",
    _DIAMETER: r"диаметр(?:ом|а)?|[dø⌀ф]",
    "Размер": r"размер",
}
_CHAIN = re.compile(
    rf"(?<![\w.])(?P<prefix>dn|[ø⌀dфmм])?\s*(?P<a>{_NUM})x(?P<b>{_NUM})(?:x(?P<c>{_NUM}))?(?:мм)?(?![\w.])"
)
_MARK = re.compile(
    r"\b(?:ст\d+\w*|aisi\s*\d+\w*|ral\s*\d+|гк|хк|н/обр|обр|узк|забивной|воротниковый|плоский|оцинк|zn\d*|\d+м)\b"
)


def _text(text: str) -> str:
    text = canonical(text)
    for pattern, replacement in (
        (r"\bтрубы\b", "труба"),
        (r"\bлистовая\b", "лист"),
        (r"\bсталь кровельная\b", "лист кровельная"),
        (r"\bсталь лист\b|\bлист стальной\b", "лист"),
        (r"\b(?:г/к|горячекатан\w*)\b", "гк"),
        (r"\b(?:х/к|холоднокатан\w*)\b", "хк"),
        (r"\bводогазопров\w*\.?", "вгп"),
        (r"\bпрямоуг\w*", "прямоугольная"),
        (r"\bоцинк\w*", "оцинк"),
        (r"\bбалки двутавровые\b", "двутавр"),
        (r"\bгост\s*(?=\d)", "гост"),
    ):
        text = re.sub(pattern, replacement, text)
    return text


def _sizes(text: str, kind: str) -> tuple[dict, str]:
    sizes = defaultdict(set)

    def put(role, value):
        sizes[role].add(Decimal(value))

    def chain(m):
        a, b, c = m["a"], m["b"], m["c"]
        if kind == "труба" and m["prefix"] not in {"м", "m"}:
            if c or "прямоугольная" in text or "профильная" in text:
                put("Ширина", a)
                put("Высота", b)
                if c:
                    put(_WALL, c)
            else:
                put(_DN if m["prefix"] == "dn" else _OD, a)
                put(_WALL, b)
        elif not c and kind in {"анкер", "болт"}:
            put(_DIAMETER, a)
            put("Длина", b)
        elif not c and kind == "сетка":
            put("Размер ячейки", a)
            put("Диаметр проволоки", b)
        else:
            return m[0]
        return " "

    rest = _CHAIN.sub(chain, text)
    for name, expr in _MEASURES.items():
        role = name
        if kind == "труба":
            role = {_DIAMETER: _OD, "Толщина": _WALL}.get(name, name)

        def capture(match, field=role):
            put(field, match[1])
            return " "

        rest = re.sub(rf"(?<!\w)(?:{expr})\s*[:=]?\s*({_NUM})(?:мм)?(?![\w.])", capture, rest)
    if kind in {"анкер", "болт", "трос"}:
        rest = re.sub(
            rf"\b({kind}(?:\s+забивной)?)\s+[мm]?({_NUM})\b",
            lambda m: _with_size(m, sizes, _DIAMETER),
            rest,
        )
    if kind == "двутавр":
        rest = re.sub(rf"\b(двутавр)\s*({_NUM})", lambda m: _with_size(m, sizes, "Размер"), rest)
    default = {
        "лист": "Толщина",
        "профнастил": "Толщина",
        "круг": _DIAMETER,
        "проволока": _DIAMETER,
        "шестигранник": "Размер",
        "квадрат": "Размер",
        "труба": _WALL,
        "анкер": "Длина",
        "болт": "Длина",
    }
    if kind in default:
        rest = re.sub(
            rf"(?<![\w.,-])()({_NUM})мм\b", lambda m: _with_size(m, sizes, default[kind]), rest
        )
    return sizes, rest


def _with_size(match, sizes, role):
    sizes[role].add(Decimal(match[2]))
    return match[1] + " "


def tube_filter(row: dict) -> list[dict]:
    """Стенка в прайсе вынесена из названия. Ищем её вместе с сечением в той же строке."""
    text = _text(" ".join([row.get("name") or "", row.get("note") or ""]))
    kind = _KIND.search(text)
    if not kind or kind[1] != "труба":
        return []
    sizes, _ = _sizes(text, "труба")
    for fields in [(_DN, _WALL), (_OD, _WALL), ("Ширина", "Высота", _WALL)]:
        if all(len(sizes.get(key, ())) == 1 for key in fields):
            return [
                dict(name=key, value=decimal_text(next(iter(sizes[key]))), unit="мм")
                for key in fields
            ]
    return []


def _tokens(text):
    return set(re.findall(r"\w+(?:[./-]\w+)*", text))


def assess(row: dict, detail: dict, *, issue: str | None = None) -> dict:
    """Не используем соседние варианты одного названия или сведения других продавцов."""
    title = _text(detail["name"])
    text = _text(" ".join([row.get("name") or "", row.get("note") or ""]))
    terms = detail["metallservis"]
    kind_match = _KIND.search(text)
    kind = kind_match[1] if kind_match else ""
    actual = _KIND.search(title)
    same = bool(kind and actual and kind == actual[1])
    required, rest = _sizes(text, kind)
    params = detail["params"]
    measures = defaultdict(set)
    confirmed, missing, conflicts = [], [], []
    for field in params:
        if (field["unit"] == "мм" or field["name"] in {_PRESSURE, "Размер"}) and re.fullmatch(
            _NUM, field["value"]
        ):
            measures[field["name"]].add(Decimal(field["value"]))
    if kind == "труба" and _DN in required and _OD in measures:
        missing.append("Указан наружный диаметр, условный проход не подтверждён")
    for name, expected in required.items():
        if not measures[name]:
            missing.append(f"Не подтверждено — {name}")
        elif expected != measures[name] or len(expected) != 1:
            conflicts.append(
                f"{name} — нужно {', '.join(map(str, sorted(expected)))}, в прайсе {', '.join(map(str, sorted(measures[name])))}"
            )
        else:
            confirmed.append(name)
    if same and kind == "труба":
        mandatory = {_WALL} | (
            {_DN} if measures.get(_DN) else {_OD} if measures.get(_OD) else {"Ширина", "Высота"}
        )
    elif same and kind in {"анкер", "болт"}:
        mandatory = {_DIAMETER, "Длина"}
    else:
        mandatory = {
            p["name"]
            for p in params
            if (p.get("source") or "").startswith(("B", "G")) and p["unit"] == "мм"
        }
    if any(n not in confirmed for n in mandatory):
        missing.append("Уточните размер исполнения")
    if not same:
        missing.append("Не подтверждён вид изделия")
    requested = unit(row.get("unit"))
    basis = unit(detail.get("unit") or terms.get("unit"))
    compatible = (
        requested == basis
        or basis == "тыс.шт"
        and (requested == "шт." or re.fullmatch(r"тыс\.?\s*шт\.?", requested))
    )
    if not compatible:
        missing.append("Не подтверждён пересчёт единицы цены")
    if kind == "труба" and "профильная" in rest and {"Ширина", "Высота"} <= set(confirmed):
        rest = rest.replace("профильная", "")
    if kind == "двутавр" and terms.get("variant"):
        variant = terms["variant"].casefold()
        if variant not in _tokens(rest):
            missing.append("Не подтверждено исполнение двутавра")
        rest = rest.replace(variant, " ")
    if not required or not confirmed:
        missing.append("Недостаточно данных о размере")
    if _tokens(rest) - _tokens(title) or set(_MARK.findall(title)) - set(_MARK.findall(text)):
        missing.append("Проверьте обозначение, марку и исполнение")
    for p in params:
        if p["name"] in {"Марка стали", "Марка", "Профиль", "Класс прочности"} and not _tokens(
            _text(p["value"])
        ) <= _tokens(text):
            missing.append(f"Не подтверждено — {p['name']} {p['value']}")
    if row.get("brand") or row.get("article") or row.get("explicit_article"):
        missing.append("В прайсе нет подтверждения бренда или артикула")
    if issue:
        missing.append(issue)
    if terms.get("check_size") or terms.get("defective"):
        missing.append("Проверьте размер или состояние товара")
    if re.search(r"[≈≥≤<>]|\b(?:не менее|не более|около|от|до|ориент)\b", text):
        missing.append("Проверьте ограничение размера")
    accepted = not conflicts and not missing
    fields = [
        {k: p[k] for k in ("name", "value", "unit")} for p in params if p["name"] in confirmed
    ]
    return dict(
        accepted=accepted,
        match_status="conflict" if conflicts else "exact" if accepted else "insufficient",
        pricing_eligibility="automatic" if accepted else "excluded",
        requires_confirmation=not accepted,
        order_allowed=False,
        reasons=conflicts + missing,
        confirmed_roles=(["type"] if same else []) + confirmed,
        confirmed_characteristics=fields,
        conflicting_characteristics=conflicts,
        unconfirmed_characteristics=[
            dict(name=n, required_value=None, candidate_value=None) for n in missing
        ],
        source_conflicts=[],
        replacement_blocked=bool(conflicts or not same or not compatible),
        evidence={p["name"]: {"supplier": [f"{p['value']} {p['unit'] or ''}"]} for p in fields},
    )
