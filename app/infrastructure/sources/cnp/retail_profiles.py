# app/infrastructure/sources/cnp/retail_profiles.py
"""Собственные условия разделов и исключения из общих характеристик."""

import re
from collections.abc import Callable
from decimal import Decimal

from app.infrastructure.sources.cnp.retail_marking import STEEL
from app.infrastructure.sources.cnp.retail_tables import price_number


def profile(add: Callable, family: str, technical: list[str], item: dict, version: str) -> None:
    text = " ".join(technical)
    code = item["article"]
    model = item["model"]
    if m := re.search(
        r"Входная(?:/|, )выходная камер[аы] - (.+)",
        version
        if version.startswith("Входная")
        else next(
            (line for line in technical if line.startswith("Входная/выходная камера - ")), ""
        ),
    ):
        add("Материал камеры", m[1].replace("cталь", "сталь"))
    if family in ("CDMF", "CDM(F)E"):
        if "основание и фонарь насоса из чугуна HT200/QT500" in text:
            add("Материал основания", "чугун HT200/QT500")
            add("Материал фонаря", "чугун HT200/QT500")
        if "в стандарте имеют фланцы PN16" in text and re.match("CDM(?:F?(?:E65|65|85))-", code):
            add("Номинальное давление фланцев", "16")
        if "Степень защиты двигателя и преобразователя частоты: IP55" in text:
            add("Степень защиты", "IP55")
        if "Диапазон регулировки: 30-50 Гц" in text:
            add("Диапазон регулировки частоты", "30…50", "Гц")
    if family == "TD" and "нержавеющей стали SS304" in text:
        if "(I)" in model:
            if re.match(r"TD(?:(?:32-(?:6|10)|50-(?:6|11))\(I\)|(?:300|350)-)", model):
                add("Материал корпуса", "чугун HT200")
            else:
                add("Материал проточной части", STEEL)
        elif "TD - корпус, рабочие колеса из чугуна" in text:
            add("Материал корпуса", "чугун")
        if "PN10" in version:
            add("Максимальное рабочее давление", "10", "бар")
    if family == "TDE" and version.startswith("Корпус"):
        add("Материал корпуса", "чугун")
    if family == "LLT(S)" and "корпус чугун, рабочие колеса из нерж. стали SS304" in text:
        add("Материал корпуса", "чугун")
        add("Материал рабочего колеса", STEEL)
    if family.startswith("CMS") and (match := re.search(r"корпус - ([^,]+)", text)):
        add("Материал корпуса", match[1])
        if "вал - нержавеющая сталь SS304" in text:
            add("Материал вала", STEEL)
    if family == "NIS" and "корпус и рабочее колесо из чугуна" in text:
        add("Материал корпуса", "чугун")
    if family == "NISO" and version.startswith("Корпус-ковкий чугун QT500-7"):
        exception = "корпус выполнен из чугуна HT200" in text and re.match(
            r"NISO(?:50-32|65-50|80-65)-160G", model
        )
        add("Материал корпуса", "чугун HT200" if exception else "ковкий чугун QT500-7")
    if family == "NM" and "Проточная часть" in version:
        add("Материал проточной части", "чугун HT200" if "HT200" in version else "чугун")
    if family == "SZ" and "материал F26 - до +100°С" in text:
        add("Материал корпуса", version)
        add("Материал рабочего колеса", version)
        if version in ("Фторпласт F26", "Фторпласт F46"):
            add("Температура рабочей среды", "-15…+100" if "F26" in version else "-15…+120", "°C")
    if family in ("NES", "NESO", "SMM"):
        if "СС420" in text or "SS420" in text:
            add("Материал вала", "нержавеющая сталь SS420")
        if "Графит/Керамика" in text:
            add("Материал торцевого уплотнения", "Графит/Керамика")
        if "Корпус, колесо-чугун HT200" in version:
            add("Материал корпуса", "чугун HT200")
        elif "Материал корпуса, рабочего колеса - чугун" in text:
            add("Материал корпуса", "чугун")
    if family == "WLT" and "рабочее колесо из нерж. стали SS304" in text:
        add("Материал рабочего колеса", STEEL)
        if version in ("WLT", "WLTS", "WLTSF"):
            add("Материал корпуса", STEEL if version == "WLTSF" else "чугун")
    if family == "ZM" and "Материал корпуса и рабочего колеса SS304" in version:
        add("Материал корпуса", STEEL)
        add("Материал рабочего колеса", STEEL)
    if family == "JM":
        if "Тип присоединения: фланцевое, DN25" in text:
            add("Тип присоединения", "фланцевое")
        if "Питание: трехфазное" in text:
            add("Количество фаз", "3")
    if family.startswith("PBS") or family == "PFFS":
        if "Номинальное напряжение: 3×380 В" in text:
            add("Количество фаз", "3")
            add("Напряжение питания", "380", "В")
        if m := re.search(r"УПД с (\d+) насосами", version):
            add("Количество насосов", m[1], "шт")
        elif "состоит из двух вертикальных многоступенчатых насосов CDM" in text:
            add("Количество насосов", "2", "шт")
    if family == "HCM":
        if m := re.search(r"(\d+) x (\d+) B \(" + re.escape(version[-5:]) + r"\)", text):
            add("Количество фаз", m[1])
            add("Напряжение питания", m[2], "В")
        if "резьбовое трубное соединение" in text:
            add("Тип присоединения", "резьбовое")
        if "проточной частью из нержавеющей стали AISI 304" in text:
            add("Материал проточной части", "нержавеющая сталь AISI 304")
        if "мембранным баком объемом 3 л" in text:
            add("Общий объём бака", "3", "л")
        add("Модель контроллера", item["description"])
    if family == "SM" and "рабочими колесами из термопластика POM" in text:
        add("Материал рабочего колеса", "термопластик POM")
    if family == "SDS" and re.match("SDS M?F", model) and "Длина кабеля - 8 м" in text:
        add("Длина кабеля", "8", "м")
        add("Поплавковый выключатель", "есть")
    if family.startswith("WQ") or family == "SHP":
        if "проточная часть, рабочие колеса из чугуна" in text:
            add("Материал рабочего колеса", "чугун")
            add("Материал проточной части", "чугун")
        if "кабелем длиной 9 метров" in text:
            add("Длина кабеля", "9", "м")
        if "*" in model and "рубашкой охлаждения" in text:
            add("Рубашка охлаждения", "есть")
    if family == "NPW" and "корпус насоса - чугун" in text:
        add("Материал корпуса насоса", "чугун")
    if family == "QY" and "Материалы насосов: нерж. ст. AISI 304" in text:
        add("Материал", "нержавеющая сталь AISI 304")
    if family == "Двигатели" and model:
        if m := re.search(r"Температура окружающей среды: от ([+-]?\d+) до ([+-]?\d+)°", text):
            add("Температура окружающей среды", m[1] + "…" + m[2], "°C")
        if model.endswith("-B3") and "B3 - по умолчанию" in text:
            add("Монтажное исполнение", "B3")
    if family in ("PD X", "ЩУН"):
        if m := re.search(r"(\d+)\s*[хx×]\s*(\d+(?:[.,]\d+)?)\s*кВт", item["description"]):
            add("Количество насосов", m[1], "шт")
            add("Мощность одного насоса", m[2].replace(",", "."), "кВт")
            if family == "PD X":
                if "Прямой (DOL)" in text:
                    add("Способ пуска", "прямой (DOL)")
                if "IP 54" in text:
                    add("Степень защиты", "IP54")
                if "1 × 220 В либо 3 × 380В (50 Гц)" in text:
                    add("Напряжение питания", "1 × 220 В / 3 × 380 В")
                    add("Частота питающей сети", "50", "Гц")
            elif "плавный пуск, от 22 кВт" in text:
                if price_number(m[2]) >= 22:
                    add("Способ пуска", "плавный")
                elif price_number(m[2]) <= Decimal("18.5"):
                    add("Способ пуска", "прямой")
