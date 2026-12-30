# app/infrastructure/sources/cnp/retail_facts.py
"""Факты CNP из строк, заголовков, технических блоков и проверенных легенд."""

import re
from decimal import Decimal

from app.domain.characteristics import decimal_text
from app.infrastructure.sources.cnp.retail_documents import Sheet, require
from app.infrastructure.sources.cnp.retail_marking import decode
from app.infrastructure.sources.cnp.retail_profiles import profile
from app.infrastructure.sources.cnp.retail_tables import Layout, price_number

LIMITS = {
    "Расход": "Максимальный расход",
    "Напор": "Максимальный напор",
    "Мощность": "Максимальная мощность",
    "Расход, макс.": "Максимальный расход",
}
TEMP = re.compile(r"([+-]?\d+)\s*[°º][СC]\s*[~…]\s*([+-]?\d+)\s*[°º][СC]")


def technical(section: dict, rows: dict, first: int) -> dict:
    """Раздел завершается первой таблицей, последующие подзаголовки живут в своей группе."""
    limits = {}
    provenance = []
    lines = []
    for n, cols in rows.items():
        if n >= first:
            break
        for line in cols.values():
            lines.append(line)
            if match := re.fullmatch(
                r"([^:]+):\s*(до [+-]?\d+(?:[.,]\d+)?\s*(?:м³/ч|м|кВт|бар|л/ч|°С))[.;]?", line
            ):
                field = LIMITS.get(match[1], match[1])
                limits[field] = match[2]
                value, unit = re.fullmatch(r"до ([+-]?\d+(?:[.,]\d+)?)\s*(.+)", match[2]).groups()
                value = value.replace(",", ".")
                if field == "Максимальная мощность" and unit == "кВт":
                    value, unit = decimal_text(Decimal(value) * 1000), "Вт"
                provenance.append(
                    dict(
                        name=field,
                        value=value,
                        unit=unit,
                        source=line,
                        row=n,
                        page=section["start"],
                        scope="series",
                        qualifier="до",
                        use_as_exact_model_value=False,
                    )
                )
    section["technical"] = lines
    section["limits"] = provenance
    return limits


def _marking(add, meta: dict, model: str, article: str, power: str) -> None:
    """Условия схемы CDM действительны только при проверенном изображении легенды."""
    require(
        meta.get("legend_checked") and article.startswith(model), "Не подтверждена маркировка CDM"
    )
    suffix = article[len(model) :]
    require(re.fullmatch(r"[FY]SWP[CR]", suffix), f"Неизвестный суффикс CDM {article}")
    if suffix[0] == "Y":
        require(re.fullmatch("CDM(?:1|3|5|10)-.+", model), "Овальный фланец вне области")
        require(
            not re.fullmatch(
                r"CDM(?:1-(?:2[7-9]|3\d|40)|3-(?:2[1-9]|3[01])|5-(?:2[1-9]|3[0-3])|10-(?:1[5-9]|2[0-2]))",
                model,
            ),
            "Овальный фланец недоступен",
        )
    add("Тип присоединения", "фланцевое")
    add("Тип фланца", "круглый" if suffix[0] == "F" else "овальный")
    add("Частота питающей сети", "50", "Гц")
    add("Количество фаз", "3")
    kw = Decimal(power)
    if kw <= 3:
        add("Напряжение питания", "3 × 220/380 В Δ/Y")
    elif kw >= 4:
        add("Напряжение питания", "3 × 380 В")
    if re.match(
        "CDM(?:65|85)-", model
    ) and "CDM65, CDM85 в стандарте имеют фланцы PN16" in " ".join(meta["technical"]):
        add("Номинальное давление фланцев", "16")


def _technical_facts(add, meta: dict, family: str, version: str, power: str) -> None:
    for text in meta["technical"]:
        t = text.rstrip(";.")
        if found := re.fullmatch(r"Частота вращения: (\d+) об/мин", t):
            add("Частота вращения", found[1], "об/мин")
        elif found := re.fullmatch(r"Степень защиты: (IP\d+)", t):
            add("Степень защиты", found[1])
        elif found := re.fullmatch(r"Класс энергоэффективности: (IE\d)", t):
            add("Класс энергоэффективности", found[1])
        elif found := re.fullmatch(
            r"Класс энергоэффективности: до ([0-9,]+)\s*кВт - (IE\d), от ([0-9,]+)\s*кВт - (IE\d)",
            t,
        ):
            if (kw := price_number(power)) is not None:
                if kw <= price_number(found[1]):
                    add("Класс энергоэффективности", found[2])
                elif kw >= price_number(found[3]):
                    add("Класс энергоэффективности", found[4])
        elif found := re.fullmatch(
            r"Температура рабочей среды: от ([+-]?\d+) до ([+-]?\d+) °С .+", t
        ):
            add("Температура рабочей среды", f"{found[1]}…{found[2]}", "°C")
        elif found := TEMP.search(t):
            if (
                t == "Температура рабочей среды: " + found[0]
                or family in ("TD", "SMM")
                and t.startswith("Температура рабочей среды: ")
                or version
                and t.lower().endswith(" - " + version.lower())
            ):
                add("Температура рабочей среды", f"{found[1]}…{found[2]}", "°C")
        elif found := re.fullmatch(r"входная/выходная камеры, основание, головная часть - (.+)", t):
            for part in ("камеры", "основания", "головки"):
                add("Материал " + part, found[1])
        elif found := re.fullmatch(
            r"(Тип двигателя|Тип охлаждения|Режим работы|Класс изоляции): (.+)", t
        ):
            add(found[1], found[2])
        elif found := re.fullmatch(r"Частота питающей сети: (\d+) Гц", t):
            add("Частота питающей сети", found[1], "Гц")
        elif found := re.fullmatch(
            r"Материалы насосов: корпус - ([^,]+), рабочее колесо - ([^,]+)", t
        ):
            add("Материал корпуса", found[1])
            add("Материал рабочего колеса", found[2])
    if family.endswith("(1ф.)") and "1x220В" in " ".join(meta["technical"]):
        add("Количество фаз", "1")
        add("Напряжение питания", "220", "В")


def _conditions(family: str, meta: dict, model: str, article: str) -> list[str]:
    conditions = []
    text = " ".join(meta["technical"])
    if family == "SDS" and "*" in model:
        thresholds = re.findall(r"от (\d+) шт включительно - (\d+)%", text)
        require(
            thresholds and "суммируется с действующей дилерской скидкой" in text,
            "Проверьте условия акции SDS",
        )
        conditions.append(
            "SDS со звёздочкой, "
            + ", ".join(f"от {qty} шт. — {pct}%" for qty, pct in thresholds)
            + ". Один уровень суммируется с подтверждённой дилерской скидкой. Требуется подтверждение."
        )
    if family == "QY" or family in ("ZWL", "ZW") and "F" in article:
        conditions.extend(t for t in meta["technical"] if "%" in t and "SS316" in t)
    if family == "CDM":
        conditions.extend(t for t in meta["technical"] if t.startswith("остальные элементы"))
        conditions.append(
            "Маркировка P — входная и выходная камеры и головная часть из чугуна HT200."
        )
        if re.match("CDM(?:65|85)-", model):
            conditions.extend(re.findall(r"Насосы CDM65, CDM85 в стандарте [^.]+", text))
    if family in ("TD", "TDE", "SM"):
        conditions.extend(
            t for t in meta["technical"] if "плита-основание" in t or "Минимальная партия" in t
        )
    if family == "Двигатели" and model:
        conditions.append("Доплаты по типоразмеру см. в разделе опций низковольтных двигателей.")
    return conditions


def _valve(sheet: Sheet, head: int) -> dict:
    result = {}
    for n in range(head - 1, max(0, head - 12), -1):
        value = sheet.value(n, 1)
        if value == "Технические данные:":
            break
        label, _, detail = value.partition(":")
        if detail:
            result[label] = (n, detail.strip(": ;."))
    return result


def describe(
    sheet: Sheet, n: int, layout: Layout, item: dict, meta: dict, version: str
) -> tuple[str, list[dict], dict, list[str]]:
    family = sheet.name.strip()
    series = "Принадлежности для насосов SJ" if family == "Принадлежности для насосов" else family
    model = item["model"]
    article = item["article"]
    power = item["power"]
    description = item["description"]
    params = {}
    evidence = {}
    heading = meta["title"]
    if (
        family == "CDM(F)E"
        and "однофазным" in heading
        and "3 x 380 В; фланцевое присоединение" in meta["technical"]
    ):
        heading = family + " " + meta["technical"][1]
    if family.startswith("WQ") and family != "WQ":
        heading += ", " + meta["technical"][1]
    parts = [heading]

    def add(name: str, value: str, unit: str | None = None) -> None:
        if value and value not in ("-", "---"):
            params[name] = dict(name=name, value=value, unit=unit)
            evidence[name] = source

    source = f"стр. {meta['start']}"
    if not (
        family == "Двигатели"
        and not model
        or family == "SP"
        and version.startswith("Насосная часть")
    ):
        _technical_facts(add, meta, family, version, power)
    profile(add, family, meta["technical"], item, version)
    source += " · маркировка"
    decode(add, family, article, power, meta)
    if family == "CDM":
        _marking(add, meta, model, article, power)
    source = f"{sheet.name}!{layout.head}"
    add("Серия", series)
    if version and version != heading:
        parts.append(version)
        add("Исполнение", version)
        if found := re.fullmatch(r"Максимальное\s*рабочее\s*давление\s*(\d+)\s*бар", version):
            add("Максимальное рабочее давление", found[1], "бар")
        if found := re.search(r"\bIP\d{2}\b", version):
            add("Степень защиты", found[0])
        if found := re.match(r"([13])\s*[xх×]\s*(\d+)(?:/\d+)?\s*В", version):
            add("Количество фаз", found[1])
            if "/" not in version:
                add("Напряжение питания", found[2], "В")
    source = f"{sheet.name}!{n}"
    if description:
        parts.append(description)
    if model:
        parts.append("Модель " + model)
        add("Модель", model.rstrip("*"))
    if article:
        parts.append("Артикул " + article)
        add("Артикул", article)
    if power and power != "-":
        label = layout.labels[layout.power]
        unit = "Вт" if "(Вт)" in label else "кВт" if "кВт" in label or family == "NM" else None
        name = "Мощность одного насоса" if "насоса" in label.lower() else "Мощность"
        if family == "Автоматика" and "двигателя" in label:
            name = "Мощность двигателя"
        if price_number(power) is not None:
            power = decimal_text(price_number(power))
            add(name, power, unit)
        else:
            name = "Мощность насосов" if family == "NPW" else "Мощность по режимам"
            add(name, power, unit)
        parts.append(f"{name} ({unit}) {power}" if unit else f"{name} {power}")
    for c, label in layout.labels.items():
        value = sheet.value(n, c)
        if not value or value == "-" or c in (layout.power, layout.price):
            continue
        if label in (
            "Диаметр",
            "Размер коллектора",
            "Способ управления",
            "Материал гидравлической части",
            "Подключение",
            "Система",
            "Вход",
            "Выход",
            "Типоразмер",
            "Трубное присоединение / размер гаек",
            "Старое обозначение",
            "Тип подключения",
            "Габариты мм LxBxH",
            "Диаметр двигателя",
        ):
            if label == "Размер коллектора" and c != layout.price + 2:
                continue
            add(label.replace("Полю-сы", "Количество полюсов"), value)
        elif label in ("Кол-во полюсов", "Полю-сы"):
            add("Количество полюсов", value)
        elif label == "DN":
            add("Условный проход", value, "мм")
        elif label in ("Ток, А", "Ток, A"):
            add("Ток", value, "А")
        elif label == "Номинал. выходн. ток, А":
            add("Номинальный выходной ток", value, "А")
        elif label == "Ток вход/выход, А":
            add("Ток вход/выход", value, "А")
        elif label == "Момент двигателя (Н/м)":
            add("Момент двигателя", value, "Н/м")
        elif label.startswith("Артикул контроллера"):
            add("Артикул контроллера", value)
        elif label.startswith("Модель насоса SJ"):
            add("Применяемость", value)
        elif label == "Напорный патрубок,мм":
            add("Напорный патрубок", value, "мм")
        elif label == "Сечение кабеля, мм2":
            add("Сечение кабеля", value, "мм²")
        elif label == "Общий объём бака, л":
            add("Общий объём бака", value, "л")
        elif label.startswith(("Питающее напряж", "Питание (В)")):
            add("Напряжение питания", value + " В")
        elif label == "Частота вращения (об/мин)":
            add("Частота вращения", value, "об/мин")
        elif label in ("🔺", "Y"):
            measure = sheet.value(layout.head - 1, c)
            if measure in ("Ток (А)", "Напряжение (В)"):
                add(
                    measure.split()[0]
                    + (
                        " при соединении звездой"
                        if label == "Y"
                        else " при соединении треугольником"
                    ),
                    value,
                    measure[-2],
                )
        elif label == "КПД" and price_number(value):
            add("КПД", decimal_text(price_number(value).quantize(Decimal("0.1"))), "%")
    if family == "Запорная арматура Aikon":
        specs = _valve(sheet, layout.head)
        for label, (row_index, line) in specs.items():
            source = f"{sheet.name}!{row_index}"
            if label == "Макс. рабочее давление" and (pressure := re.fullmatch(r"(\d+) бар", line)):
                add("Максимальное рабочее давление", pressure[1], "бар")
            if label == "Рабочая температура" and (temp := TEMP.search(line.replace("до", "…"))):
                add("Температура рабочей среды", f"{temp[1]}…{temp[2]}", "°C")
            if label == "Материалы":
                for role, material in re.findall(
                    r"(корпус|диск|стержень|фланцы|шар|задвижка|пружина|втулка)\s*[-–]\s*([^,;]+)",
                    line,
                ):
                    target = {
                        "корпус": "корпуса",
                        "диск": "диска",
                        "стержень": "стержня",
                        "фланцы": "фланца",
                        "шар": "шара",
                        "задвижка": "задвижки",
                        "пружина": "пружины",
                        "втулка": "втулки",
                    }
                    add("Материал " + target[role], material)
    source = f"{sheet.name}!{n}"
    if found := re.search(r"\bDN\s?(\d+)\b", description):
        add("Условный проход", found[1], "мм")
    conditions = _conditions(family, meta, model, article)
    if family == "CDM(F)E" and heading != meta["title"]:
        conditions.append(
            "В содержании указано однофазное исполнение. В таблице и на схеме указано 3 × 380 В."
        )
    if "printed_version" in item:
        conditions.append("В шапке указано AC, по артикулу и схеме маркировки — EF.")
    if family in ("PBS", "PBS CHLFT", "PFFS", "TDE", "TD"):
        conditions.extend(
            t
            for t in meta["technical"]
            if t.startswith(("Максимальное рабочее давление:", "Температура рабочей среды:"))
            and ("по запросу" in t or "кратко" in t or "короткого периода" in t)
        )
    if family == "Автоматика" and description.startswith("Поплавковый датчик"):
        conditions.extend(
            row[1]
            for row in sheet.rows.values()
            if row.get(1, "").startswith("Примечание: для увеличения длины кабеля")
        )
    if family == "Автоматика" and version == "PD ES IP65":
        conditions.extend(
            t
            for t in meta["technical"]
            if t.startswith("С преобразователями частоты серии PD ES IP65")
        )
    if family in ("SM", "PBS CHLFT", "CDM(F)E", "PD X", "ЩУН"):
        conditions.extend(
            t
            for t in meta["technical"]
            if t.startswith(
                (
                    "ВАЖНО: мембранный бак",
                    "Датчики давления",
                    "Кабельная продукция",
                    "При добавлении опций, шкаф",
                    "6. Просим обратить внимание",
                )
            )
        )
    if family == "CDMF" and re.match("CDMF(?:65|85)-", model):
        conditions.extend(
            re.findall("Насосы CDMF65, CDMF85 в стандарте [^.]+", " ".join(meta["technical"]))
        )
    if family == "ЩУН":
        conditions.append("Опции по исполнению шкафа оплачиваются отдельно, см. таблицы опций ЩУН.")
    if (
        family == "SP"
        and not version.startswith("Насосная часть")
        and any("звёздочкой* - прямой привод" in t for t in meta["technical"])
    ):
        add("Тип привода", "прямой" if "*" in model else "ременная передача")
    if family == "TD" and "PN10" in version:
        conditions.extend(t for t in meta["technical"] if "давление PN10" in t)
    if family == "SDS" and re.match(r"SDS M?F", model):
        conditions.extend(t for t in meta["technical"] if "поплавкового выключателя" in t)
    if family.startswith("WQ") or family == "SHP":
        conditions.extend(t for t in meta["technical"] if t.startswith("*Примечание"))
    if family == "Запорная арматура Aikon" and "затвор " in description:
        if found := re.search(r"DN(\d+)", description):
            for t in meta["technical"]:
                if match := re.search(
                    r"На затворах с (ручным приводом|электроприводом), начиная с DN(\d+) устанавливается редуктор",
                    t,
                ):
                    if match[1][:5] in version and int(found[1]) >= int(match[2]):
                        add("Редуктор", "есть")
                        conditions.append(t)
    if family == "Запорная арматура Aikon" and "*" in version:
        conditions.extend(
            row[1] for row in sheet.rows.values() if row.get(1, "").startswith("* На задвиж")
        )
    return ", ".join(parts), list(params.values()), evidence, conditions
