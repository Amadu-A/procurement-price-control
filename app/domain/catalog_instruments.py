# app/domain/catalog_instruments.py
"""Параметры шкал и исполнения из названия самого прибора в предложении продавца."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text, dictionary, key

NUMBER = r"\d{1,8}(?:[.,]\d{1,8})?"
SIGNED = rf"(?:[-−–+]\s*)?{NUMBER}"
TEMP = r"°?\s*[СC]"
PRESSURE = r"[МMкk]?[ПPР][аa]|бар|bar|кгс/см[²2]"
# Отрицательный верхний предел требует разделителя, одиночный дефис не означает минус.
SCALE = re.compile(
    rf"(?<![\w.,/+\-−–])(?P<lo>{SIGNED})\s*(?:(?P<first>{TEMP}|{PRESSURE})\s*)?"
    rf"(?:(?:\.{{2,3}}|…|[-−–—]|до)\s*|(?=\+))"
    rf"(?P<hi>{SIGNED})\s*(?P<unit>{TEMP}|{PRESSURE})(?!\w)",
    re.I,
)
DEVICE = re.compile(
    r"^\s*(?:(?:жидкостной|биметаллический|технический|показывающий|цифровой|радиальный|осевой)\s+)?"
    r"(?P<kind>термометр|термоманометр|манометр|вакуумметр|мановакуумметр|"
    r"(?:датчик|преобразователь)\s+давления)\b",
    re.I,
)
BT = re.compile(r"(?<!\w)БТ[-‐‑–]\d{2}\.\d{3}(?![\w.‐‑–-])", re.I)
LIQUID = re.compile(
    r"^\s*(термометр\s+(?:(?:виброустойчивый|прямой|угловой)\s+){0,2}жидкостной"
    r"|жидкостной\s+термометр)\b",
    re.I,
)
TT = re.compile(r"(?<![\w./‐‑–-])ТТ[-‐‑–]В[-‐‑–](\d{3})(?![\w./‐‑–-])", re.I)
TT_REFERENCE = re.compile(
    r"\b(?:к|аналог\w*|совместим\w*|взамен|вместо|кроме|подходит|гильз\w*|оправ\w*|чехл\w*)\b",
    re.I,
)
GAUGE = re.compile(r"(?<!\w)(Т(?:МВ?|В)[-‐‑–]\d{3}[РТ][А-Я]*)(?:\.[\w]+)*(?![\w.‐‑–-])", re.I)
FRACTION = r"(?:\d{1,2}\s+)?\d{1,2}\s*/\s*[1-9]\d?"
THREAD = re.compile(
    rf'(?<![\w/.-])(?:(?P<pipe>[GR]\s*(?:{FRACTION}|\d{{1,2}}))(?:\s*["″])?'
    rf"|[МM]\s*(?P<size>\d{{1,3}})\s*[хx×*]\s*(?P<pitch>{NUMBER}))"
    r'(?![\w/"″]|[.,]\d|-\d|\s*[/×хx]\s*[GRМM\d])',
    re.I,
)
BODY = re.compile(
    rf"(?<!\w)(?:[ДD][кk]|диаметр корпуса)\s*[:=]?\s*({NUMBER})(?:\s*(мм|mm))?"
    r"(?!\w|[.,]\d|-\d|\s*(?:[/×хx]\s*\d|°|(?:см|cm|м|m|дюйм)\b))",
    re.I,
)
IMMERSION = re.compile(
    rf"(?<!\w)(L|длина погружной части|длина погружения)\s*[:=]?\s*({NUMBER})\s*(мм|м)\b",
    re.I,
)
AXIS = re.compile(
    r"\b(осев|радиальн)(?:ой|ый|ое|ая)\b"
    r"(?=\s*(?:$|[.,();+\-−–\d]|[DGМMRДТБ]\w*\s*[-\d]|диаметр|штуцер|присоедин|исполнен|кл\.|"
    r"резьб|L\s*=|термометр|манометр|биметаллич|техническ))",
    re.I,
)


def _quantity(text: str) -> Decimal:
    """Читает десятичную запятую и знаки минуса, не меняя исходную цитату."""
    return Decimal(re.sub(r"\s+", "", text).replace("−", "-").replace("–", "-").replace(",", "."))


def _pressure_unit(text: str) -> str:
    """Сводит смешанные алфавиты к единице физической шкалы."""
    u = key(text)
    if "см" in u:
        return "кгс/см²"
    if u in {"бар", "bar"}:
        return "бар"
    if u[0] in "мm":
        return "МПа"
    return "кПа" if u[0] in "кk" else "Па"


def _scales(text: str, kind: str) -> list[dict]:
    """Только однозначная шкала измерений. Тепловой режим манометра не является его шкалой."""
    by_role: dict[str, list] = {}
    for m in SCALE.finditer(text):
        temperature = bool(re.fullmatch(TEMP, m["unit"], re.I))
        if m["first"]:
            first_is_temp = bool(re.fullmatch(TEMP, m["first"], re.I))
            if first_is_temp != temperature or (
                not temperature and _pressure_unit(m["first"]) != _pressure_unit(m["unit"])
            ):
                continue
        if temperature and kind not in {"термометр", "термоманометр"}:
            continue
        if not temperature and kind == "термометр":
            continue
        if re.search(
            r"(?:среды|хранения|эксплуатации|окружения|рабочая|рабочее)\s*[:=]?\s*$",
            text[: m.start()],
            re.I,
        ):
            continue
        lo, hi = _quantity(m["lo"]), _quantity(m["hi"])
        if lo >= hi:
            continue
        field = "температуры" if temperature else "давления"
        unit = "°C" if temperature else "МПа"
        ratio = Decimal(1) if temperature else dictionary().unit(_pressure_unit(m["unit"]))[2]
        by_role.setdefault(field, []).append((lo * ratio, hi * ratio, unit, m[0]))
    result = []
    for field, variants in by_role.items():
        if len(variants) == 1:
            lo, hi, unit, evidence = variants[0]
            for bound, value in (("Нижний", lo), ("Верхний", hi)):
                result.append(
                    dict(
                        name=f"{bound} предел измерения {field}",
                        value=decimal_text(value),
                        unit=unit,
                        evidence=evidence,
                    )
                )
    return result


def _thread(text: str) -> list[dict]:
    """Соединение с одной явно указанной резьбой. Дробь G не является длиной."""
    # В прайсах приборов встречаются обе косые черты в дробях. Цитата остаётся оригинальной.
    normalized = re.sub(r"(?i)(?<=[GR]\d)\\(?=\d)", "/", text)
    found = list(THREAD.finditer(normalized))
    if len(found) != 1:
        return []
    m = found[0]
    evidence = text[m.start() : m.end()].strip()
    result = []
    if m["pipe"]:
        value = re.sub(r"\s*/\s*", "/", m["pipe"].upper())
        value = value[0] + " ".join(value[1:].split())
    else:
        pitch = _quantity(m["pitch"])
        if not (0 < pitch <= 6):
            return []
        value = "M" + m["size"] + "×" + decimal_text(pitch).replace(".", ",")
        result.append(
            dict(name="Шаг резьбы", value=decimal_text(pitch), unit="мм", evidence=evidence)
        )
    result.append(dict(name="Резьба присоединения", value=value, evidence=evidence))
    result.append(dict(name="Тип резьбы", value=value[0], evidence=evidence))
    return result


def _body(text: str, kind: str) -> list[dict]:
    """Дк обозначает диаметр корпуса. Назначение L проверяем по серии прибора."""
    result = []
    thermal = kind == "термометр"
    model = (BT if thermal else GAUGE).search(text)
    liquid = None
    # Полная собственная маркировка не зависит от порядка прилагательных в заголовке.
    if (
        thermal
        and not model
        and len(models := list(TT.finditer(text))) == 1
        and not TT_REFERENCE.search(text, 0, models[0].start())
    ):
        liquid = model = models[0]
    if model:
        value = (model[0] if thermal else model[1]).upper()
        # У ТТ-В сохраняем дефисы цитаты. Для сравнения написание нормализует rosma_identity.
        if not liquid:
            value = re.sub("[‐‑–]", "-", value)
        result.append(dict(name="Модель", value=value, evidence=model[0]))
    if len(matches := list(BODY.finditer(text))) == 1:
        m = matches[0]
        if m[2] or re.match("[дd][кk]", m[0], re.I):
            result.append(
                dict(name="Диаметр корпуса", value=m[1], unit="мм", evidence=m[0].strip())
            )
    if thermal and len(lengths := list(IMMERSION.finditer(text))) == 1:
        m = lengths[0]
        # У ТТ-В требуем второе указание погружения в собственном обозначении прибора.
        paired = (
            liquid
            and key(m[3]) == "мм"
            and re.match(rf"\s+{liquid[1]}/{re.escape(m[2])}(?![\w./-])", text[liquid.end() :])
        )
        if key(m[1]) != "l" or paired or model and re.search(r"\.(?:211|220)$", model[0]):
            result.append(
                dict(name="Длина погружной части", value=m[2], unit=key(m[3]), evidence=m[0])
            )
    if len(matches := list(AXIS.finditer(text))) == 1:
        m = matches[0]
        label = "Тип присоединения" if thermal else "Расположение штуцера"
        result.append(dict(name=label, value=key(m[1]) + "ое", evidence=m[0]))
    if m := re.search(r"\bкл\.\s*(?:т\.\s*)?(\d[.,]\d{1,2})(?![\w.,]\d|\w)", text, re.I):
        result.append(dict(name="Класс точности", value=m[1].replace(".", ","), evidence=m[0]))
    return result


def instrument_facts(name: str) -> list[dict]:
    """Выделяет собственные параметры изделия без данных общей карточки или второго продавца."""
    match = DEVICE.match(name)
    if not match:
        return []
    kind = key(match["kind"])
    text = re.split(r"[;]|\s+(?:для|под|без|в комплекте|с|со)\s+", name, maxsplit=1, flags=re.I)[0]
    proposals = _scales(text, kind) + _body(text, kind) + _thread(text)
    if m := LIQUID.match(text):
        proposals.append(dict(name="Тип изделия", value="Жидкостной термометр", evidence=m[1]))
    elif m := re.match(
        r"\s*(термометр\s+биметаллический|биметаллический\s+термометр)\b", text, re.I
    ):
        proposals.append(dict(name="Тип изделия", value="Биметаллический термометр", evidence=m[1]))
    else:
        proposals.append(dict(name="Тип изделия", value=kind.capitalize(), evidence=match["kind"]))
    result = []
    for proposal in proposals:
        evidence = proposal.pop("evidence")
        fact, issue = dictionary().fact(**proposal)
        if not issue:
            result.append(dict(**fact, evidence=evidence, origin="rule"))
    return result


def explains_proposal(title: str, proposal: dict, facts: list[dict]) -> bool:
    """Снимает отказ только при совпадении цитаты, величины и назначения после разбора."""
    evidence = proposal["evidence"]
    if evidence not in title:
        return False
    label = proposal["name"]
    unit = proposal["unit"] or ""
    value = proposal["value"]
    related = [f for f in facts if f["evidence"].rstrip('"″') in evidence]
    if not related:
        return False
    if label == "Диапазон измерения" and unit and SCALE.fullmatch(f"{value} {unit}"):
        scale = _scales(f"{value} {unit}", "термоманометр")
        return len(scale) == 2 and all(
            any(
                (a["name"], a["value"], a["unit"]) == (b["name"], b["value"], b["unit"])
                for b in related
            )
            for a in scale
        )
    for fact in related:
        if label == "Исполнение" and fact["name"] in {"Тип присоединения", "Расположение штуцера"}:
            if not unit and key(value) == key(fact["evidence"]):
                return True
        if label == "Резьба" and fact["name"] == "Резьба присоединения":
            if not unit or (unit == "дюйм" and fact["value"].startswith(("G", "R"))):
                if value.rstrip('"″') == fact["value"]:
                    return True
        target = fact["name"]
        if label != target and (label, target) not in {
            ("Диаметр", "Диаметр корпуса"),
            ("Длина", "Длина погружной части"),
        }:
            continue
        normalized, issue = dictionary().fact(target, value, unit)
        if not issue and (normalized["value"], normalized["unit"]) == (fact["value"], fact["unit"]):
            return True
    return False
