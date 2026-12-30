# app/domain/specification_profiles.py
"""Проверка назначения, исполнения и размеров одной модификации по тексту и полям продавца."""

import re
from decimal import Decimal
from html import unescape

from app.domain.specification_article_codes import article, whole
from app.domain.specification_characteristic_matching import brand_agrees, canonical, contains
from app.domain.specification_evidence import cable_designations

COUNTRIES = set(
    "россия рф китай германия индия турция италия франция беларусь белоруссия казахстан чехия польша япония швеция".split()
)
# Первое совпадение определяет назначение. Крышка и комплектующие не являются базовым изделием.
KINDS = (
    ("сборка", r"по схем[еы]|в соответствии со схем|щит авр|вводно-распределительн"),
    ("пиктограмма", r"пиктограмм"),
    ("светильник", r"\bсветильник"),
    ("лампа", r"ламп[аы] накаливания"),
    ("преобразователь", r"частотн\w* преобразоват|преобразователь частот"),
    ("трансформатор", r"\bятп\b|ящик с .*трансформатор"),
    ("ящик", r"ящик силовой|силовой ящик"),
    ("вставка", r"плавк\w* вставк|вставк\w* плавк"),
    ("розетка", r"\bрозетк[аиу]"),
    ("переключатель", r"\bпереключатель"),
    ("коробка", r"\bкоробк[аи].*(?:ответвит|ввод|огнест)|ответвительн\w+ коробк"),
    ("колодка", r"клеммн\w+ (?:колодк|блок)|колодка клеммн"),
    ("ответвитель", r"ответвит|т-образн\w+ (?:отвод|соединит)"),
    ("угол", r"\bугол\b|\bугла\b"),
    ("лоток", r"лоток|лотк[иа]"),
    ("металлорукав", r"металлорукав"),
    ("ввод", r"кабельн\w* ввод|ввод кабельн"),
    ("хомут", r"\bхомут|\bстяжк"),
    ("бирка", r"\bбирк"),
    ("индикатор", r"(?:указатель|индикатор).{0,16}напряжен"),
    ("перчатки", r"перчатк"),
    ("галоши", r"\b[гк]алош"),
    ("коврик", r"\bковрик"),
    ("очки", r"\bочки\b"),
    ("знак", r"\bзнак|\bплакат"),
    ("огнетушитель", r"\bогнетушител"),
    ("аптечка", r"\bаптечк"),
    ("стремянка", r"стремянк"),
    ("болт", r"\bболт\b"),
    ("гайка", r"\bгайк[аи]"),
    ("шайба", r"\bшайб[аы]"),
)
SUPPORTS = {"угол", "ответвитель", "лоток"}
PROTECTION = {
    "перчатки",
    "галоши",
    "коврик",
    "очки",
    "индикатор",
    "знак",
    "аптечка",
    "огнетушитель",
    "стремянка",
}
FASTENERS = {"болт", "гайка", "шайба"}
KINDS = tuple((k, re.compile(pattern)) for k, pattern in KINDS)
ALIAS = {
    "лоток": ["лоток", "лотк"],
    "угол": ["угол", "угла"],
    "шайба": ["шайб"],
    "гайка": ["гайк"],
    "сборка": ["шкаф", "щит", "вру"],
    "индикатор": ["индикатор напряж", "указатель напряж"],
    "галоши": ["галош", "калош"],
    "знак": ["работают люди", "не включать"],
    "хомут": ["хомут", "стяжк"],
    "ответвитель": ["ответвит"],
    "коробка": ["коробк"],
    "ввод": ["ввод кабель", "кабельный ввод"],
    "колодка": ["клеммн"],
    "трансформатор": ["ятп"],
    "вставка": ["вставка плав", "плавкая вставка"],
}
LABELS = {
    "kind": "Тип изделия",
    "cable_mark": "Марка кабеля",
    "cores": "Количество жил",
    "section": "Сечение жилы кабеля",
    "color": "Функциональная маркировка",
    "size": "Размер",
    "country": "Страна происхождения",
    "kit": "Комплектность",
    "angle": "Угол",
    "axis": "Направление",
    "series": "Серия",
    "material": "Исполнение",
    "perforation": "Перфорация",
    "thickness": "Толщина",
    "power": "Мощность",
    "voltage": "Напряжение",
    "current": "Ток",
    "poles": "Полюса",
    "length": "Длина изделия",
    "width": "Ширина",
    "height": "Высота",
    "thread": "Резьба",
    "standard": "Стандарт",
    "model": "Модель",
    "type": "Исполнение",
    "text": "Надпись",
    "origin": "Происхождение",
    "mount": "Установка",
    "seal": "Вводы",
    "isolation": "Изоляция",
    "dn": "Условный проход",
    "temperature": "Цветовая температура",
    "base": "Цоколь",
    "frequency": "Частота",
    "brand": "Бренд",
    "class": "Класс защиты",
    "ladder": "Высота стремянки, м",
    "spec": "Требования",
    "continuous": "Непрерывная длина",
}
UNITS = {
    "section": "мм²",
    "cores": "шт",
    "length": "мм",
    "width": "мм",
    "height": "мм",
    "angle": "°",
    "thickness": "мм",
    "continuous": "м",
}


def clean_row(row):
    """Значения C и M остаются в исходнике, страна сама по себе не делает бренд обязательным."""
    brand = row.get("brand") or ""
    if canonical(brand) in COUNTRIES:
        return dict(row, brand="", country_hint=brand)
    return row


def norm(text):
    return canonical(unescape(str(text or ""))).replace("‑", "-")


def digits(value):
    return format(Decimal(value).normalize(), "f")


def kind_of(text):
    for kind, pattern in KINDS:
        if pattern.search(text):
            if kind in SUPPORTS and re.search(r"\bкрышк[аиу]\b", text):
                return "крышка " + kind
            return kind
    return ""


def family(title):
    return title.removeprefix("крышка ")


def field_values(values):
    return {norm(v["name"]): norm(v["value"]) for v in values if v.get("value")}


def extract(text, values=()):
    """Числа относятся только к явно обозначенному параметру или контексту данного изделия."""
    t = norm(text)
    f = field_values(values)
    mark = next(cable_designations(t), None)
    kind = kind_of(t)
    if (
        mark
        and re.match("ппг|мкш|пугп", mark[0], re.I)
        and not re.search("светильник|наконечник|муфта", t)
    ):
        kind = "провод" if mark[0].lower().startswith("пугп") else "кабель"
    if not kind:
        return {}
    p = {"kind": kind}

    def take(key, pattern):
        if m := re.search(pattern, t):
            p[key] = m[1]

    def prop(key, field):
        if field in f and key not in p:
            p[key] = f[field]

    take("class", r"\b(ip\s*\d{2})")
    if "class" in p:
        p["class"] = p["class"].replace(" ", "")
    elif re.fullmatch(r"\d{2}", f.get("степень защиты", "")):
        p["class"] = "ip" + f["степень защиты"]
    take("color", r"\b(ral\s*\d{4})")
    if kind in {"провод", "кабель"}:
        p["cable_mark"] = mark[0]
        if m := re.search(r"(?<![\d.,])(\d+)x(\d+(?:\.\d+)?)(?![.\d]|x\d)", t):
            p.update(cores=m[1], section=digits(m[2]))
        prop("section", "сечение жилы кабеля")
        prop("cores", "количество жил")
        if re.search(r"желт\w*[- /]+зелен|зелен\w*[- /]+желт", t + " " + f.get("цвет", "")):
            p["color"] = "жёлто-зелёный"
        take(
            "continuous",
            r"(?:одним отрезком|без разрыва|непрерывн\w*|цельн\w* отрез\w*)\s*(\d+(?:\.\d+)?)\s*м\b",
        )
    if family(kind) in SUPPORTS:
        t = re.sub(r"(?<=\d)/(?=\d)", "x", t)
        support = family(kind)
        take("series", r"\b(cpo|cd|dl|dpt|dpo|stn|sktn|sdn|skdn)\b")
        take("angle", r"\b(45|90|135)(?=°|\s*град|\b)")
        for axis in ("горизонт", "вертикал", "внеш", "внутр"):
            if axis in t:
                p["axis"] = (p.get("axis", "") + " " + axis).strip()
        take("thickness", r"\b(\d\.\d+)мм")
        if m := re.search(r"(?<!\d)(\d{2,4})x(\d{2,4})(?:x(\d{2,4}))?(?!\d)", t):
            dims = [int(n) for n in m.groups() if n]
            if max(dims) >= 1000 and support == "лоток":
                p["length"] = str(max(dims))
                dims.remove(max(dims))
            if dims:
                p["width"] = str(max(dims))
                if len(dims) > 1:
                    p["height"] = str(min(dims))
        if "width" not in p:
            take("width", r"(?:\b[вb]\s*=|осн(?:ование)?\.?\s*|ширина\s*)(\d{2,3})")
        if "width" not in p and kind.startswith("крышка"):
            take("width", r"(?<![.,\d])(\d{2,3})(?:мм|, )")
        if support == "лоток":
            take("length", r"(?:\bl[-= ]*|длин\w*\s*)(\d{4})")
            if "length" not in p and re.search(r"\b3\s*м\b", t):
                p["length"] = "3000"
            if "перфор" in t:
                p["perforation"] = "нет" if "неперфор" in t else "да"
            prop("perforation", "перфорированный")
        if re.search("оцинк|цинк", t + " " + f.get("покрытие", "") + " " + f.get("материал", "")):
            p["material"] = "оцинкованное"
        if "комплект" in t or "с крепеж" in t:
            p["kit"] = "комплект"
        for k, field in [("width", "ширина"), ("height", "высота"), ("length", "длина")]:
            # У фасонной детали габарит шире присоединяемого лотка.
            if k == "width" and support != "лоток":
                continue
            for v in values:
                if (
                    k not in p
                    and norm(v["name"]) == field
                    and v.get("unit") in ("м", "мм")
                    and re.fullmatch(r"\d+(?:\.\d+)?", norm(v["value"]))
                ):
                    p[k] = digits(
                        str(Decimal(norm(v["value"])) * (1000 if v["unit"] == "м" else 1))
                    )
    if kind in FASTENERS:
        take("thread", r"(?<!\w)[мm]\s*(\d+)")
        take("standard", r"\b(?:din|дин)\s*(\d+)")
        if kind == "болт":
            take("length", r"[мm]\d+x(\d+)")
        if "шестигр" in t:
            p["type"] = "шестигранная"
        if "кузовн" in t or "увеличенн" in t or p.get("standard") == "9021":
            p["type"] = "увеличенная"
    if kind in {
        "лампа",
        "светильник",
        "переключатель",
        "розетка",
        "преобразователь",
        "вставка",
        "трансформатор",
        "ящик",
        "индикатор",
        "перчатки",
    }:
        take("power", r"(?<![\d.])(\d+(?:\.\d+)?к?вт)\b")
        take("voltage", r"(?<![\d.])(\d+(?:[-/]\s*\d+)?[вv])\b")
        take("current", r"(?<![\d.])(\d+(?:\.\d+)?[аa])\b")
        take("frequency", r"\b(\d+гц)\b")
        if kind != "преобразователь":
            take("base", r"\b[еe](\d{2})\b")
        take("poles", r"\b(\d)\s*[pр]\b")
        take("temperature", r"\b(\d{4})[kк]\b")
        take("type", r"(кулачков|одноклавиш|schuko|ручной|аварийн|пылевлагозащищ|местного освещ)")
        if re.search("открыт|поверхностн|накладн", t + " " + f.get("монтаж", "")):
            p["mount"] = "открытая"
    if kind in {"коробка", "сборка", "хомут", "коврик", "перчатки", "пиктограмма"}:
        take("size", r"(?<![\d.])(\d+(?:\.\d+)?x\d+(?:x\d+(?:\.\d+)?(?:-\d+)?|-\d+)?)")
    if (
        kind == "коврик"
        and "size" in p
        and "-" not in p["size"]
        and "толщина" in f
        and any(norm(x["name"]) == "толщина" and x.get("unit") == "мм" for x in values)
    ):
        p["size"] += "-" + f["толщина"]
    if kind == "индикатор" and "voltage" in p:
        p["voltage"] = p["voltage"].replace(" ", "")
    if kind == "коробка":
        if "ввод" in t:
            p["seal"] = "с вводами"
        take("type", r"(огнестойк|пожаростойк)")
        take("poles", r"\b(\d+)\s*[пpр]\b")
        if "клемм" in t:
            p["kit"] = "с клеммниками"
    if kind == "металлорукав":
        take("dn", r"(?:dn|ду)=?\s*(\d+)")
        if "пвх" in t:
            p["isolation"] = "ПВХ"
    if kind == "ввод":
        take("model", r"(?:pg|пг)[- ]*(\d+(?:\.\d+)?)")
        take("size", r"\b(\d+\s*[-–]\s*\d+)мм")
    if kind in {"пиктограмма", "знак"}:
        plain = " ".join(re.findall(r"\w+", t))
        if m := re.search(r'[«"](.{3,120}?)[»"]', t):
            p["text"] = " ".join(re.findall(r"\w+", m[1]))
        elif "выход" in plain:
            p["text"] = "выход"
    if kind in {"перчатки", "коврик", "галоши"} and "диэлектрич" in t:
        p["type"] = "диэлектрические"
    if kind == "перчатки" and re.search("бесшов|б/ш", t):
        p["spec"] = "бесшовные"
    if kind == "перчатки":
        take("size", r"(?<!\d)(\d+x\d+x\d+(?:\.\d+)?-\d+)")
    if kind == "стремянка":
        take("ladder", r"(?:h=|высота )\s*(\d+(?:\.\d+)?)\s*м\b")
    if kind == "огнетушитель" and "углекислотн" in t:
        p["type"] = "углекислотный"
    if kind == "очки" and "защитн" in t:
        p["type"] = "защитные"
    if kind == "преобразователь":
        take("model", r"(?:\b)([a-zа-я]{2,6}\s*\d\.\d\s*\w+\s*\d+-\d+-\w+)")
        if "model" not in p:
            take("model", r"(?<![\w-])([а-яa-z]{2,}[\d]*-\w*\d\w*(?:-\w+){2,})(?![\w-])")
    elif kind == "бирка":
        take("model", r"\bу[- ]?(\d{2,4})\b")
    elif kind == "трансформатор":
        take("model", r"(ятп[- ]\d+(?:\.\d+)?-\d+/\d+)")
    elif kind in {"ящик", "вставка", "огнетушитель", "лампа", "светильник", "переключатель"}:
        take(
            "model",
            r"(?<!\w)((?:[а-яa-z]{2,}\d*|[а-яa-z]\d+)[- ]\d+(?:[-/.]\w+)+|[а-яa-z]{2,}-\d+)(?!\w)",
        )
    return p


def profile(row):
    """Специализированный разбор дополняет общую грамматику, не перехватывая изделия по ГОСТ."""
    p = extract(row["name"])
    kind = p.get("kind")
    if not kind or (
        kind in FASTENERS
        and (
            re.search(r"гост|шаг|прочност|точност|[мm]\d+[-–]", norm(row["name"]))
            or "thread" not in p
            or "type" not in p
        )
    ):
        return {}
    if kind == "металлорукав" and not ("dn" in p and "isolation" in p):
        return {}
    if kind in {"перчатки", "коврик", "галоши"} and "диэлектри" not in norm(row["name"]):
        return {}
    if kind == "угол" and not any(k in p for k in ("angle", "series", "axis")):
        return {}
    if kind == "провод" and "пугп" not in norm(row["name"]):
        return {}
    if m := re.search(
        r"(?:страна (?:происхождения|производства)|производство|только)\s*[:—-]?\s*([а-я]+)",
        norm(row["name"] + " " + (row.get("note") or "")),
    ):
        if m[1] in COUNTRIES:
            p["country"] = m[1]
    return p


def characteristics(p):
    return [{"name": LABELS.get(k, k), "value": v, "unit": UNITS.get(k)} for k, v in p.items()]


def plan(row, p):
    """Независимые индексные ветви по артикулу/MPN и семейству с проверкой цифр в границах."""
    code = (row.get("article") or "").strip()
    kind = p["kind"]
    seeds = ALIAS.get(family(kind), [family(kind)])
    hints = []
    if "cable_mark" in p:
        mark = p["cable_mark"].lower()
        seeds = [mark.split("нг")[0]]
        hints = [mark.split("-")[-1], mark.split("нг")[0]]
        if "cores" in p and "section" in p:
            hints.extend([p["cores"] + "x" + p["section"], p["cores"] + "х" + p["section"]])
    for key in (
        "model",
        "width",
        "length",
        "height",
        "class",
        "angle",
        "series",
        "size",
        "text",
        "standard",
        "power",
        "current",
        "dn",
        "thread",
    ):
        if key in p:
            hints.append(p[key])
    if kind.startswith("крышка"):
        hints.extend(["крышк", "крышк"])
    if "thread" in p:
        hints.extend(["м" + p["thread"], "m" + p["thread"]])
    if p.get("type") == "шестигранная":
        hints.append("шестигр")
    if family(kind) == "ответвитель":
        hints.extend(["-образ", "-ответв"])
    if p.get("perforation") == "да":
        hints.append("перфор")
    if row.get("brand"):
        hints.append(row["brand"])
    return ([code] if code else []), dict(
        profile=True,
        anchors=seeds,
        hints=hints,
        code=code,
        extended=kind in FASTENERS or family(kind) in SUPPORTS,
    )


def assess_profile(row, wanted, offer, own):
    """Сравниваем только признаки одной позиции. Противоречие важнее совпавшего кода."""
    title = offer.get("name") or ""
    text = norm(title)
    p = extract(title, own)
    kind = wanted["kind"]
    f = field_values(own)
    if kind == "преобразователь" and offer.get("sheet_profile") == "newinex_xlsx":
        # Шапка серии во множественном числе, а обозначение может содержать
        # десятичную часть. Подтверждаем только полную модель собственной строки.
        models = {article(v["value"]) for v in own if v["name"] == "Модель"}
        mpn = article(offer.get("mpn"))
        requested = row.get("article") or row.get("comparison_article")
        if (
            mpn
            and models == {mpn}
            and article(offer.get("article")) == mpn
            and f.get("тип изделия") == "преобразователь частоты"
            and whole(mpn, title)
            and (article(requested) == mpn or (not requested and whole(mpn, row["name"])))
        ):
            p.setdefault("kind", kind)
            p["model"] = norm(mpn)
            wanted = {"model": p["model"], **wanted}
            if voltage := f.get("входное напряжение"):
                p["voltage"] = norm(f"{voltage} В")
    if "country" in wanted:
        p["country"] = f.get("страна происхождения") or f.get("страна производства")
    if (
        "class" in wanted
        and not p.get("class")
        and re.fullmatch(r"ip\s*\d\d", f.get("степень защиты", ""))
    ):
        p["class"] = f["степень защиты"].replace(" ", "")
    if "text" in wanted and contains(" ".join(re.findall(r"\w+", text)), wanted["text"]):
        p["text"] = wanted["text"]
    if "model" in wanted and not p.get("model") and contains(text, wanted["model"]):
        p["model"] = wanted["model"]
    code = norm(row.get("article"))
    ids = [norm(offer.get(k)) for k in ("article", "mpn", "sku")]
    token = bool(code and contains(text, code))
    direct = bool(code and (code in ids[:2] or token))
    suffix = re.search(r"(?<!\w)" + re.escape(code) + r"([a-zа-я]{1,6})\b", text) if code else None
    brand = brand_agrees(row.get("brand") or "", offer)
    reasons = []
    conflicts = []
    missing = []
    matched = set()
    for k, v in wanted.items():
        if k == "continuous":
            continue
        value = p.get(k)
        label = LABELS[k]
        if value == v:
            matched.add(k)
        elif not value:
            missing.append(dict(name=label, required_value=v, candidate_value=None))
        else:
            conflicts.append(f"{label} — требуется {v}, указано {value}")
    if kind in {"кабель", "провод"}:
        for label in ("тип", "марка кабеля"):
            if designation := next(cable_designations(f.get(label, "")), None):
                if designation[0] != wanted["cable_mark"]:
                    conflicts.append("Расхождение марки в полях поставщика")
        for role, field in [("cores", "количество жил"), ("section", "сечение жилы кабеля")]:
            value = f.get(field, "")
            if (
                role in wanted
                and re.fullmatch(r"\d+(?:\.\d+)?", value)
                and digits(value) != wanted[role]
            ):
                conflicts.append("Противоречие поля поставщика — " + field)
    if (
        kind == "крышка ответвитель"
        and not direct
        and not re.search(r"[тt][- ](?:обр|ответ)", text)
    ):
        reasons.append("Не подтверждена крышка Т-образного ответвителя")
    if (
        kind == "болт"
        and re.search(r"с гайк|с шайб|комплект|с фланц", text)
        and "комплект" not in norm(row["name"])
    ):
        conflicts.append("Комплект вместо отдельного болта")
    if (
        family(kind) == "ответвитель"
        and re.search(r"переходник|верт\.|вертикальн|с разворотом|редукц", text)
        and "вертикал" not in wanted.get("axis", "")
    ):
        conflicts.append("Иное исполнение ответвителя")
    if kind in {"переключатель", "розетка"} and kind_of(f.get("тип изделия", "")) not in {"", kind}:
        conflicts.append("Противоречие типа товара и заголовка")
    if kind == "гайка" and re.search(
        r"удлиненн|колпач|din\s*(?:6334|1587|985)\b|врезн|мебельн|забивн|заклепочн|с нейлонов|самоконтр",
        text,
    ):
        conflicts.append("Специальное исполнение гайки")
    if kind == "знак" and "text" not in wanted:
        conflicts.append("Не задана надпись")
    if kind == "хомут" and re.search("труб|сантех|червячный|силовой", text):
        conflicts.append("Не для кабельных жгутов")
    if family(kind) in SUPPORTS:
        for key, field in (
            ("width", "ширина"),
            ("height", "высота"),
            ("thickness", "толщина металла"),
        ):
            if key == "width" and family(kind) != "лоток":
                continue
            v = f.get(field, "")
            if (
                key in wanted
                and re.fullmatch(r"\d+(?:\.\d+)?", v)
                and any(norm(x["name"]) == field and x.get("unit") == "мм" for x in own)
            ):
                if digits(v) != wanted[key]:
                    conflicts.append("Расхождение параметра поставщика — " + field)
                elif not p.get(key):
                    matched.add(key)
                    missing = [m for m in missing if m["name"] != LABELS[key]]
    if kind in FASTENERS and re.search(
        r"внутренн\w* шестигран|din\s*912\b|имбус|с углублен|анкер|закладн|крюк|барашек|рым-|фланц|гровер|стопорн|соединительн\w* гайк|самоконтр|низкая|высокая",
        text,
    ):
        conflicts.append("Другое конструктивное исполнение крепежа")
    if kind in {
        "кабель",
        "провод",
        "розетка",
        "коробка",
        "светильник",
        "лоток",
        "огнетушитель",
    } and re.search(
        r"^(?:аксессуар|рамка|крепление|держатель|крышка|монтажная плата|кронштейн|подставка|блок питания|заглушка)\b",
        text,
    ):
        conflicts.append("Принадлежность вместо изделия")
    if kind == "сборка":
        conflicts.append("Состав по схеме не подтверждён")
    if kind == "аптечка":
        conflicts.append("Не задан состав и назначение аптечки")
    if kind == "преобразователь" and "model" not in matched:
        conflicts.append("Не подтверждена полная модель привода")
    if "country" in wanted and "country" not in matched:
        conflicts.append("Не подтверждена требуемая страна происхождения")
    differences = []
    if suffix:
        differences.append(f"Исполнение в названии {suffix[0]}, код запроса {code}")
    if code and not direct:
        differences.append(f"Не подтверждён артикул {code}")
    if not brand:
        differences.append("Не подтверждён бренд " + row["brand"])
    if family(kind) in SUPPORTS and (not brand or (code and not direct)) and "series" not in wanted:
        differences.append("Проверить совместимость с системой лотков")
    if "series" in wanted and "series" not in matched:
        differences.append("Серия требует согласования")
    if code == ids[2] and code and not direct:
        differences.append("Совпал только код продавца")
    analog = not brand or bool(code and not direct) or bool(suffix and not direct)
    can_replace = bool(
        re.search("или аналог|допускается замен", norm(row["name"] + " " + (row.get("note") or "")))
    )
    prohibited = bool(
        re.search(
            "только данн|замена запрещена|без замен|аналог\\w* не допуска",
            norm(row["name"] + " " + (row.get("note") or "")),
        )
    )
    if prohibited and analog:
        conflicts.append("Замена запрещена")
    essential = {
        "кабель": {"cable_mark", "cores", "section"},
        "провод": {"cable_mark", "cores", "section"},
        "лоток": {"width", "length", "height", "perforation"},
        "крышка лоток": {"width", "length"},
        "болт": {"thread", "length", "type"},
        "гайка": {"thread", "type"},
        "шайба": {"thread", "standard"},
        "хомут": {"size"},
        "бирка": {"model"},
        "ввод": {"size", "model"},
        "металлорукав": {"dn", "isolation"},
        "знак": {"text"},
        "угол": {"width", "axis", "angle"},
        "ответвитель": {"width"},
        "крышка угол": {"width", "axis"},
        "крышка ответвитель": {"width"},
    }.get(kind, set())
    essential |= wanted.keys() & {
        "color",
        "country",
        "model",
        "class",
        "power",
        "voltage",
        "current",
        "size",
        "poles",
        "base",
        "height",
        "axis",
        "angle",
        "thickness",
        "standard",
        "dn",
        "isolation",
        "text",
    }
    if kind in PROTECTION:
        essential.update(wanted)
    if kind == "коробка":
        essential.update(wanted.keys() & {"type", "kit", "seal", "size"})
    if family(kind) in SUPPORTS and "kit" in wanted and not direct:
        essential.add("kit")
    if "kind" not in matched or not essential <= matched or (len(matched) < 2 and not direct):
        reasons.append("Не подтверждены назначение и обязательные параметры")
    if kind in {"очки", "галоши"} and not direct:
        reasons.append("Не подтверждены исполнение и класс защиты")
    if (
        kind
        not in PROTECTION
        | FASTENERS
        | SUPPORTS
        | {"кабель", "коробка", "провод", "бирка", "хомут", "ввод", "металлорукав"}
        and not kind.startswith("крышка")
        and not direct
        and "model" not in matched
    ):
        reasons.append("Не подтверждены модель или полный код изделия")
    if kind == "ответвитель" and not re.search(r"[тt][- ](?:обр|ответ)", text) and not direct:
        reasons.append("Не подтверждено Т-образное исполнение")
    possible = not conflicts and not reasons
    approval = bool(
        analog
        and not can_replace
        or ("series" in wanted and "series" not in matched)
        or family(kind) in SUPPORTS
        and analog
        or kind in PROTECTION
        and not direct
    )
    allowed = possible and not approval
    if direct and suffix:
        differences.append("Суффикс не отброшен, требуется проверка варианта поставки")
    hints = differences + [
        "Не подтверждено — " + m["name"] + " " + m["required_value"] for m in missing
    ]
    status = (
        "conflict"
        if conflicts
        else "insufficient"
        if not allowed
        else "preliminary"
        if hints
        else "exact"
    )
    return dict(
        accepted=allowed,
        match_status=status,
        pricing_eligibility="automatic"
        if allowed
        else "reference_only"
        if possible
        else "excluded",
        relation="analogue" if analog else "same",
        differences=differences,
        article_evidence="field"
        if direct and code in ids[:2]
        else "title"
        if token
        else "variant"
        if suffix and brand
        else "sku"
        if code and code == ids[2]
        else None,
        confirmed_roles=sorted("type" if k == "kind" else k for k in matched),
        confirmed_characteristics=characteristics(
            {k: v for k, v in wanted.items() if k in matched}
        ),
        conflicting_characteristics=conflicts,
        source_conflicts=[],
        unconfirmed_characteristics=missing,
        evidence={LABELS[k]: {"supplier": [v]} for k, v in p.items() if v},
        evidence_sources=["supplier_title"] if matched else [],
        order_allowed=status == "exact",
        requires_confirmation=status != "exact",
        reasons=conflicts + reasons + hints,
        technical_comment=". ".join(hints),
    )
