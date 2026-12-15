# app/infrastructure/sources/rashwork_facts.py
"""Технические обозначения из двух прайсов РАШВОРК. Поля проходят общую нормализацию."""

import re
from decimal import Decimal

BRANDS = re.compile(r"\b(рашворк|rushwork|плеск|plesk|valtec)\b", re.I)
BRAND_NAMES = {
    "rushwork": "РАШВОРК",
    "рашворк": "РАШВОРК",
    "плеск": "ПЛЕСК",
    "plesk": "ПЛЕСК",
    "valtec": "VALTEC",
}
DN = "Условный проход"
PN = "Номинальное давление"
TYPE = "Тип изделия"
VOLTAGE = "Напряжение питания"
SQUARE = "Размер монтажного квадрата"
ISO = "Монтажное присоединение ISO 5211"
BODY = "Материал корпуса"
SEAL = "Материал уплотнения"
TYPES = (
    ("комплект сигнализатор", "Комплект сигнализаторов"),
    ("магнитная вставка", "Магнитная вставка"),
    ("редуктор четвертьоборотный", "Редуктор четвертьоборотный"),
    ("привод электрический", "Электропривод"),
    ("привод пневматический", "Пневмопривод"),
    ("задвижка", "Задвижка"),
    ("затвор дисковый", "Затвор дисковый поворотный"),
    ("кран пробковый", "Кран пробковый"),
    ("кран шаровой", "Кран шаровой"),
    ("клапан обратный", "Клапан обратный"),
    ("клапан балансировочный", "Клапан балансировочный"),
    ("фильтр сетчатый", "Фильтр сетчатый"),
    ("компенсатор", "Компенсатор"),
    ("вентиль запорный", "Вентиль запорный"),
)
ROLES = {
    "корпус": BODY,
    "диск": "Материал диска",
    "клин": "Материал клина",
    "пластины": "Материал пластин",
    "уплотнение": SEAL,
    "конус": "Материал конуса",
    "шар": "Материал шара",
    "покрытие шара": "Покрытие шара",
    "фланец": "Материал фланца",
    "резьбовое соединение": "Материал резьбового соединения",
    "сетка": "Материал сетки",
    "клапан": "Материал клапанов",
}
GRADE = {"GG25": "GJL-250 (GG25)", "GGG40": "GJS-400-15 (GGG40)", "GGG50": "GJS-500-7 (GGG50)"}
MATERIAL = re.compile(
    r"\b(" + "|".join(ROLES) + r")(?: шара)?\s*[-–]\s*(.+?)"
    r"(?=\s+(?:" + "|".join(ROLES) + r")\s*[-–]|[,;]|$)",
    re.I,
)
TEMP = re.compile(r"([+\-−]?\d+)\s*(?:\.{2,3}|…|–)\s*([+\-−]?\d+)")
DISCRIMINATORS = (VOLTAGE, ISO, SQUARE, "Модель привода", "Размер ячейки")


def brand(text):
    match = BRANDS.search(text)
    return BRAND_NAMES[match[1].lower()] if match else None


def designation(name):
    match = re.search(BRANDS.pattern + r"\.?\s+((?:VT\.|П?\d)[\w./,-]*[\w])", name, re.I)
    return match[2] if match else None


def article(value):
    return re.sub(r"(?<=\d)\s+(?=\.\d)", "", str(value).strip())


def equipment(name, paths, kind, mpn, facts, diagnostics):
    """Уточняет исполнение по строке и заголовкам её ветки без переноса соседних групп."""
    group = " ".join(paths)
    text = name + " " + group
    lower = text.casefold()

    def add(label, value, unit=None):
        facts.setdefault(label, (str(value), unit))

    if not mpn and (model := re.search(r"\b[A-Z]{2,}\d+[A-Z]+\b", name)):
        add("Модель", model[0])
    if kind == "Клапан обратный" and re.search("под[ъь][её]мный", name, re.I):
        add("Тип клапана", "Подъёмный")
        if steel := re.search(r"сталь\s+([A-Z]+-[A-Z]\d+)", name, re.I):
            add(BODY, "Сталь " + steel[1])
    if kind == "Задвижка" and "обрезиненным клином" in lower:
        facts[TYPE] = ("Задвижка с обрезиненным клином", None)
        if "штурвал" in lower:
            add("Тип управления", "штурвал")
    if DN in facts and (model := re.match(r"^\d{3,4}-(\d{3,4})-\d+", mpn or "")):
        if int(model[1]) != int(facts[DN][0]):
            diagnostics.append({"field": DN, "name": facts[DN][0], "article": model[1]})
    if kind == "Электропривод":
        add("Тип привода", "Электрический")
        if delay := re.search(r"(\d+)\s*сек\b", name, re.I):
            add("Время срабатывания", delay[1], "с")
    if kind in {"Электропривод", "Пневмопривод", "Редуктор четвертьоборотный"} and mpn:
        add("Модель", mpn)
        if mpn.isdigit():
            add("Серия", mpn)
    if kind == "Пневмопривод":
        add("Тип привода", "Пневматический")
        if action := re.search(r"\b(DA|SR)\b", name, re.I):
            add(
                "Тип действия",
                "DA — двойного действия"
                if action[1].upper() == "DA"
                else "SR — одностороннего действия с возвратной пружиной",
            )
    if "четвертьоборотн" in lower and kind in ("Электропривод", "Пневмопривод"):
        add("Исполнение", "Четвертьоборотный")
    if re.search(r"\bISO\s*5211\b", name, re.I):
        add("Стандарт присоединения привода", "ISO 5211")
    if "без указателя положения" in lower:
        add("Индикатор положения", "Нет")
    if "для систем пожаротушения" in lower:
        add("Назначение", "Для систем пожаротушения")
    if kind == "Затвор дисковый поворотный":
        if "под привод" in lower and "Тип управления" not in facts:
            add("Исполнение под привод", "Да")
        if re.search(r"2[- ]?х\s*эксцентриков|двухэксцентриков", text, re.I):
            add("Количество эксцентриситетов", 2)
        if length := re.search(r"EN\s*(558-1)\s*series\s*(\d+)", text, re.I):
            add("Стандарт строительной длины", f"EN {length[1]}, series {length[2]}")
        if switch := re.search(r"[РP]9300[-\w]*", name, re.I):
            add("Сигнализаторы конечных положений", switch[0])
        if seal := re.search(r"уплотнение\s+(EPDM|NBR|PTFE|Viton)\b", name, re.I):
            add(SEAL, seal[1])
    if kind == "Кран шаровой":
        add("Тип крана", "шаровой")
        if rated := re.search(
            r"максимальное рабочее давление\s+(\d+(?:[,.]\d+)?)\s*бар", text, re.I
        ):
            add("Максимальное рабочее давление", rated[1].replace(",", "."), "бар")
        if "полнопроходной" in lower:
            add("Полнопроходной", "Да")
        if body := re.search(r"двухсоставной|тр[её]хсоставной", lower):
            add("Конструкция", body[0].replace("трех", "трёх"))
    if kind == "Вентиль запорный" and (packing := re.search("сальниковый|сильфонный", lower)):
        add("Тип уплотнения", packing[0])
    if kind == "Фильтр сетчатый" and "магнитн" in lower and "вставк" in lower:
        add("Магнитная вставка", "Да")
    if kind == "Магнитная вставка":
        add("Назначение", "Принадлежность к фильтру")
    if kind == "Компенсатор" and "EPDM" in text:
        add(BODY, "EPDM")


def technical(name, paths, mpn, maker, diameter=None, pressure=None, temperature=None):
    facts = {}
    diagnostics = []

    def add(label, value, unit=None):
        if value is not None:
            facts[label] = (str(value), unit)

    lower = name.casefold()
    kind = next((v for k, v in TYPES if k in lower), None)
    add(TYPE, kind)
    add("Бренд", maker)
    add("Техническое обозначение", mpn)
    if maker and mpn:
        series = re.match(r"^(П?\d+)[.-]", mpn)
        if series:
            add("Серия", series[1])
    for label, pattern in ((DN, r"(?:DN|Ду)\s*0*(\d+)"), (PN, r"\b(?:PN|Ру)\s*0*(\d+(?:/\d+)*)")):
        text = re.sub(r"фланц[ыа-я]*\s*(?:на\s*)?PN\s*\d+", "", name, flags=re.I)
        m = re.search(pattern, text, re.I)
        if m and "/" in m[1]:
            add("Варианты PN", m[1])
        elif m:
            add(label, int(m[1]))
    if diameter is not None:
        value = str(int(Decimal(str(diameter))))
        if DN in facts and facts[DN][0] != value:
            diagnostics.append({"field": DN, "name": facts[DN][0], "column": value})
        else:
            add(DN, value)
    if pressure is not None:
        number = Decimal(str(pressure).replace(",", "."))
        nominal = number if PN in facts and number == Decimal(facts[PN][0]) else number * 10
        value = format(nominal.normalize(), "f")
        if PN in facts and value != facts[PN][0]:
            diagnostics.append({"field": PN, "name": facts[PN][0], "column": value})
        else:
            add(PN, value)
    flange = re.search(r"фланц[ыа-я]*\s*(?:на\s*)?PN\s*(\d+)", name, re.I)
    if flange:
        add("Номинальное давление фланцев", flange[1])
    for m in MATERIAL.finditer(name):
        value = re.split(r"\s+(?:Tmax|М/Ф|Ф/Ф)\b", m[2], flags=re.I)[0].strip()
        value = re.sub(r"\bCF8М\b", "CF8M", value)
        add(ROLES[m[1].lower()], GRADE.get(value.upper(), value))
    short = re.search(r"\b(GG[G]?\d+)\s*/\s*(GG[G]?\d+|CF8M?)\s*/\s*(EPDM|NBR|VITON)\b", name, re.I)
    if not short and kind == "Затвор дисковый поворотный" and paths:
        short = re.search(
            r"\b(GG[G]?\d+)\s*/\s*(GG[G]?\d+|CF8M?)\s*/\s*(EPDM|NBR|VITON)\b", paths[-1], re.I
        )
    if short:
        for k, v in zip((BODY, "Материал диска", SEAL), short.groups(), strict=True):
            if k not in facts:
                add(k, GRADE.get(v.upper(), v.upper()))
    for token, value in (
        ("м/ф", "межфланцевый"),
        ("ф/ф", "фланцевый"),
        ("вр/вр", "внутренняя резьба с обеих сторон"),
        ("св/св", "под сварку с обеих сторон"),
    ):
        if token in lower:
            add("Тип присоединения", value)
    if "фланцевый" in lower and "Тип присоединения" not in facts:
        add("Тип присоединения", "фланцевый")
    for token in ("рукоятка-рычаг", "рукоятка", "штурвал", "редуктор"):
        if token in lower and kind not in ("Редуктор четвертьоборотный", "Комплект сигнализаторов"):
            add("Тип управления", token)
            break
    drive = re.search(
        r"\b(AUMA)\s+([A-Z]+\d[\w./-]*)|\b(ГЗ)[- ]([А-Я][\w./-]*)|электроприводом\s+(РАШВОРК)\s+([\d-]+)",
        name,
        re.I,
    )
    if drive:
        add("Тип управления", "электропривод")
        add("Производитель привода", drive[1] or drive[3] or drive[5])
        add("Модель привода", drive[2] or drive[6] or drive[0])
    for label, pattern, unit in (
        (VOLTAGE, r"(\d+)\s*[ВV]\b", "В"),
        ("Крутящий момент", r"(\d+)\s*Н[·\s]*м\b", "Н·м"),
        ("Размер ячейки", r"ячейка\s*[-–]?\s*(\d+(?:[,.]\d+)?)\s*мм", "мм"),
        ("Max температура рабочей среды", r"[TТ]max\s*(?:=|[-–])?\s*([+\-]?\d+)", "°C"),
        ("Степень защиты IP", r"\b(IP\d{2})\b", None),
    ):
        match = re.search(pattern, name, re.I)
        if match:
            title = (
                "Max допустимое напряжение"
                if label == VOLTAGE and re.search(r"до\s*$", name[: match.start()], re.I)
                else label
            )
            add(title, match[1].replace(",", "."), unit)
    group_v = re.search(r"(\d+)\s*[ВVB]\b", paths[-1], re.I) if paths else None
    if group_v:
        if VOLTAGE not in facts:
            add(VOLTAGE, group_v[1], "В")
        elif group_v[1] != facts[VOLTAGE][0]:
            diagnostics.append({"field": VOLTAGE, "group": group_v[1], "name": facts[VOLTAGE][0]})
    square = re.search(r"\b(\d+)\s*[xх×]\s*(\d+)(?:\s*мм|\b)", name, re.I)
    if not square and kind == "Пневмопривод":
        square = re.search(r"-(\d+)/(\d+)$", mpn or "")
    if square:
        add(SQUARE, f"{square[1]}×{square[2]}", "мм")
    iso = re.search(r"ISO\s*5211[\s,–-]*(F\d+(?:/F\d+)*)", name, re.I)
    if iso:
        add(ISO, iso[1].upper())
    for phrase in (
        "двухстворчатый",
        "тарельчатый",
        "шаровой",
        "одностворчатый",
        "антивибрационный",
    ):
        if phrase in lower and phrase not in (kind or "").lower():
            previous = facts.get("Исполнение", ("",))[0]
            add("Исполнение", ", ".join(filter(None, (previous, phrase))))
    if paths and "возвратной пружиной" in paths[-1].lower() and "уточни" in paths[-1].lower():
        diagnostics.append({"field": "Пневмопривод", "note": "Уточнить НО/НЗ и давление питания"})
    if temperature:
        choice = str(temperature)
        if ":" in choice:
            seal = facts.get(SEAL, ("",))[0]
            choice = next(
                (
                    s.partition(":")[2]
                    for s in choice.splitlines()
                    if seal and seal.lower() in s.partition(":")[0].lower()
                ),
                "",
            )
        m = TEMP.search(choice)
        if m:
            add("Температурный диапазон", "…".join(m.groups()).replace("−", "-"), "°C")
    equipment(name, paths, kind, mpn, facts, diagnostics)
    params = [{"name": n, "value": v, "unit": u} for n, (v, u) in facts.items()]
    for issue in diagnostics:
        if "column" in issue:
            params.append({"name": issue["field"], "value": issue["column"], "unit": None})
    variant = "; ".join(f"{k}={facts[k][0]}" for k in DISCRIMINATORS if k in facts)
    return params, diagnostics, variant
