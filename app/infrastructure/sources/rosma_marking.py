# app/infrastructure/sources/rosma_marking.py
"""Карты заказа приборов РОСМА. Единица оригинальной шкалы значима и после перевода в МПа."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.domain.rosma_identity import body_diameter

ITEM = "Тип изделия"
MODEL = "Модель"
SERIES = "Серия"
LOCATION = "Расположение штуцера"
DIAMETER = "Диаметр корпуса"
ACCURACY = "Класс точности"
THREAD = "Резьба присоединения"
METAL = "Материал корпуса"
IP = "Степень защиты"
SIGNAL = "Выходной сигнал"
NUM = r"[+-]?\d+(?:[.,]\d+)?"
SCALE = re.compile(
    rf"({NUM})\s*(?:[-–…]|(?=\+))\s*({NUM})\s*(кгс/см[²2]|[МMкk]?[PП][аa]|°?\s*[СC]|м\.в\.с)", re.I
)
FITTING = re.compile(
    r"(?:([2-9])\s*[xх×]\s*)?([МM]\s*\d+\s*[xх×*]\s*\d+(?:,\d+)?|(?:NPT|[GR])\s*\d+(?:/\d+)?)", re.I
)
SENSORS = {
    "ТМ": "Манометр",
    "ТВ": "Вакуумметр",
    "ТМВ": "Мановакуумметр",
    "ТМД": "Манометр дифференциального давления",
    "ТМС": "Манометр с выходным сигналом",
    "ЦМ": "Цифровой манометр",
    "КМ": "Манометр с мембранной коробкой",
    "КВ": "Вакуумметр с мембранной коробкой",
    "КМВ": "Мановакуумметр с мембранной коробкой",
    "ТМТБ": "Термоманометр",
    "БТ": "Биметаллический термометр",
    "ТТ": "Жидкостный термометр",
    "РПД": "Преобразователь давления",
    "РП": "Реле потока",
    "РД": "Реле давления",
    "РДД": "Реле дифференциального давления",
    "РТ": "Реле температуры",
    "ТМж": "Железнодорожный манометр",
    "ТМ2ж": "Железнодорожный манометр",
    "ТМВж": "Железнодорожный мановакуумметр",
}


def thread(m):
    return re.sub(r"\s+", "", m[2].upper().translate(str.maketrans("МХX*", "M×××")))


def scales(text, facts):
    """Разделяет и слитные пределы со знаком +, сохраняя исходные единицы шкалы."""
    for m in SCALE.finditer(text.replace("−", "-")):
        lo, hi = (Decimal(v.replace(",", ".")) for v in m.group(1, 2))
        if hi <= lo:
            continue
        unit = m[3].lower()
        if unit.endswith(("с", "c")) and not unit.startswith("м."):
            facts["Нижний предел измерения температуры"] = (decimal_text(lo), "°C")
            facts["Верхний предел измерения температуры"] = (decimal_text(hi), "°C")
        elif unit.startswith("м."):
            facts["Диапазон измерения уровня"] = m[0]
        else:
            if "см" in unit:
                factor, source = "0.0980665", "кгс/см²"
            elif unit[0] in "мm":
                factor, source = "1", "МПа"
            elif unit[0] in "кk":
                factor, source = "0.001", "кПа"
            else:
                factor, source = "0.000001", "Па"
            facts["Единица шкалы давления"] = source
            facts["Исходная шкала давления"] = m[0]
            facts["Нижний предел измерения давления"] = (decimal_text(lo * Decimal(factor)), "МПа")
            facts["Верхний предел измерения давления"] = (decimal_text(hi * Decimal(factor)), "МПа")


def pressure(facts, model, code):
    if m := re.fullmatch(r"Т(?:МВ?|В)-(\d)(10|11|20|21)([РТ])([А-Я]*)", model):
        _, series, location, suffix = m.groups()
        facts[SERIES] = series
        facts[LOCATION] = "радиальное" if location == "Р" else "осевое"
        if suffix:
            facts["Исполнение"] = {"КТ": "с задним фланцем", "КП": "с передним фланцем"}.get(
                suffix, suffix
            )
        if series == "10":
            if diameter := body_diameter(model):
                facts[DIAMETER] = (diameter, "мм")
            facts[METAL] = "Силумин" if ".МТИ." in facts["Исходная маркировка"] else "Сталь"
            facts["Материал штуцера"] = facts["Материал чувствительного элемента"] = "Медный сплав"
        if code.startswith("0"):
            facts["Гидрозаполнение"] = "нет"
        if re.fullmatch("0[0-6]", code):
            facts["Электроконтактная приставка"] = "нет" if code == "00" else code
    if m := re.search(r"Корпус\s*(\d+)\s*мм", facts["Исходная маркировка"], re.I):
        facts[DIAMETER] = (m[1], "мм")


def thermometer(facts, model, tail, group):
    """Расшифровывает серию и длину в маркировке, не распространяя материалы на другие серии."""
    m = re.fullmatch(r"БТ-(\d)(\d)\.(211|220)", model)
    if m:
        _, mount, series = m.groups()
        facts[SERIES] = series
        facts["Тип присоединения"] = {
            "1": "осевое",
            "2": "радиальное",
            "4": "поворотный механизм",
        }.get(mount)
        if diameter := body_diameter(model):
            facts[DIAMETER] = (diameter, "мм")
        if series == "211":
            facts["Материал штока"] = "Нержавеющая сталь"
            facts[METAL] = "Коррозионностойкая сталь"
            facts["Материал гильзы"] = (
                "Нержавеющая сталь"
                if facts.get("Верхний предел измерения температуры") == ("450", "°C")
                else "Латунь"
            )
        if "ЭКП" in group:
            facts["Электроконтактная приставка"] = "да"
    elif re.fullmatch(r"БТ-\d{2}\.(212|222)", model):
        if "Осевое присоединение" in group:
            facts["Тип присоединения"] = "осевое"
        elif "Радиальное присоединение" in group:
            facts["Тип присоединения"] = "радиальное"
    if m := re.match(r"\.?(\d{2,3})\.(\d,\d+)", tail):
        facts["Длина погружной части"] = (m[1], "мм")
        facts[ACCURACY] = m[2]
    elif re.match(r"\d,\d+", tail):
        facts[ACCURACY] = tail
    if "резьба" in group:
        facts["Исполнение резьбы"] = group.partition("(")[2].split(",")[0]


def options(text, group, facts):
    if m := re.search(r"IP\s*(\d\d)", text) or re.search(r"IP\s*(\d\d)", group):
        facts[IP] = "IP" + m[1]
    if "Двойная шкала" in text:
        facts["Двойная шкала"] = "да"
    types = [
        v
        for k, v in (
            ("NH3", "аммиачное"),
            ("C2H2", "для ацетилена"),
            ("МТИ", "МТИ"),
            ("2PNP", "2PNP"),
            ("Байонет", "байонет"),
        )
        if k in text
    ]
    types.extend(
        x for x in ("безопасное исполнение", "с выдуваемой крышкой", "DIN-разъем") if x in group
    )
    if "виброустойчив" in group:
        types.append("виброустойчивое")
    if "коррозионностойк" in group:
        types.append("коррозионностойкое")
    if types:
        facts["Опции исполнения"] = ", ".join(types)
    if m := re.search(r"П[хx×](\d+(?:,\d+)?)", text):
        facts["Перегрузочная способность"] = m[1] + "×"
    if m := re.search(r"\.(\d+)(В|DC|AC)\b", text):
        backlight = "LED" in group
        facts["Напряжение подсветки" if backlight else "Напряжение питания"] = (m[1], "В")
        if backlight:
            facts["Подсветка шкалы"] = "LED"
        if m[2] != "В":
            facts["Род тока"] = m[2]
    if m := re.search(r"(\d+-\d+)\s*[мm][АA]", text) or (
        "4-20" in text and re.search(r"(4-20)\s*мА", group)
    ):
        facts[SIGNAL] = m[1] + " мА"


def device(text, path):
    """Извлекает параметры собственного обозначения прибора, отдельно от кода заказа."""
    prefix = text.partition("-")[0]
    group = " ".join(path[1:])
    if prefix not in SENSORS:
        return None
    kind = SENSORS[prefix]
    if text.startswith("ЦМ-С-"):
        kind += " с выходным сигналом"
    if prefix == "РПД" and "датчики уровня" in group:
        kind = ("Врезной" if "Врезные" in group else "Погружной") + " датчик уровня"
    stem = text.partition("(")[0].strip()
    model, _, code = stem.partition(".")
    facts = {ITEM: kind, SERIES: prefix, "Исходная маркировка": text}
    scales(text, facts)
    options(text, group, facts)
    if prefix in {"БТ", "ТМТБ", "РПД"}:
        model = stem
        if prefix == "БТ":
            facts[SERIES] = (
                model.partition("-")[2].split(".", 1)[-1]
                if model.endswith(("211", "212", "220", "222")) and not model.endswith("23.220")
                else model[3:]
            )
    elif prefix == "ТТ":
        model = stem.split()[0].strip(".")
    elif prefix in {"РД", "РДД", "РТ", "РП"}:
        model = "-".join(stem.split("-")[:2])
        if m := re.search(r"(\d+(?:,\d+)?МПа)", text):
            facts["Исполнение"] = m[1]
    else:
        pressure(facts, model, code.split(".")[-1])
    facts[MODEL] = model
    tail = text.rsplit(")", 1)[-1]
    if m := FITTING.search(text):
        t = thread(m)
        facts[THREAD] = t
        facts["Тип резьбы"] = "NPT" if t.startswith("NPT") else t[0]
        if "×" in t:
            facts["Шаг резьбы"] = (t.split("×")[1], "мм")
        if m[1]:
            facts["Количество присоединений"] = m[1]
        tail = text[m.end() :]
    if prefix == "БТ":
        thermometer(facts, model, tail, group)
    elif m := re.match(r"\.?(\d+,\d+)", tail):
        facts[ACCURACY] = m[1]
    if prefix == "ТМД":
        if m := re.search(r"\)(\d+(?:,\d+)?[kM]Pa)", text):
            facts["Максимальное статическое давление"] = m[1]
        if m := re.search(r"\.(\dВБ)", text):
            facts["Комплектация вентильным блоком"] = m[1]
    return facts
