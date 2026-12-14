# app/infrastructure/sources/ekomera_facts.py
"""Явные характеристики приборов из наименования, обозначения и текущей ветви Excel."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text

_NUM = r"\d+(?:[.,]\d+)?"
_SIGNED = rf"[−-]?{_NUM}"
_SEP = r"\s*(?:\.{2,3}|…|[–—-])\s*"
_PRESSURE = r"(?:[км]па|бар(?:а|ов)?|кгс\s*/\s*см[2²])"
_SCALE = re.compile(rf"({_SIGNED}){_SEP}({_SIGNED})\s*({_PRESSURE})", re.I)
_AMOUNT = re.compile(rf"({_SIGNED})\s*({_PRESSURE})", re.I)
_TEMP = re.compile(rf"({_SIGNED}){_SEP}({_SIGNED})\s*°?\s*[СC]\b", re.I)
_THREAD = re.compile(rf"(?:NPT|G)\s*\d+[/\\]\d+|[МM]\d+\s*[*×хx]\s*{_NUM}", re.I)
_SERIES = re.compile(r"\b(МД02(?:\(Э\)|Э)?|МД04|МД90|МД93|КМВ|КМ|КВ|БТ-[13])(?=-|\b)", re.I)
_WITHDRAWN = re.compile(r"\bвыведен\b", re.I)


def number(value: str) -> str:
    return decimal_text(Decimal(value.replace(",", ".").replace("−", "-")))


def scale_unit(value: str) -> str:
    key = value.casefold()
    if key.startswith("кгс"):
        return "кгс/см²"
    return {"мпа": "МПа", "кпа": "кПа"}.get(key, "бар")


def threads(text: str) -> list[str]:
    result = []
    for m in _THREAD.finditer(text):
        thread = re.sub(r"\s+", "", m[0].upper()).replace("\\", "/").replace("М", "M")
        thread = re.sub("[*×ХX]", "×", thread).replace(".", ",")
        suffix = text[m.end() : m.end() + 1].upper()
        result.append(thread + {"F": " внутр.", "M": " наруж.", "М": " наруж."}.get(suffix, ""))
    return result


def scales(name: str, facts: dict, issues: list[str]) -> None:
    if m := _SCALE.search(name):
        low, high, unit = number(m[1]), number(m[2]), scale_unit(m[3])
        facts.update(
            {
                "Диапазон измерения давления": (f"{low}–{high}", unit),
                "Нижний предел измерения давления": (low, unit),
                "Верхний предел измерения давления": (high, unit),
                "Единица шкалы давления": (unit, None),
            }
        )
        if unit == "МПа" and Decimal(low) < Decimal("-0.11"):
            issues.append("Проверить отрицательный нижний предел в МПа по паспорту прибора")
        if unit == "бар" and low == "-0.1" and high == "0":
            issues.append("Проверить единицу шкалы для диапазона −0,1–0 бар")
        if re.search(r"двойн\w*\s+шкал", name, re.I):
            facts["Количество шкал"] = ("2", None)
            if second := _AMOUNT.search(name, m.end()):
                if low == "0":
                    facts["Дополнительная шкала давления"] = (
                        f"0–{number(second[1])}",
                        scale_unit(second[2]),
                    )
    elif m := _AMOUNT.search(name):
        facts["Давление"] = (number(m[1]), scale_unit(m[2]))
        facts["Единица шкалы давления"] = (scale_unit(m[2]), None)
    if m := _TEMP.search(name):
        low, high = number(m[1]), number(m[2])
        facts["Диапазон измерения температуры"] = (f"{low}–{high}", "°C")
        facts["Min измеряемая температура"] = (low, "°C")
        facts["Max измеряемая температура"] = (high, "°C")
    elif m := re.search(rf"({_NUM})\s*°?\s*[СC]\b", name, re.I):
        facts["Max измеряемая температура"] = (number(m[1]), "°C")


def accessory(name: str, facts: dict, ports: list[str]) -> None:
    low = name.casefold()
    if "в сборе" in low:
        facts["Тип изделия"] = ("разделитель сред в сборе с манометром", None)
        facts["Комплектация"] = ("разделитель сред и манометр", None)
    if "разделител" in low:
        component = low.split("в сборе")[0]
        if attach := re.search(
            r"двойной фланец|молочная гайка|фланец|clamp|под приварку", component
        ):
            facts["Присоединение разделителя"] = (attach[0].replace("clamp", "Clamp"), None)
        if dim := re.search(rf'(?<![\w/])({_NUM})\s*(мм|mm|["″])|\bDN\s*(\d+)', component, re.I):
            facts["Размер разделителя"] = (
                ("DN" + dim[3], None)
                if dim[3]
                else (number(dim[1]), "дюйм" if dim[2] in '"″' else "мм")
            )
        if "фронтальной мембраной" in low:
            facts["Тип мембраны"] = ("фронтальная", None)
        if ports and "в сборе" in low:
            facts["Резьба манометра"] = (ports[-1], None)
    if "трехходов" in low or "трёхходов" in low:
        facts["Количество ходов"] = ("3", None)
    if "для газа" in low:
        facts["Назначение"] = ("для газа", None)
    if length := re.search(rf"\bL\s*=?\s*({_NUM})|\bдлина\s+({_NUM})\s*(мм|м)\b", name, re.I):
        facts["Длина"] = (number(length[1] or length[2]), length[3] or "мм")
    if size := re.search(rf"({_NUM})\s*[*×хx]\s*({_NUM})\s*[*×хx]\s*({_NUM})", name):
        facts["Размеры"] = ("×".join(map(number, size.groups())), "мм" if "мм" in low else None)
        if "мм" in low:
            facts["Толщина"] = (number(size[3]), "мм")
    if pack := re.search(r"\((\d+)\s*шт\.?\)", low):
        facts["Количество в упаковке"] = (pack[1], "шт")
    if low.startswith("фланец") and (dim := re.search(r"\bDN(\d+)", name, re.I)):
        facts["Диаметр совместимого прибора"] = (dim[1], "мм")
    for fragment, label in (
        ("внеш. резьба", "наружная резьба"),
        ("внутр. резьба", "внутренняя резьба"),
        ("прямая", "прямое"),
        ("угловая", "угловое"),
        ("универсальный", "универсальное"),
        ("под приварку", "под приварку"),
    ):
        if fragment in low:
            facts["Исполнение"] = (label, None)
    if not ports and (m := re.search(r"(\d+/\d+[FMG])\s*-\s*(\d+/\d+[FMG])", name, re.I)):
        ports = [m[1], m[2]]
    if len(ports) >= 2:
        facts["Первое присоединение"], facts["Второе присоединение"] = (
            (ports[0], None),
            (ports[1], None),
        )
    for fragment, material in (
        ("коррозионностойкой стали", "коррозионностойкая сталь"),
        ("нерж.", "нержавеющая сталь"),
        ("лат.", "латунь"),
        ("медные", "медь"),
        ("фторопластовые", "фторопласт"),
    ):
        if fragment in low:
            facts["Материал"] = (material, None)


def describe(article: str, raw_name: str, groups: list[str]) -> tuple[str, dict, list, list]:
    name = " ".join(_WITHDRAWN.sub("", raw_name).split())
    low = name.casefold()
    path = " / ".join(groups).casefold()
    labels = name + " / " + path
    issues = []
    first = re.match(
        r"(?:мембранный разделитель сред|разделитель сред|ответная часть|капиллярная трубка|"
        r"кран [\wё]+|вентиль [\wё]+|бобышка вварная|преобразователь давления|реле давления|"
        r"термометр (?:биметаллический|коррозионностойкий)|[а-яё]+)",
        low,
    )
    facts = {"Тип изделия": (first[0] if first else groups[-1], None)}
    model = _SERIES.search(name) or _SERIES.search(article)
    series = model[1].upper().replace("МД02Э", "МД02(Э)") if model else None
    if series:
        facts["Серия"] = (series, None)
        if series in ("КВ", "КМВ"):
            facts["Тип изделия"] = ("вакуумметр" if series == "КВ" else "мановакуумметр", None)
        diameter = re.search(re.escape(model[0]) + r"-(\d+)", name, re.I) or re.search(
            r"диаметр\s+(\d+)", path, re.I
        )
        if diameter:
            facts["Диаметр корпуса"] = (diameter[1], "мм")
    if re.search(r"реле давления|преобразователь давления", low):
        facts["Модель"] = (article, None)
    if "вакуумметр" in low:
        facts["Тип изделия"] = ("манометр (вакуумметр)", None)
    if "в сборе" in low and series:
        facts["Модель манометра"] = (series, None)
    ports = (
        threads(name)
        or next((p for g in reversed(groups) if (p := threads(g))), [])
        or threads(article)
    )
    if ports:
        facts["Присоединительная резьба"] = (ports[0], None)
    if re.search(r"G\s*\d+\\\d+", raw_name, re.I):
        issues.append("Обратный слеш в исходной трубной резьбе")
    # В маркировке БТ-1-63-120С первые два числа обозначают серию и корпус.
    scale_text = re.sub(r"\bБТ-[13]-\d+(?:-(?=\d))?", " ", name, flags=re.I)
    scales(scale_text, facts, issues)
    facts.update(
        {
            label: (value, None)
            for pattern, label, value in (
                (r"электроконтакт|МД02\(Э\)", "Электроконтактное исполнение", "да"),
                (r"для гидрозаполнения", "Возможность гидрозаполнения", "да"),
                (r"гидрозаполненн", "Гидрозаполнение", "да"),
                (r"эконом", "Экономичное исполнение", "да"),
                (r"коррозионностойкий", "Коррозионностойкое исполнение", "да"),
                (r"малогабаритный", "Исполнение", "малогабаритное"),
            )
            if re.search(pattern, labels, re.I)
        }
    )
    if flange := re.search(r"(?:с )?(передн|задн)\w*\s+фланц|фланец\s+(передн|задн)", low):
        facts["Наличие фланца"] = ("да", None)
        facts["Тип фланца"] = ("передний" if "передн" in flange[0] else "задний", None)
    orientation = re.search(r"осев(?:ой|ые)|радиальн(?:ый|ые)|накладной", labels, re.I)
    if orientation:
        role = (
            "Расположение измерительного элемента"
            if series in ("БТ-1", "БТ-3")
            else "Расположение штуцера"
        )
        facts[role] = (
            {"осев": "осевое", "ради": "радиальное", "накл": "накладное"}[
                orientation[0][:4].casefold()
            ],
            None,
        )
    if series:
        length = re.search(r"\bL\s*=?\s*(\d+)", name, re.I) or re.search(r"длина\s+(\d+)", path)
        if length:
            facts["Длина измерительного элемента"] = (length[1], "мм")
    if "с переходником" in low and len(ports) >= 2:
        facts["Наличие переходника"] = ("да", None)
        facts["Резьба переходника"] = (ports[1], None)
    if m := re.search(rf"диф\.\s*({_NUM}){_SEP}({_NUM})", low):
        facts["Диапазон дифференциала"] = (f"{number(m[1])}–{number(m[2])}", None)
    if not series or "в сборе" in low:
        accessory(name, facts, ports)
    if m := re.search(r"\((кислород|ацетилен|пропан)\)", low):
        facts["Рабочая среда"] = (m[1], None)
    brand = "ЭКОМЕРА" if ("экомера" in low or series) and "в сборе" not in low else None
    if brand:
        facts["Бренд"] = (brand, None)
    if "в сборе" in low and "экомера" in low:
        facts["Бренд манометра"] = ("ЭКОМЕРА", None)
    identity = {
        "mpn": article,
        "brand": brand,
        "series": series,
        "model": article if "Модель" in facts else None,
        "kit": facts.get("Комплектация", (None,))[0],
        "technical_characteristics": "; ".join(
            f"{k}: {v}{' ' + u if u else ''}" for k, (v, u) in facts.items() if k != "Бренд"
        ),
    }
    return (
        name,
        identity,
        [{"name": k, "value": v, "unit": unit} for k, (v, unit) in facts.items()],
        issues,
    )
