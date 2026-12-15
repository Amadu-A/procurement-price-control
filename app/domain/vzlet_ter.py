# app/domain/vzlet_ter.py
"""Разбор исполнения расходомера ТЭР. Общие имена и единицы проверяет словарь каталога."""

import re
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.catalog import fingerprint, normalized
from app.domain.characteristics import decimal_text, dictionary, key

TYPE = "Расходомер-счётчик электромагнитный"
SERIES = re.compile(r"\bТЭР\b", re.I)
DN = re.compile(r"\b(?:ду|dn)\s*(\d+)\b", re.I)
PURPOSE = {
    "О": "Общепромышленное",
    "А": "Агрессивостойкое",
    "И": "Износоустойчивое",
    "И(ФТ)": "Износоустойчивое с футеровкой фторопластом",
}
STEEL = "Нержавеющая сталь"
NK = "НК (обозначение поставщика)"
METALS = {"НЖ": STEEL, "ТА": "Тантал", "ТИ": "Титан"}
SIMPLE = {
    "акт": ("Импульсный выход", "Активный"),
    "пасс": ("Импульсный выход", "Пассивный"),
    "единое": ("Конструктивное исполнение", "Единое"),
    "раздел.": ("Конструктивное исполнение", "Раздельное"),
    "halar": ("Внешнее покрытие", "Halar"),
    "ex": ("Взрывозащищенный", "Да"),
    "имит": ("Возможность имитационной поверки", "Да"),
    "рев": ("Реверсивное измерение потока", "Да"),
    "игс": ("Сертификация", "ИНТЕРГАЗСЕРТ"),
    "hart": ("Интерфейс", "HART"),
    "profibus": ("Протокол", "PROFIBUS"),
    "eth": ("Интерфейс", "Ethernet"),
}
# Внутренние дроби и вложенные диапазоны не являются границами полей.
NUM = r"\d+(?:[.,]\d+)?"
DELIMITER = re.compile(rf"/(?!\s*(?:{NUM}\s*%\s*имит|\d+\s*-\s*\d+\s*мм\s*\)))", re.I)
ERROR = re.compile(rf"(?<![\w.,])({NUM})(?:\s*/\s*({NUM}))?\s*%\s*(имит)?", re.I)
PRESSURE = re.compile(rf"({NUM})\s*МПа", re.I)
HASTELLOY = re.compile(r"хаст(?:\.|еллой)\s*[СC]\s*-\s*(\d+)", re.I)
AISI = re.compile(r"AISI\s*(\d+)\s*(L?)", re.I)
EX = re.compile(r"(?<!\w)[EЕ][ХX](?!\w)", re.I)
FLANGE = re.compile(
    r"ФЛ-(ГОСТ|EN\s*1092-1|DIN\s*2634)\s*\(+\s*([ВBEЕСC])\s*\)*\s*(?:(?:тип\s*|\(\s*)(01|11))?\s*\)*",
    re.I,
)
RING = re.compile(r"ЗК-(НЖ|ОТБ)(?:\s*\(?\s*(AISI\s*\d+\s*L?)\s*\)?)?", re.I)
CABLE = re.compile(r"(?:стандарт\b|(?:НЖ|НК)\s+(?:гермоввод|под|\d)|КОВ1МНК|разъ[её]м)", re.I)
RANGE = re.compile(r"(\d+)\s*[-–]\s*(\d+)")
SUFFIX = re.compile(rf"(HART|ETH|PROFIBUS|{NUM}\s*%(?:\s*имит)?|(?<=[ХX])\d+\s*м)$", re.I)
ANGLE = re.compile(r"(0|90|180|270)\s*°")
BLOCK = "Поворот вычислительного блока"
SCREEN = "Поворот индикатора"


def fragments(line):
    for part in DELIMITER.split(line):
        token = " ".join(part.split())
        if not token:
            continue
        if suffix := SUFFIX.search(token):
            start = suffix.start()
            if start and not ERROR.fullmatch(token):
                yield token[:start].strip()
                token = suffix[0]
        yield token


def magnitude(value):
    return decimal_text(Decimal(value.replace(",", ".")))


def grade(raw):
    return re.sub(r"\s+", "", raw.upper()).replace("AISI", "AISI ")


def cable_fields(token):
    """Сохраняет полное обозначение, включая неописанные в карте заказа суффиксы."""
    text = EX.sub("Ex", token)
    text = re.sub(r"\s*([/–-])\s*", lambda m: m[1].replace("–", "-"), text)
    text = re.sub(r"\s*\(\s*", " (", text)
    text = re.sub(r"\s*\)\s*", ") ", text).strip()
    text = re.sub(r"(?<=\d)\s*мм\b", " мм", text, flags=re.I)
    text = re.sub("стандарт", "Стандарт", text, flags=re.I)
    yield "Кабельный ввод", text
    marker = key(text)
    if "разъем" in marker:
        yield "Наличие разъема", "Да"
        yield "Тип кабельного ввода", "Разъём"
    elif marker.startswith("стандарт"):
        yield "Тип кабельного ввода", "Стандартный"
    elif "гермоввод" in marker or "под " in marker or marker.startswith("нж "):
        yield "Тип кабельного ввода", "Гермоввод"
    if re.search(r"\bНЖ\b", token, re.I):
        yield "Материал кабельного ввода", STEEL
    elif re.search(r"\bНК\b", token, re.I):
        # У производителя есть вариант Ni. Равенство НК и Ni в прайсе не объявлено.
        yield "Материал кабельного ввода", NK
    if "небронир" in marker or "нб " in marker:
        yield "Вид кабеля", "Небронированный"
    elif "бронир" in marker or "бр " in marker:
        yield "Вид кабеля", "Бронированный"
    if "заглушк" in marker:
        yield "Заглушка в комплекте", "Да"
    if EX.search(token):
        yield "Взрывозащита кабельного ввода", "Да"
    if m := re.search(r"металлорукав\s+(\d+)\s*мм", token, re.I):
        yield "Диаметр металлорукава", m[1], "мм"
    if m := re.search(r"СВВКм-\d+|КОВ1МНК\(Г\)", token, re.I):
        yield "Модель кабельного ввода", m[0]
    yield from cable_ranges(token)


def cable_ranges(text):
    ranges = RANGE.findall(text)
    if ranges:
        lo, hi = ranges[0]
        yield "Min диаметр кабеля", lo, "мм"
        yield "Max диаметр кабеля", hi, "мм"
    if len(ranges) > 1:
        yield "Диапазон наружного диаметра кабеля", "–".join(ranges[1]), "мм"


def flange_fields(token):
    label = token.upper()
    if m := FLANGE.fullmatch(label):
        yield "Стандарт фланца", re.sub(r"^(EN|DIN)\s*", r"\1 ", m[1])
        yield "Исполнение уплотнительной поверхности", m[2].translate(str.maketrans("BEC", "ВЕС"))
        if m[3]:
            yield "Тип фланца", m[3]
    elif label in {"ФЛ-НЖ", "ФЛ-СТ", "ФЛ-09Г2С", "ФЛ-03Х17Н14М3"}:
        yield "Материал фланца", STEEL if label in {"ФЛ-НЖ", "ФЛ-03Х17Н14М3"} else "Сталь"
        if label not in {"ФЛ-НЖ", "ФЛ-СТ"}:
            yield "Марка материала фланца", label[3:]
    else:
        return
    yield "Тип присоединения", "Фланцевое"


def accuracy(m):
    if m[2]:
        yield "Погрешность при проливной поверке", magnitude(m[1]), "%"
        yield "Погрешность при имитационной поверке", magnitude(m[2]), "%"
    else:
        yield "Погрешность измерения", magnitude(m[1]), "%"
    if m[3]:
        yield SIMPLE["имит"]


def fields(token):
    upper = token.upper()
    if pair := SIMPLE.get(key(EX.sub("Ex", token))):
        yield pair
    elif upper in PURPOSE:
        yield "Назначение", PURPOSE[upper]
        if upper == "И(ФТ)":
            yield "Материал футеровки", "Фторопласт"
    elif upper in METALS:
        yield "Материал электрода", METALS[upper]
    elif m := HASTELLOY.fullmatch(token):
        yield "Материал электрода", "Хастеллой C-" + m[1]
    elif AISI.fullmatch(token):
        yield "Материал электрода", STEEL
        yield "Марка электрода", grade(token)
    elif re.fullmatch("IP[0-9]{2}", upper):
        yield "Степень защиты IP", upper
    elif m := PRESSURE.fullmatch(token):
        yield "Рабочее давление", magnitude(m[1]), "МПа"
    elif upper.startswith("ФЛ-"):
        yield from flange_fields(token)
    elif m := RING.fullmatch(upper):
        yield "Тип колец", "Защитные" if m[1] == "НЖ" else "Отбойные"
        if m[1] == "НЖ" or m[2]:
            yield "Материал кольца", STEEL
        if m[2]:
            yield "Марка материала кольца", grade(m[2])
    elif CABLE.match(token):
        yield from cable_fields(token)
    elif m := re.fullmatch(r"(\d+)\s*м", token, re.I):
        yield "Длина кабеля", m[1], "м"
    elif m := ERROR.fullmatch(token):
        yield from accuracy(m)


def printed_fields(text):
    """Только явные сведения из печатного имени, без значений по умолчанию."""
    if m := DN.search(text):
        yield "Условный проход", m[1]
    if "для агрессивных" in key(text):
        yield "Назначение", PURPOSE["А"]
    elif "общепромышлен" in key(text):
        yield "Назначение", PURPOSE["О"]
    elif "износоустойчив" in key(text):
        yield from fields("И(ФТ)" if "фторопласт" in key(text) else "И")
    if m := re.search(
        r"/(ТА|ТИ|НЖ|хастеллой\s+[CС]-\d+|AISI\s*\d+\s*L?)(?=\s*(?:ФЛ-|/|$))", text, re.I
    ):
        yield from fields(m[1])
    for pattern, token in (
        (r"раздельное исполнение", "раздел."),
        (r"единое исполнение", "единое"),
        (r"Halar", "Halar"),
        (r"\bHART\b", "HART"),
        (r"\bPROFIBUS\b", "PROFIBUS"),
        (r"имитационная поверка", "ИМИТ"),
        (r"Реверс", "Рев"),
    ):
        if re.search(pattern, text, re.I):
            yield SIMPLE[key(token)]
    if re.search(r"RS-485\s+с протоколом", text, re.I):
        yield "Интерфейс", "RS-485"
    if re.search(r"отбойны\w+ кольц\w+ из (?:нерж|AISI)", text, re.I):
        yield "Тип колец", "Отбойные"
        yield "Материал кольца", STEEL
    if m := re.search(r"\bIP\d{2}\b", text, re.I):
        yield "Степень защиты IP", m[0].upper()
    if m := PRESSURE.search(text):
        yield "Рабочее давление", magnitude(m[1]), "МПа"
    if m := ERROR.search(text):
        yield from accuracy(m)
    if m := re.search(r"Ех\s+(К\d+)", EX.sub("Ех", text), re.I):
        yield "Взрывозащищенный", "Да"
        yield "Взрывозащита", m[1].upper()
    if m := re.search(r"Lсв[- ]*(\d+)\s*м", text, re.I):
        yield "Длина кабеля", m[1], "м"
    for m in re.finditer(r"поворот (выч\.бл|инд)\.\s*(\d+)°", text, re.I):
        yield (BLOCK if key(m[1]) == "выч.бл" else SCREEN), m[2], "град"
    if m := re.search(r"металлорукав\s+(\d+)\s*мм(.*)", text, re.I):
        yield "Диаметр металлорукава", m[1], "мм"
        yield from cable_ranges(m[2])
    if m := re.search(r"\b(НЖ|НК) (?:гермоввод|под|\d+-\d+)", text, re.I):
        yield "Материал кабельного ввода", STEEL if m[1].upper() == "НЖ" else NK
    if m := re.search(r"\b(небронированный|бронированный|НБ|БР) кабел", text, re.I):
        yield "Вид кабеля", "Небронированный" if key(m[1]).startswith("н") else "Бронированный"


@dataclass
class Configuration:
    facts: dict = field(default_factory=dict)
    unknown: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)

    def put(self, name, value, unit=None):
        fact, issue = dictionary().fact(name, value, unit)
        if issue:
            raise ValueError(f"{name}: {issue}")
        if (previous := self.facts.setdefault(name, fact)) != fact:
            self.conflicts.append(dict(name=name, primary=previous, other=fact))

    def get(self, name):
        return self.facts.get(name, {}).get("value", "")

    def signature(self):
        # Коды номенклатуры и отображаемые имена не участвуют. Неизвестные опции
        # остаются упорядоченными, противоречия отделены от подтверждённых данных.
        pairs = {n: (normalized(f["value"]), f["unit"]) for n, f in self.facts.items()}
        return "ter-" + fingerprint([pairs, self.conflicts])

    def title(self):
        options = [
            self.get(n)
            for n in (
                "Назначение",
                "Внешнее покрытие",
                "Степень защиты IP",
                "Взрывозащита",
                "Конструктивное исполнение",
            )
        ]
        if v := self.get("Рабочее давление"):
            options.append(v.replace(".", ",") + " МПа")
        if v := self.get("Материал электрода"):
            options.append("электроды " + v)
        if v := self.get("Импульсный выход"):
            options.append(v.lower() + " импульсный выход")
        options.extend(self.get(k) for k in ("Интерфейс", "Протокол"))
        if self.get("Возможность имитационной поверки"):
            options.append("ИМИТ")
        for label in ("Погрешность измерения", "Погрешность при проливной поверке"):
            if v := self.get(label):
                options.append(v.replace(".", ",") + "%")
        if v := self.get("Длина кабеля"):
            options.append("кабель " + v + " м")
        if v := self.get("Тип колец"):
            options.append(v.lower() + " кольца")
        if self.get("Взрывозащищенный") and not self.get("Взрывозащита"):
            options.append("Ex")
        options.extend(self.unknown)
        return ", ".join(
            filter(None, [f"{TYPE} ВЗЛЕТ ТЭР Ду{self.get('Условный проход')}", *options])
        )


def supplied_signature(parameters):
    """Сверяет другой источник без ключа только по полному набору явных полей."""
    if not isinstance(parameters, list):
        return None
    spec = Configuration()
    for fact in parameters:
        if not isinstance(fact, dict) or not fact.get("name") or fact.get("value") is None:
            return None
        try:
            spec.put(str(fact["name"]), str(fact["value"]), str(fact.get("unit") or "") or None)
        except ValueError:
            return None
    if (
        spec.conflicts
        or spec.get("Тип изделия") != TYPE
        or spec.get("Серия") != "ТЭР"
        or spec.get("Бренд") != "ВЗЛЕТ"
        or not all(
            spec.get(k) for k in ("Условный проход", "Рабочее давление", "Материал электрода")
        )
    ):
        return None
    return spec.signature()


def configuration(nomenclature, printed, line):
    match = DN.search(nomenclature)
    if not match or not SERIES.search(nomenclature):
        raise ValueError("В номенклатуре не определены ТЭР и Ду")
    spec = Configuration()
    spec.put("Тип изделия", TYPE)
    spec.put("Бренд", "ВЗЛЕТ")
    spec.put("Серия", "ТЭР")
    spec.put("Условный проход", match[1])
    angles = iter((BLOCK, SCREEN))
    for token in fragments(line):
        if m := ANGLE.fullmatch(token):
            if label := next(angles, None):
                spec.put(label, m[1], "град")
                continue
        parts = list(fields(token))
        if not parts:
            label = "МП5" if re.fullmatch(r"МП\s*5", token, re.I) else token
            spec.unknown.append(label)
        for part in parts:
            spec.put(*part)
    for part in printed_fields(printed):
        spec.put(*part)
    if spec.get("Длина кабеля"):
        if spec.get("Конструктивное исполнение") == "Раздельное":
            spec.put("Назначение кабеля", "Связь с электронным блоком")
        elif spec.get("Степень защиты IP") == "IP68":
            spec.put("Назначение кабеля", "Питание и внешние связи IP68")
    if spec.unknown:
        spec.put("Дополнительная комплектация", " / ".join(spec.unknown))
    if spec.conflicts:
        spec.put(
            "Конструктивное примечание",
            "Расхождение с печатным именем. Требуется уточнение ("
            + ", ".join(sorted({x["name"] for x in spec.conflicts}))
            + ")",
        )
    return spec


# Свободные требования в спецификации используют те же значения, что и прайс.
TERM_RULES = [
    (r"\bВЗЛ[ЕЁ]Т\b", "Бренд", "ВЗЛЕТ"),
    (r"\b(?:агрессивостойк\w*|для агрессивных сред)\b", "Назначение", PURPOSE["А"]),
    (r"\bобщепромышленн\w*", "Назначение", PURPOSE["О"]),
    (r"\bизносоустойчив\w*(?: исполнение)?( с футеровкой фторопластом)?", "Назначение", None),
    (r"\bтантал\w*|\bТА\b", "Материал электрода", "Тантал"),
    (r"\bтитан\w*|\bТИ\b", "Материал электрода", "Титан"),
    (
        r"(?:электрод\w* (?:из )?(?:нерж\w*\.? стал\w*|НЖ)|нерж\w*\.? стал\w* электрод\w*)",
        "Материал электрода",
        STEEL,
    ),
    (r"\bHART\b", "Интерфейс", "HART"),
    (r"\bPROFIBUS\b", "Протокол", "PROFIBUS"),
    (r"\bETH(?:ERNET)?\b", "Интерфейс", "Ethernet"),
    (r"\b(?:ИМИТ|имитационн\w+ поверк\w+)\b", "Возможность имитационной поверки", "Да"),
    (r"\b(?:Рев|реверс\w*)\b", "Реверсивное измерение потока", "Да"),
    (r"\b(?:ИГС|ИНТЕРГАЗСЕРТ)\b", "Сертификация", "ИНТЕРГАЗСЕРТ"),
    (r"\b(?:единое|единый)\b", "Конструктивное исполнение", "Единое"),
    (r"\bраздельн\w+|\bраздел\.", "Конструктивное исполнение", "Раздельное"),
    (r"\b(?:[ЕE][XХ]|взрывозащищ\w*)\b", "Взрывозащищенный", "Да"),
    (r"\bHalar\b", "Внешнее покрытие", "Halar"),
    (r"\bзащитн\w+ кольц\w+", "Тип колец", "Защитные"),
    (r"\bотбойн\w+ кольц\w+", "Тип колец", "Отбойные"),
    (r"фланц\w* (?:из )?(?:нерж\w*\.? стал\w*|НЖ)", "Материал фланца", STEEL),
]
TERMS = [(re.compile(pattern, re.I), n, v) for pattern, n, v in TERM_RULES]
COMPACT = re.compile(r"(?<!\w)(?:И\(ФТ\)|А|И|О)/\S", re.I)
DESIGNATION = re.compile(
    r"\b(?:IP\d{2}|ФЛ-(?:(?:ГОСТ|EN\s*1092-1|DIN\s*2634)\s*\([BВECЕС]\)(?: тип (?:01|11))?|НЖ|СТ|09Г2С|03Х17Н14М3)|ЗК-(?:ОТБ|НЖ))",
    re.I,
)
ADDITIONAL = re.compile(r"\b(?:МП\s*5|НЖА)\b|\[12\]", re.I)


def requirements(text, context):
    """Отдаёт общему подбору проверяемые признаки, не выводит отсутствие опций из умолчания."""
    if not SERIES.search(context) or re.search(r"\b(?:комплект|арматур\w*)\b", context, re.I):
        return
    if not re.search(r"\b(?:ВЗЛ[ЕЁ]Т|расходомер\w*|(?:ду|dn)\s*\d+)\b", context, re.I):
        return
    if m := SERIES.search(text):
        yield ("Серия", "ТЭР"), m[0]
        yield ("Тип изделия", TYPE), m[0]
    if (m := COMPACT.search(text)) and DN.search(context):
        # При заказе по полной строке не теряем даже нетипичные опции.
        line = text[m.start() :]
        spec = configuration(context, "", line)
        for f in spec.facts.values():
            if f["name"] not in {"Условный проход", "Тип изделия", "Серия", "Бренд"}:
                yield (f["name"], f["value"], f["unit"]), line
        return
    if m := re.search(r"\b(АКТ|ПАСС|активный|пассивный)\b(?: импульсный выход)?", text, re.I):
        yield ("Импульсный выход", "Активный" if key(m[1]).startswith("акт") else "Пассивный"), m[0]
    for rule, n, v in TERMS:
        if m := rule.search(text):
            value = v or PURPOSE["И(ФТ)" if m[1] else "И"]
            if re.search(r"\bбез\s*$", text[: m.start()], re.I):
                value = "Без " + value
            yield (n, value), m[0]
    for pattern in (DESIGNATION, PRESSURE, HASTELLOY, ERROR):
        for m in pattern.finditer(text):
            for fact in fields(m[0]):
                yield fact, m[0]
    if m := re.search(r"\bкабел\w*(?: связи)?\s*(\d+)\s*м\b", text, re.I):
        yield ("Длина кабеля", m[1], "м"), m[0]
    for m in ADDITIONAL.finditer(text):
        yield ("Дополнительная комплектация", re.sub(r"\s+", "", m[0].upper())), m[0]
