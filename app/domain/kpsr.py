# app/domain/kpsr.py
"""Заводские обозначения КПСР, КССР и семейств регуляторов РА."""

import re
from collections import defaultdict
from decimal import Decimal

from app.domain.characteristics import decimal_text, dictionary

MATERIAL = {
    "СЧ": "Серый чугун",
    "СТ": "Сталь",
    "НЖ": "Нержавеющая сталь",
    "ВЧ": "Высокопрочный чугун",
}
# Таблицы изготовителя, в том числе строка 1.1101 в приложении о времени закрытия.
# https://kpsr.by/wp-content/uploads/teh-doc/Rukovodstvo-po-ekspluatacii-KPSR-100.pdf
REGADA = {
    code: model
    for model, codes in {
        "ST mini": "1.1100 1.1101 1.1109 1.1114",
        "ST 0": "1.1200 1.1212 1.1213",
        "ST 0.1": "1.1300 1.1304 1.1309",
        "ST 1": "1.1400 1.1404 1.1409",
        "ST 2": "1.1500 1.1506 1.1509",
    }.items()
    for code in codes.split()
}
PNEUMATIC = {
    f"2.9{i}{end}": (f"МИМ {model}", option)
    for i, model in enumerate((350, 560, 900), 1)
    for end, option in (("00", "Без ручного дублёра"), ("10", "С ручным дублёром"))
}
MAKER = "Производитель привода"
MODEL = "Модель привода"
STAMP = "Исходная маркировка"
KV = "Пропускная способность Kv"
TEMP = "Температурное исполнение"
LIMIT = "Температурное ограничение привода"
UNITS = {
    TEMP: "°C",
    LIMIT: "°C",
    KV: "м³/ч",
    "Рабочее давление": "МПа",
    "Перекрываемый перепад давления": "бар",
    "Время закрытия": "с",
    "Напряжение питания": "В",
    "Усилие привода": "Н",
}
NUMBER = r"\d{1,8}(?:[.,]\d{1,6})?"
VALVE = rf"(?P<dn>\d{{1,6}})-(?P<kv>[ХX]{{2}}|{NUMBER})-(?P<drive>0|[12]\.\d{{4}})-"
END = rf"(?P<material>СЧ|СТ|НЖ|ВЧ)-(?P<p>{NUMBER})-"
CLIMATE = r"(?P<temp>\d{2,3})-(?P<climate>[А-ЯЁ]+\d*(?:[.,]\d+)?)"
PATTERNS = {
    "КПСР": re.compile(
        r"КПСР\s+(?P<model>\d\.\d{2})-" + VALVE + END + r"(?P<connection>\d+)-" + CLIMATE, re.I
    ),
    "КССР": re.compile(r"КССР\s+" + VALVE + END + CLIMATE, re.I),
    "РА": re.compile(
        r"РА-(?P<type>\(АВРМ\)|[АВРМ])\s+(?P<dn>\d{1,6})-(?P<kv>[ХX]{2}|"
        + NUMBER
        + r")-(?P<setting>\(0-4\)|[0-4])-"
        + END
        + CLIMATE,
        re.I,
    ),
}


def characteristic(name, value):
    fact, problem = dictionary().fact(name, str(value), UNITS.get(name))
    if problem:
        raise ValueError(f"{name}: {problem}")
    return fact


def marking(family, stamp):
    """Отделяет незаданные опции от конкретных чисел и кодов."""
    match = PATTERNS[family].fullmatch(stamp.upper())
    if not match:
        if family == "КССР" and stamp == "Катрабел":
            return {}, {}
        raise ValueError("Неизвестная структура маркировки")
    parts = match.groupdict()
    pressure = Decimal(parts["p"].replace(",", "."))
    facts = {
        "Материал корпуса": MATERIAL[parts["material"]],
        "Условный проход": parts["dn"],
        "Номинальное давление": decimal_text(pressure * 10),
        TEMP: parts["temp"],
        "Климатическое исполнение": parts["climate"],
    }
    if not re.fullmatch("[ХX]{2}", parts["kv"]):
        facts[KV] = decimal_text(Decimal(parts["kv"].replace(",", ".")))
    if "drive" in parts:
        facts["Код привода"] = parts["drive"]
    if "model" in parts:
        facts["Модельное исполнение"] = parts["model"]
        facts["Код присоединения"] = parts["connection"]
        if parts["connection"] == "1":
            facts["Тип присоединения"] = "Фланцевое"
    return parts, facts


def regulator_options(dn, material):
    ranges = ["0,04–0,16 (жёлтая)", "0,1–0,4 (красная)", "0,3–0,7 (синяя)", "0,6–1,2 (чёрная)"]
    if dn <= 50 and material in ("СЧ", "ВЧ"):
        ranges.insert(0, "0,01–0,1 (серая)")
    return {
        "Тип изделия": "Регулятор",
        "Вид": "Регулятор давления прямого действия",
        "Возможные типы регулятора": "РА-М — перепада давления, РА-А — после себя, РА-В — до себя, РА-Р — перепускной",
        "Возможные диапазоны настройки": "МПа, пружина — " + ", ".join(ranges),
        "Комплектация": "Монтажный комплект включён",
    }


def valve_facts(data, errors):
    family = data["C"]
    parts, facts = marking(family, data["L"])
    material, *temperature = data["H"].split()
    dn = data["E"]
    facts.update(
        {
            "Бренд": "КПСР",
            "Серия": data["D"],
            "Условный проход": dn,
            "Материал корпуса": MATERIAL[material],
            STAMP: data["L"],
        }
    )
    if not parts:
        errors.append("Вместо заводской маркировки указан изготовитель привода")
    for field, actual, label in (
        ("dn", dn, "DN"),
        ("material", material, "материал"),
        ("drive", data["F"], "привод"),
    ):
        if field in parts and parts[field] != actual:
            errors.append(f"Маркировка расходится с колонками: {label}")
    if temperature and temperature[0] != facts.get(TEMP):
        errors.append("Расхождение температурных исполнений")
    if material == "СТ" and (data["B"] == "Энергетика" or family == "РА"):
        facts["Марка стали"] = "Сталь 20"
    if family == "РА":
        facts.update(regulator_options(int(dn), material))
        facts["Назначение"] = "Регулирование давления"
    else:
        facts["Тип изделия"] = "Клапан"
        facts["Код привода"] = data["F"]
        facts["Назначение"] = {
            "ТВВ": "Тепловодоснабжение",
            "КССР": "Смешение потоков",
        }.get(data["B"], "Энергетика" if data["B"].startswith("Энергетика") else data["B"])
        if family == "КССР":
            if data["G"] != "смесительный":
                raise ValueError("Требуется проверка назначения трёхходового клапана")
            facts.update({"Вид": "Клапан трёхходовой смесительный", "Тип клапана": "Смесительный"})
            if material == "СТ":
                errors.append("В маркировке и H сталь, в общем заголовке КССР чугун")
        else:
            gate, design = data["G"], data["I"]
            if not parts["model"].startswith(gate[0] + ".") or not parts["model"].endswith(design):
                errors.append("Расхождение кодов исполнения и маркировки")
            facts.update(
                {
                    "Код запорности": gate,
                    "Код разгрузки": design,
                    "Вид": {
                        "1": "Клапан запорно-регулирующий",
                        "1F": "Клапан запорно-регулирующий",
                        "2": "Клапан регулирующий",
                    }[gate],
                }
            )
            if design in ("1", "7"):
                facts["Конструкция"] = "Неразгруженная" if design == "1" else "Разгруженная"
            if data["B"] == "ТВВ" and gate in ("1", "2"):
                facts["Класс герметичности"] = "А/VI" if gate == "1" else "IV"
            if gate == "1F":
                facts["Примечание по применению"] = (
                    "Особое исполнение 1F, скорость требует подтверждения"
                )
    if parts:
        facts["Рабочее давление"] = parts["p"].replace(",", ".")
    return facts, parts


def drive_facts(data, parts, details, all_drives, errors):
    """Сначала код и контекст изделия, затем согласованные свойства конкретной модели."""
    code = data["F"]
    if data["C"] == "РА":
        return {}, "standard"
    if code == "0":
        return {
            "Исполнение под привод": "Под привод",
            "Примечание по применению": "Стандартное присоединение под привод, иное по согласованию",
        }, "standard"
    if code in PNEUMATIC:
        model, manual = PNEUMATIC[code]
        return {"Тип привода": "Пневматический", MODEL: model, "Ручной дублёр": manual}, "standard"
    if not code.startswith("1.") or (parts and code != parts["drive"]):
        return {}, None
    result = {"Тип привода": "Электрический"}
    if (
        code in REGADA
        and parts
        and data["B"] in ("ТВВ", "КССР", "Энергетика", "Энергетика СЧ", "Энергетика НЖ")
    ):
        result.update({MAKER: "REGADA", MODEL: REGADA[code]})
    candidates = [d for d in details if d.get("code") == code]

    # Скрытые дубли ПЭК используют ссылки REGADA. Не переносим их усилие или сигналы.
    def compatible(d):
        spec = d["fields"]
        return all(not result.get(k) or spec.get(k) == result[k] for k in (MAKER, MODEL))

    primary = [d for d in candidates if compatible(d)]
    if len(primary) != len(candidates):
        errors.append("Альтернативная строка матрицы отклонена по модели привода")
    if not primary:
        same = [d for d in all_drives if compatible(d)]
        if len({(d["fields"].get(MAKER), d["fields"].get(MODEL)) for d in same}) == 1:
            primary = same
    values = defaultdict(set)
    for d in primary:
        for name, value in {**d["fields"], **d.get("related", {})}.items():
            values[name].add(value)
    for name, options in values.items():
        if len(options) == 1:
            result[name] = next(iter(options))
        else:
            errors.append("Матрицы расходятся: " + name)
    if result.get(MAKER) == "DAV" and (
        data["B"] == "Энергетика НЖ"
        or (data["B"] == "Энергетика" and result.get(MODEL) in ("DAV-1500", "DAV-2500"))
    ):
        result[LIMIT] = "150"
        if int(parts["temp"]) > 150:
            errors.append("Привод ограничен +150 °C при более высокой температуре клапана")
    if not result.get(MAKER) or not result.get(MODEL):
        return result, None
    return result, "regada" if result[MAKER] == "REGADA" else "standard"
