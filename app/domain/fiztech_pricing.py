# app/domain/fiztech_pricing.py
"""Сопоставление запроса с одной строкой матрицы ФИЗТЕХ без интерполяции цен."""

import re
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.specification_inputs import characteristic

_MODEL = re.compile(r"(?<!\w)[ТT]([БЖ])[ФF]\s*[-‐‑‒–—−]?\s*(\d{3})([НH]?)(?!\w)", re.I)
_BRAND = re.compile(r"\b(?:ФИЗТЕХ|FIZTECH)\b", re.I)
_STEM = {"ОСЕВ": "ОШ", "РАДИАЛЬН": "РШ", "УНИВЕРСАЛЬН": "УШ"}
_KIND = {"БИМЕТАЛЛИЧЕСК": "биметаллический", "ЖИДКОСТН": "жидкостный", "НАКЛАДН": "накладной"}
_LABELS = {
    "model": "Модель",
    "ip": "Степень защиты",
    "diameter_mm": "Диаметр корпуса",
    "axis": "Вид длины",
    "length_mm": "Монтажная длина",
    "stem": "Расположение штока",
    "scale": "Диапазон показаний",
    "pms": "Гидрозаполнение",
    "accuracy": "Класс точности",
    "probe_mm": "Диаметр штока",
    "thread": "Резьба",
    "sleeve": "Комплектность",
    "orientation": "Исполнение",
    "sleeve_material": "Материал гильзы",
    "body_mm": "Длина корпуса",
    "sleeve_length_mm": "Монтажная длина отдельной гильзы",
    "kind": "Тип изделия",
}
_DASH = str.maketrans("‐‑‒–—−", "------")


def _thread(text: str) -> str:
    return re.sub(r"\s+", "", text.upper()).translate(str.maketrans("МХ×*.", "MXXX,"))


def requested(text: str, *, fragment: bool = False) -> dict | None:
    """Распознаём модель и явно заданные размеры. Умолчания из таблицы не попадают в запрос."""
    if (
        not fragment
        and not _MODEL.search(text)
        and not (_BRAND.search(text) and re.search(r"\bтермометр\w*", text, re.I))
    ):
        return None
    if not fragment and re.search(
        r"^\s*(?:гильз|стекл|чехол|креплени|обечайк|детал|ремкомплект|запасн)\w*\b.*\bдля\b",
        text,
        re.I,
    ):
        return None
    t = text.upper().translate(_DASH)
    result = {}

    def add(key, value):
        if result.setdefault(key, value) != value:
            result.setdefault("conflicts", []).append(_LABELS[key])

    for kind, number, suffix in _MODEL.findall(t):
        add("model", f"Т{kind}ф-{number}" + ("Н" if suffix else ""))
    for kind in re.findall(r"\b(БИМЕТАЛЛИЧЕСК|ЖИДКОСТН|НАКЛАДН)\w*", t):
        add("kind", _KIND[kind])
    if m := re.search(r"(?:ОТДЕЛЬН\w+\s+ГИЛЬЗ\w+|ГИЛЬЗ\w+ В КОМПЛЕКТЕ)\s*[UL]?\s*(\d{1,5})\b", t):
        add("sleeve_length_mm", int(m[1]))
        t = t[: m.start()] + " " * len(m[0]) + t[m.end() :]
    for number in re.findall(r"\b[IІ][PР]\s*[-:]?\s*(\d{2})\b", t):
        add("ip", "IP" + number)
    for code in re.findall(r"\b([РОУPO]Ш)\b", t):
        add("stem", code.translate(str.maketrans("PO", "РО")))
    for word in re.findall(r"\b(РАДИАЛЬН|ОСЕВ|УНИВЕРСАЛЬН)\w*", t):
        add("stem", _STEM[word])
    for axis, value in re.findall(r"\b([UL])\s*[=:]?\s*(\d{1,5})(?!\d|[.,]\d)", t):
        add("axis", axis)
        add("length_mm", int(value))
    for value in re.findall(
        r"\b(?:МОНТАЖН\w+\s+ДЛИН\w*|ДЛИН\w* (?:ШТОКА|ГИЛЬЗЫ)|L ГИЛЬЗЫ)(?: ШТОКА| ГИЛЬЗЫ)?\s*[=:]?\s*(\d{1,5})\b",
        t,
    ):
        add("length_mm", int(value))
    for value in re.findall(r"\b(?:L|ДЛИН\w*) КОРПУСА\s*[=:]?\s*(\d{1,5})\b", t):
        add("body_mm", int(value))
    for m in re.finditer(
        r"(?:\bДИАМЕТР\w* +(?:ШТОКА|ТЕРМОБАЛЛОНА)|\b(?:ШТОК\w*|ТЕРМОБАЛЛОН\w*)\s*(?:ДИАМЕТР\w*|[Ø⌀ФD])|(?<!\d)\*)\s*[=:]?\s*(\d{1,3})(?!\d|[.,]\d)",
        t,
    ):
        add("probe_mm", int(m[1]))
        t = t[: m.start()] + " " * len(m[0]) + t[m.end() :]
    for value in re.findall(
        r"(?:[Ø⌀]|\bФ|\bD\.?|\b(?:КОРПУС\w* )?ДИАМЕТР\w*(?: (?:КОРПУСА|ПРИБОРА))?)\s*[=:]?\s*(\d{1,4})(?!\d|[.,]\d)",
        t,
    ):
        add("diameter_mm", int(value))
    for value in re.findall(r"\b(?:КТ\.?|КЛАСС(?: ТОЧНОСТИ)?)\s*[=:]?\s*(\d+(?:[.,]\d+)?)", t):
        add("accuracy", str(Decimal(value.replace(",", ".")).normalize()))
    for value in re.findall(
        r"\b(?:[МM]\s*\d+\s*[ХX×*]\s*\d+(?:[,.]\d+)?(?:\(2\))?|G\s*\d+/\d+|\d+/\d+\s*NPT)\b", t
    ):
        add("thread", _thread(value).removesuffix("(2)"))
    for value in re.findall(r"\b(ГЗЛ?-РТ|БЕЗ ГИЛЬЗЫ|С ГИЛЬЗОЙ)\b", t):
        if value != "С ГИЛЬЗОЙ" or "ГЗ" not in t:
            add("sleeve", value)
    if "ГИЛЬЗ" in t:
        for value in re.findall(r"\b(ЛАТУН|НЕРЖАВЕЮЩ)\w*", t):
            if "ТЖф" in result.get("model", "") or "ГИЛЬЗОЙ ИЗ НЕРЖ" in t:
                add("sleeve_material", "латунь" if value == "ЛАТУН" else "нержавеющая сталь")
    for value in re.findall(r"\b(ПРЯМ|УГЛОВ)\w*", t):
        if "ТЖф" in result.get("model", "") or result.get("kind") == "жидкостный":
            add("orientation", "прямое" if value == "ПРЯМ" else "угловое")
    if re.search(r"\b(?:ПМС[- ]?300|V4|ГИДРОЗАПОЛНЕНИ\w*)\b", t):
        add("pms", not bool(re.search(r"\bБЕЗ (?:ГИДРОЗАПОЛНЕНИ|ПМС|ЗАПОЛНЕНИ)", t)))
    if re.search(r"\bN2\b", t):
        add("pms", False)
    for m in re.finditer(
        r"(?<![\dА-ЯA-Z])(?:ОТ\s+)?(-?\d{1,3})\s*(?:…|\.{2,}|-|ДО)\s*(?:0\s*(?:…|\.{2,})\s*)?\+?(\d{1,3})(?!\d)",
        t,
    ):
        left, right = t[: m.start()], t[m.end() :]
        if re.search(r"ИЗМЕРЕНИ\w*\s*[:=]?\s*$", left):
            continue
        if re.search(r"(?:ШКАЛ\w*|ПОКАЗАНИ\w*|ДИАПАЗОН)\s*[:=]?\s*$", left) or re.match(
            r"\s*[°ºОO]?\s*[СC]\b", right
        ):
            add("scale", f"{int(m[1])}…{int(m[2])}")
    return result or None


def requested_row(row: dict) -> dict | None:
    text = " ".join(str(row.get(k) or "") for k in ("name", "article", "note", "brand"))
    query = requested(text)
    if query and row.get("brand") and not _BRAND.search(row["brand"]):
        query.setdefault("conflicts", []).append("Бренд")
    return query


@dataclass
class Verdict:
    """Противоречие исключает предложение, неизвестный признак допускает только ручной выбор."""

    conflict: str = ""
    unknown: list[str] = field(default_factory=list)
    additions: dict[str, Decimal] = field(default_factory=dict)
    blocked: str = ""

    def formula(self, price: Decimal) -> str:
        if not self.additions:
            return ""
        parts = " + ".join(f"{n:f} ({k})" for k, n in self.additions.items())
        return f"ФИЗТЕХ, без НДС. {price.normalize():f} + {parts} = {price + sum(self.additions.values()):f} ₽"


def evaluate(query: dict, item: dict) -> Verdict:
    """Проверяется и при поиске, и при подтверждении на действующей версии прайса."""
    v = Verdict()
    if query.get("conflicts"):
        return Verdict(conflict="Противоречие в запросе · " + ", ".join(query["conflicts"]))
    if query.get("kind"):
        kind = (
            "НАКЛАДН"
            if not item.get("axis")
            else "ЖИДКОСТН"
            if item.get("orientation")
            else "БИМЕТАЛЛИЧЕСК"
        )
        if query["kind"] != _KIND[kind]:
            return Verdict(conflict="Несовместимый тип термометра")
    for key in ("model", "ip", "diameter_mm", "axis", "stem", "orientation", "sleeve_material"):
        if key in query and query[key] != item.get(key):
            return Verdict(conflict=f"Не совпадает {_LABELS[key].lower()}")
        if key in item and key not in query and key in ("ip", "diameter_mm", "stem"):
            v.unknown.append(_LABELS[key])
    length = query.get("length_mm")
    if length is not None:
        for group in item.get("long_stems", ()):
            if length not in group["lengths_mm"]:
                continue
            limit = group["diameter_mm"]
            return Verdict(
                conflict=f"Для {item['axis']}{length} термобаллон {limit} мм. В матрице цены нет"
            )
        if (
            "length_min_mm" not in item
            or not item["length_min_mm"] <= length <= item["length_max_mm"]
        ):
            return Verdict(conflict="Длина вне интервала цены")
        if length not in item.get(
            "standard_lengths", [item["length_min_mm"], item["length_max_mm"]]
        ):
            v.unknown.append("Не подтверждена принадлежность длины стандартному ряду")
    elif item.get("axis"):
        v.unknown.append("Монтажная длина")
    if query.get("body_mm") and query["body_mm"] not in item.get("body_lengths", []):
        return Verdict(conflict="Недопустимая длина корпуса")
    sleeve = query.get("sleeve")
    if sleeve == "ГЗ-РТ":
        return Verdict(conflict="Комплект с ГЗ-РТ из нержавеющей стали по запросу")
    included = item.get("package", "").startswith("с гильзой") or item.get("sleeve_material")
    if sleeve and bool(included) != (sleeve != "БЕЗ ГИЛЬЗЫ"):
        return Verdict(conflict="Не совпадает комплектность гильзы")
    maximum = None
    if scale := query.get("scale"):
        maximum = int(scale.split("…")[-1])
        if "scales" in item and not item["scales"]:
            v.blocked = "Не найдена таблица соответствия шкал"
        elif item.get("scales") and scale not in item["scales"]:
            return Verdict(conflict="Шкала отсутствует в таблице показаний")
        if maximum < item.get("scale_min_c", 0) or (
            item.get("scale_max_c") and maximum > item["scale_max_c"]
        ):
            return Verdict(conflict="Неприменимая шкала в данном исполнении")
        if item.get("sleeve_max_c") and maximum > item["sleeve_max_c"]:
            return Verdict(conflict="Превышена допустимая температура комплекта")
    elif item.get("scale_min_c"):
        v.unknown.append("Шкала показаний")
    if query.get("pms"):
        if not item.get("pms_add_rub"):
            return Verdict(conflict="Для исполнения не предусмотрено заполнение ПМС-300")
        if maximum is None:
            v.blocked = "Для ПМС-300 необходимо указать шкалу показаний"
        elif maximum > item["pms_max_c"]:
            return Verdict(conflict=f"Для ПМС-300 разрешено не более {item['pms_max_c']} °C")
        else:
            v.additions["ПМС-300 · сноска 3"] = Decimal(item["pms_add_rub"])
    if query.get("accuracy") and query["accuracy"] != item.get("accuracy"):
        if query["accuracy"] != item.get("optional_accuracy") or not item.get("class_add_rub"):
            return Verdict(conflict="Недопустимый класс точности")
        v.additions["класс точности · сноска 1"] = Decimal(item["class_add_rub"])
    if probe := query.get("probe_mm"):
        if probe not in item.get("probe_options", []):
            return Verdict(conflict="Недопустимый диаметр штока")
        if probe == item.get("optional_probe_mm"):
            if query.get("accuracy") == item.get("optional_accuracy") and query.get("accuracy"):
                v.blocked = "Порядок суммирования двух отметок сноски 1 не подтверждён"
            elif item.get("diameter_add_rub"):
                v.additions["диаметр штока · сноска 1"] = Decimal(item["diameter_add_rub"])
    if thread := query.get("thread"):
        extra = set()
        for option in item.get("thread_options", []):
            name = _thread(option)
            extra.add(name.removesuffix("(2)"))
            if name.endswith("(2)") and "X" in name:
                extra.add(name.split("X", 1)[0] + "X2")
        if thread in extra:
            sleeve_length = query.get("sleeve_length_mm")
            if any(n and n < item["thread_min_mm"] for n in (sleeve_length, length)):
                return Verdict(conflict="Недостаточная длина для указанной резьбы по сноске 2")
            if not length or not sleeve_length:
                v.blocked = "Для сноски 2 нужно подтвердить длину и комплектность гильзы"
            else:
                v.additions["резьба · сноска 2"] = Decimal(item["thread_add_rub"])
        elif thread not in {_thread(s) for s in item.get("base_threads", [])}:
            return Verdict(conflict="Резьба не указана в строке матрицы")
    if v.blocked:
        v.unknown.append(v.blocked)
    return v


def selection(row: dict, query: dict, records: list[dict]) -> tuple[dict, tuple | None]:
    """Доказанное единственное исполнение участвует в автоматическом расчёте."""
    checks = []
    rejected = []
    for record in records:
        check = evaluate(query, record["thermo"])
        if check.conflict:
            rejected.append(check.conflict)
        else:
            checks.append((record, check))
    values = [_LABELS[k] for k in query if k in _LABELS]
    facts = []
    fragments = [
        (title, row[field], requested(row[field], fragment=True) or {})
        for field, title in (("name", "Caption"), ("article", "Article"), ("note", "Note"))
        if row.get(field)
    ]
    for key, value in query.items():
        if key in _LABELS:
            source, evidence = next(
                ((s, t) for s, t, f in fragments if f.get(key) == value), ("Caption", row["name"])
            )
            facts.append(
                characteristic(
                    _LABELS[key],
                    ("ПМС-300" if value else "без заполнения") if key == "pms" else str(value),
                    evidence,
                    source=source,
                    origin="parser",
                    compare=True,
                    unit="мм" if key.endswith("_mm") else None,
                )
            )
    found = None
    candidates = []
    reason = next(
        (msg for msg in rejected if msg != "Длина вне интервала цены"),
        rejected[0] if rejected else "В матрице ФИЗТЕХ нет подходящего исполнения",
    )
    for record, check in checks:
        pid, oid = str(record["product_id"]), str(record["offer_id"])
        unknown = check.unknown.copy()
        if len(checks) > 1 and not unknown:
            unknown.append("Несколько подходящих исполнений")
        exact = not unknown
        if exact:
            found = (pid, "name", "1", [oid])
        else:
            reason = "Уточните исполнение · " + ", ".join(unknown)
        condition = dict(
            id=oid,
            accepted=exact,
            match_status="exact" if exact else "preliminary",
            pricing_eligibility="automatic" if exact else "excluded",
            order_allowed=exact,
            requires_confirmation=not exact,
            confirmed_roles=["type", "model"] if "model" in query else ["type"],
            confirmed_characteristics=values,
            unconfirmed_characteristics=unknown,
            reasons=[] if exact else [reason],
            thermo_query=query,
        )
        candidates.append(dict(product_id=pid, name=record["original_name"], offers=[condition]))
    extraction = dict(
        characteristics=facts,
        verified=facts,
        comparison=dict(wanted=facts, problem=None),
        attempts=[],
        status="extracted",
        searched=True,
        query={"thermo": query},
        candidates=candidates,
        article_decision=dict(
            kind="matched" if found else "ambiguous" if candidates else "insufficient",
            summary="Точное исполнение ФИЗТЕХ" if found else reason,
        ),
    )
    return extraction, found
