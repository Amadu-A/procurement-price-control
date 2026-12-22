# app/domain/santech_facts.py
"""Собственные обозначения и назначение полей поставщика Сантехкомплект."""

import re
from decimal import Decimal

from app.domain.catalog_characteristics import triplet
from app.domain.catalog_enrichment import tag, validate_catalog_row
from app.domain.catalog_instruments import FRACTION, NUMBER, explains_proposal, instrument_facts
from app.domain.characteristics import dictionary, key
from app.domain.santech_evidence import explicit, incompatible
from app.domain.specification_grounding import valid_shape
from app.domain.terms import area_for

SUPPLIER_VALIDATION_VERSION = 11
SUPPLIER_PROMPT_VERSION = 2

# Обособленная ревизия для адресного переразбора. Общий кеш и спецификации не меняются.
_NOMINAL = re.compile(
    rf"(?<![\w-])(Ду|DN|PN|Ру)\s*[:=]?\s*({NUMBER})(?:\s*(мм|МПа|MPa|бар|bar|кгс/см[²2]))?"
    r"(?![\w/]|[.,]\d|\s*(?:[/×хx–—-]\s*\d|кгс/см|кПа|МПа|MPa|бар|bar|мм))",
    re.I,
)
_LENGTH = re.compile(
    rf"(?<!\w)(длина|диаметр|наружный диаметр)\s*[:=]?\s*({NUMBER})\s*(мм|см|м)\b(?!\s*/)",
    re.I,
)
_POWER = re.compile(rf"(?<![\w.,/+×х-])({NUMBER})\s*(кВт|Вт)\b(?!\s*/)", re.I)
_PIPE_THREAD = re.compile(
    rf'(?<![\w/.-])(G\s*{FRACTION})["″]?(?![\w/"″]|[.,]\d|\s*[/×хx-]\s*[GMМ\d])', re.I
)
_PLUMBING = re.compile(
    r"^\s*(кран|клапан|фитинг|штуцер|вентиль|муфта|переходник|ниппель|тройник|угольник|"
    r"футорка|фильтр|насос|задвижка|трубка|труба|вставка ремонтная)\b",
    re.I,
)
_PIPE_WALL = re.compile(
    rf'\bДн\s*({NUMBER})\s*[xх×]\s*({NUMBER})(?:\s*мм)?(?![\w/"″]|[.,]\d|\s+\d+/|\s+(?:м|см)\b)',
    re.I,
)
_FITTING = re.compile(
    rf'\bДн\s*({NUMBER})\s*[xх×]\s*({FRACTION})\s*["″]\s*([ВН]Р)\b',
    re.I,
)
_SUPPLY = re.compile(
    r"(?<![\w.,/])([13])\s*[хx×]\s*(\d{2,3})\s*[ВV]\s*/\s*(\d{2,3})\s*(?:Гц|Hz)\b", re.I
)
_ROTOR = re.compile(r"\bс\s+(мокрым|сухим)\s+ротором\b", re.I)
_PART = re.compile(r"\s+(?:для|под)\s+(?:сч[её]тчик|манометр|термометр|насос|клапан)\w*\b", re.I)
_REFINED = {
    "Длина погружной части": {"Длина"},
    "Диаметр корпуса": {"Диаметр"},
    "Резьба присоединения": {"Резьба"},
    "Тип присоединения": {"Исполнение"},
    "Расположение штуцера": {"Исполнение"},
    "Модель": {"Марка", "Техническое обозначение"},
    "Нижний предел измерения давления": {"Диапазон измерения", "Диапазон измерения давления"},
    "Нижний предел измерения температуры": {"Диапазон измерения", "Диапазон измерения температуры"},
}


def _plumbing_values(head: str) -> list[tuple]:
    """Дн в размерах трубы и фитинга не заменяет отдельно указанный DN."""
    kind = _PLUMBING.match(head)
    if not kind:
        return []
    product = key(kind[1])
    fields = [("Тип изделия", kind[1].capitalize(), None, kind[1])]
    if product in {"кран", "клапан", "задвижка"}:
        # Перед Ду расположен самостоятельный буквенно-цифровой индекс арматуры.
        codes = re.findall(r"(?<![\w.-])([A-Z]\d{2,5}[A-Z]?)(?=\s+(?:Ду|DN)\s*\d)", head)
        if (
            len(codes) == 1
            and codes[0][0] not in "GMPT"
            and not re.search(
                r"\b(?:класс|исполнение|тип|размер|привод|ГОСТ|ISO|DIN)\s+" + codes[0], head, re.I
            )
        ):
            fields.append(("Модель", codes[0], None, codes[0]))
    if product in {"трубка", "труба", "муфта", "фитинг", "тройник", "угольник"}:
        if m := re.search(r"\b(вспененный каучук|PP-MD|ПЭ)\b", head, re.I):
            fields.append(("Материал", m[1], None, m[1]))
    if product == "труба" and (m := _PIPE_WALL.search(head)):
        # У полиэтиленовой и полипропиленовой трубы размеры Дн × стенка заданы в мм.
        if (
            re.search(r"\b(?:PP|ПП|ПЭ|полиэтилен\w*|полипропилен\w*)\b", head, re.I)
            and Decimal(m[1].replace(",", ".")) > Decimal(m[2].replace(",", ".")) * 2
        ):
            fields.append(("Наружный диаметр", m[1], "мм", m[0]))
            fields.append(("Толщина стенки трубы", m[2], "мм", m[0]))
    elif product in {"муфта", "фитинг", "тройник", "угольник", "переходник"} and (
        m := _FITTING.search(head)
    ):
        side = "Внутренняя резьба" if key(m[3]) == "вр" else "Внешняя резьба"
        fields.append(("Наружный диаметр", m[1], "мм", m[0]))
        fields.append((side, m[2], "дюйм", m[0]))
    return fields


def _motor_values(name: str) -> list[tuple]:
    """Трёхфазное питание и ротор самого насоса отделены от сведений о комплектующих."""
    head = re.split(
        r"[;]|\s+(?:для|под|без|в комплекте|с(?!\s+(?:мокрым|сухим)\s+ротором))\s+",
        name,
        maxsplit=1,
        flags=re.I,
    )[0]
    fields = []
    if m := _ROTOR.search(head):
        fields.append(("Тип ротора", "мокрый" if key(m[1]) == "мокрым" else "сухой", None, m[0]))
    if len(matches := list(_SUPPLY.finditer(head))) == 1:
        m = matches[0]
        fields.extend(
            [
                ("Количество фаз", m[1], "шт", m[0]),
                ("Напряжение", m[2], "В", m[0]),
                ("Частота", m[3], "Гц", m[0]),
            ]
        )
    if len(power := list(_POWER.finditer(head))) == 1:
        m = power[0]
        if not re.search(r"(?:\d\s*[/×хx…–—-]|\b(?:до|от))\s*$", head[: m.start()], re.I):
            fields.append(("Мощность", m[1], "кВт" if key(m[2]) == "квт" else "Вт", m[0]))
    return fields


def _named_values(name: str) -> list[dict]:
    """Сохраняет единицу после PN и подписанные величины, исключая элементы комплекта."""
    head = re.split(r"[;]|\s+(?:для|под|без|с|со|в комплекте)\s+", name, maxsplit=1, flags=re.I)[0]
    matches = _plumbing_values(head)
    for m in _NOMINAL.finditer(head):
        symbol = key(m[3] or "")
        unit = {"мпа": "МПа", "mpa": "МПа", "bar": "бар"}.get(symbol, symbol)
        if key(m[1]) in {"dn", "ду"} and unit not in {"", "мм"}:
            continue
        if key(m[1]) in {"pn", "ру"} and unit not in {"", "бар", "МПа", "кгс/см²", "кгс/см2"}:
            continue
        matches.append((m[1], m[2], unit, m[0].strip()))
    for m in _LENGTH.finditer(head):
        if not re.search(
            r"\b(?:внутренний|внешний|условный|номинальный|монтажная|рабочая|общая)\s+$",
            head[: m.start()],
            re.I,
        ):
            matches.append((m[1].capitalize(), m[2], key(m[3]), m[0]))
    if re.match(r"\s*(?:насос|электродвигатель|двигатель)\b", head, re.I):
        matches.extend(_motor_values(name))
    if _PLUMBING.search(head) and len(threads := list(_PIPE_THREAD.finditer(head))) == 1:
        m = threads[0]
        matches.append(("Резьба", m[1], None, m[0]))
    result = []
    for label, value, unit, evidence in matches:
        fact, issue = dictionary().fact(label, value, unit)
        if not issue:
            result.append(dict(**fact, original_name=label, evidence=evidence, origin="rule"))
    return result


def _refines(precise: dict, previous: dict) -> bool:
    """Заменяет общее значение только для того же фрагмента, сохраняя независимые факты."""
    name = precise["name"]
    if (
        name == "Модель"
        and previous["name"] == name
        and precise["value"] in previous["value"]
        and len(previous["value"]) > len(precise["value"])
    ):
        return False
    if previous["name"] != name and previous["name"] not in _REFINED.get(name, ()):
        return False
    before, after = previous["evidence"], precise["evidence"]
    if name == "Тип изделия" and len(previous["value"]) > len(precise["value"]):
        return False
    return before in after or after in before


def _partial_nominal(title: str, fact: dict) -> str | None:
    """Два номинала в одной записи не подтверждают выбранный парсером первый вариант."""
    if fact["name"] not in {"Номинальное давление", "Условный проход"}:
        return None
    pattern = rf"(?<!\w){re.escape(fact['evidence'])}\s*[/×хx–—-]\s*{NUMBER}"
    if m := re.search(pattern, title, re.I):
        return m[0]
    return None


def _other_product(title: str, fact: dict, facts: list[dict]) -> bool:
    """Вставка Ду20 для счётчика Ду15 имеет один собственный номинал."""
    if fact["name"] not in {"Условный проход", "Номинальное давление"} or not (
        part := _PART.search(title)
    ):
        return False
    own = title[: part.start()]
    return (
        fact["evidence"] not in own
        and fact["evidence"] in title[part.end() :]
        and any(f["name"] == fact["name"] and f["evidence"] in own for f in facts)
    )


def _shade(title: str, fact: dict) -> dict:
    """Удерживает уточняющую часть цвета из той же непрерывной цитаты."""
    if fact["name"] == "Цвет" and (
        m := re.search(r"\b(светло|т[её]мно)-" + re.escape(fact["evidence"]) + r"\b", title, re.I)
    ):
        return dict(fact, value=key(m[1]) + "-" + fact["value"], evidence=m[0])
    return fact


# Проверенные существительные из первых слов собственных названий. Технические коды,
# общие слова «комплект», «группа» и названия совместимых изделий не используются.
_NOUNS = frozenset(
    """адаптер анемостат арматура аэратор бак бачок бобышка бойлер болт бочонок бурт ванна вантуз
вентилятор водонагреватель водорозетка воздуховод воздухоотводчик воронка вставка втулка
гайка гарнитур герметик гидрант гидроаккумулятор гильза гофра грязевик датчик дверь
держатель диафрагма диск дождеприемник дозатор душ дюбель евроконус емкость ершик заглушка
задвижка затвор зеркало излив инсталляция кабель каркас картридж клапан клещи ключ кнопка
колено коллектор колонка кольцо компенсатор конвектор контргайка котел котёл кран
кран-букса крест крестовина кронштейн крючок лейка лента лист лоток люк люк-дверца манжет
манжета манометр мат маховик мембрана мойка муфта мыльница нагреватель насос ниппель нить
ножи ножницы оболочка огнетушитель ограждение опора ороситель отвертка отвод панель
патрубок переход переходник планка пластина плашка площадка подвес подводка поддон
подставка полка полоса полотенцесушитель преобразователь пресс-клещи прокладка пульт пушка
пьедестал радиатор распределитель расходомер ревизия регулятор редуктор резьба решетка
решётка рукав рулон сгон седелка сиденье сифон скоба слив-перелив смеситель соединитель
стакан стенка столешница счетчик счётчик телеинспекция теплосчетчик теплосчётчик
термоманометр термометр терморегулятор термостат трап тройник трос труба трубка трубогиб
труборез тумба турбодефлектор угол угольник удлинитель умывальник унитаз унитаз-компакт
фиксатор фильтр фланец футорка хомут цилиндр чаша шайба швеллер шина шкаф шкаф-колонна
шкаф-пенал шланг шпилька штуцер шуруп экран электропривод ёмкость""".split()
)


def _literal_type(title: str) -> str | None:
    if detail := re.match(
        r"(?:узел (?:ввода|подачи|управления)|группа (?:безопасности|коллекторная)|"
        r"комплект (?:уплотнения|арматуры)|элемент (?:нагревательный|термостатический)|"
        r"установка насосная|корпус фильтра|привод термоэлектрический|выключатель концевой|"
        r"детали присоединительные|соединение|станция насосная|элемент концевой)\b",
        title,
        re.I,
    ):
        return detail[0]
    match = re.match(r"^\s*([А-Яа-яЁё-]+)(?=\s|$|[,;(])", title)
    if not match or match[1].casefold() not in _NOUNS:
        return None
    if detail := re.match(r"(?:шина фиксирующая|ключ Т-образный)\b", title, re.I):
        return detail[0]
    return match[1]


def _unproven_designation(row: dict, fact: dict) -> bool:
    """Самостоятельный артикул остаётся в поле поиска, без дублирования его в модели."""
    label = fact["name"]
    if label not in {"Модель", "Техническое обозначение", "Марка"}:
        return False
    title, value = row["name"], fact["value"]
    if re.match(r"(?:Kvs\s*=|Тмакс\s*=|из труб по ГОСТ|Рп\s*\d+[-–]\d+)", value, re.I):
        return True
    if label == "Техническое обозначение" and re.search(
        r"\d\s*(?:[х×x]\s*\d+)?\s*мм\b|^IP\d{2}$", value, re.I
    ):
        return True
    if (
        label == "Модель"
        and re.fullmatch(r"F\d{2}", value)
        and re.match(r"редуктор\b", title, re.I)
    ):
        return True
    article = row.get("article")
    if not article or key(article) != key(value):
        return False
    # В прайсе артикул дописывается в конец имени. Вне этого хвоста ищем
    # повтор обозначения или явную подпись, а не угадываем роль по виду кода.
    suffix = re.search(rf"(?<!\w){re.escape(article)}\s*[.,;]?\s*$", title, re.I)
    if not suffix:
        return not re.search(rf"(?<!\w){re.escape(article)}(?!\w)", title, re.I)
    prefix = title[: suffix.start()]
    return not (
        re.search(r"(?:модель|обозначение|марка)\s*[:=]?\s*$", prefix, re.I)
        or re.search(rf"(?<![\w./-]){re.escape(article)}(?![\w./-])", prefix, re.I)
    )


_MODEL_COMPONENT = re.compile(
    r"(?<![\w./-])(?:[A-ZА-ЯЁ]{2,9}(?:\s+[A-Z]{1,3})?|[A-Z][a-z]+(?:[A-Z][a-z]+)*)"
    r"(?:-|\s+)\d{1,4}(?:\.\d{1,3})?(?:\([А-ЯA-Z]\))?(?![\w./+×х-])"
)


def _own_model(row: dict) -> dict | None:
    """Самостоятельный буквенно-цифровой индекс оборудования перед брендом или параметрами."""
    title = row["name"]
    if not re.match(
        r"(?:пульт|насос|радиатор|кот[её]л|терморегулятор|бойлер|муфта|конвектор)\b",
        title,
        re.I,
    ):
        return None
    matches = []
    for token in _MODEL_COMPONENT.finditer(title):
        name = token[0]
        if re.search(r"\b(?:RAL|DN|PN|Ду|Ру|ISO|IP|DIN|ГОСТ|ТУ|Дн|ДН)\b", name, re.I):
            continue
        if key(name) == key(row.get("article") or "") or re.search(
            r"\b(?:для|к|под|аналог|серия|тип|в комплекте|совместим\w* с)\s+(?:\w+\s+)?$",
            title[: token.start()],
            re.I,
        ):
            continue
        if not re.match(
            r"\s+(?:\d+\s*(?:секц|теплообменник|[+])|\d+[хx]\d+В)", title[token.end() :], re.I
        ) and not (
            row.get("brand")
            and title[token.end() :].strip().casefold().startswith(row["brand"].casefold())
        ):
            continue
        matches.append(name)
    if len(matches) != 1:
        return None
    fact, issue = dictionary().fact("Модель", matches[0])
    return None if issue else dict(fact, evidence=matches[0], origin="rule")


def _foreign_fragment(row: dict, fact: dict) -> bool:
    """Не используем материал компонента, обозначение совместимого узла или неполную резьбу."""
    name, v = fact["name"], fact["value"]
    title = row["name"]
    unit = key(fact.get("unit") or "")
    if incompatible(row, fact):
        return True
    if name == "Напряжение" and unit not in {"в", "кв", "v", "kv"}:
        return True
    if name == "Напряжение" and re.search(r"\b\d+\s+в\s+1\b", title, re.I):
        return True
    if "сенсорного датчика" in name.lower() and not re.search(r"сенсор|датчик", title, re.I):
        return True
    if name == "Мощность насоса" and not re.search(r"\bнасос", title, re.I):
        return True
    if (
        ("внутренн" in name.lower() and any(k in name.lower() for k in ("длин", "ширин", "высот")))
        or "упаковки" in name.lower()
    ) and not re.search(r"\b(?:внутр\w*|упаковк\w*)\b", fact["evidence"], re.I):
        return True
    if name in {"Марка", "Модель", "Техническое обозначение"}:
        if not re.search(r"(?<![\w./-])" + re.escape(v) + r"(?![\w./-])", title, re.I):
            return True
        pos = title.casefold().find(v.casefold())
        if pos < 0:
            return True
        prefix = title[:pos]
        tail = title[pos + len(v) :]
        if re.search(
            r"\bдля\s+(?:\w+\s+){0,2}(?:задвижки|электропривода|насоса|клапана|двигателя)\s+[^,;]*$",
            prefix,
            re.I,
        ):
            return True
        if re.search(r"(?:[a-zа-я]{2,}\s+\d+\s+|[a-zа-я]{2,}\s+)$", prefix, re.I) and re.match(
            r"\d+/", v
        ):
            return True
        if re.match(
            r"\s+(?:[a-zа-я]\d+|\d{2,4}-\d+[,.]\d+|[-.]\d+)(?!\w)", tail, re.I
        ) and not re.search(r"модель\s+$", prefix, re.I):
            return True
        if re.search(r"\b(?:картриджем|фильтром|для двигателя|насосом)\s+$", prefix, re.I):
            return True
        if re.search(r"\b(?:маркировка|вал|шпонка|упаковка|кабель)\b", v, re.I):
            return True
        if re.search(
            r"\s+(?:ВР|НР|ISO|DIN|ГОСТ)\b|\(\d+(?:[,.]\d+)?\s*(?:м|мм)\)|\s+\d+\+\d+", v, re.I
        ):
            return True
        if re.search(r"\bэлектрокорунд\s+марка\s+" + re.escape(v) + r"\b", title, re.I):
            return True
        article = row.get("article") or ""
        if (
            row.get("brand")
            and article
            and re.search(
                r"\b"
                + re.escape(row["brand"])
                + r"\s+"
                + re.escape(v)
                + r"\s+"
                + re.escape(article)
                + r"\s*$",
                title,
                re.I,
            )
        ):
            return True
    if name in ("Условный проход", "Номинальное давление"):
        if re.match(r"комплект креп[её]жных деталей\b", title, re.I):
            return True
        if re.search(
            r"\bдля\s+(?:\w+\s+)?(?:крана|задвижки|электропривода|насоса|клапана)\b.*?"
            + re.escape(fact["evidence"]),
            title,
            re.I,
        ):
            return True
    if name == "Марка стали" and re.search(
        r"(?<!\w)" + re.escape(v) + r"[.-][A-Za-zА-Яа-я]\w*", title, re.I
    ):
        return True
    if name == "Материал" and key(v) == "чугун" and re.search(r"\bковкий чугун\b", title, re.I):
        return True
    if "расход" in name.lower() and re.search(
        r"(?<!\d)" + re.escape(v) + r"\s*(?:бар|МПа|кПа)\b", title, re.I
    ):
        return True
    if name.startswith("Резьба") and re.fullmatch(r"[МM]\d+", v, re.I):
        return bool(re.search(re.escape(v) + r"\s*[хx×]\d+[.,]\d+", title, re.I))
    if name == "Тип изделия" and title.casefold().startswith(v.casefold() + "-"):
        return True
    return False


def _wrong_role(row: dict, fact: dict) -> bool:
    """Отделяет обозначения арматуры, размеры профиля и номера совместимых деталей."""
    title = row["name"]
    name, value, ev = fact["name"], fact["value"], fact["evidence"]
    if _unproven_designation(row, fact) or _foreign_fragment(row, fact):
        return True
    if name == "Длина" and re.search(r"\bкабел\w*\s*" + re.escape(ev), title, re.I):
        return not re.match(r"кабель\b", title, re.I)
    if name == "Количество секций" and re.search(r"\bдля радиатора\b", title, re.I):
        return True
    if name in {"Номинальное давление", "Условный проход"} and re.search(
        r"\bдля (?:компенсатора|затвора)\b.*?" + re.escape(ev), title, re.I
    ):
        return True
    if name == "Резьба" and re.search(r"\b[МM]\d+\s*[-–]\s*[МM]\d+\b", title, re.I):
        return bool(re.fullmatch(r"[МM]\d+", value, re.I))
    if name in {"Номинальный расход", "Максимальный расход", "Расход"} and key(
        fact.get("unit") or ""
    ) in {"л", "мкм", "квт", "вт"}:
        return True
    if name in {"Условный проход", "Резьба", "Длина", "Номинальное давление"}:
        part = re.search(
            r"\s+в комплекте\s+(?:проставк|переходник|ниппел|штуцер|клапан)\w*", title, re.I
        )
        if part and ev in title[part.end() :] and ev not in title[: part.start()]:
            return True
    if name in {"Техническое обозначение", "Модель", "Марка"} and re.fullmatch(
        rf"{NUMBER}\s*(?:мкм|мм|см|к?Вт|мл|л|м|бар|МПа|В|Гц|°[СC])", value, re.I
    ):
        return True
    if (
        name != "Межосевое расстояние"
        and fact.get("unit") == "мм"
        and re.search(
            rf"\b(?:м/о|межосевое расстояние)\s*[:=]?\s*{re.escape(value)}\s*мм\b", ev, re.I
        )
    ):
        return True
    if name == "Напряжение" and re.match(r"коллектор\b", title, re.I):
        # «4в 1/2"» сообщает количество отводов, а не напряжение.
        if re.search(rf'(?<![\d.,]){re.escape(value)}\s*в\s+{FRACTION}["″]', title, re.I):
            return True
    if name == "Объем баков для чистой/грязной воды" and not re.search(
        r"(?:чист|грязн)\w*\s+вод", title, re.I
    ):
        return True
    if (
        name == "Исполнение"
        and key(value) == "плоский"
        and re.search(r"под плоское уплотнение", title, re.I)
    ):
        return True
    if name == "Марка стали":
        if re.fullmatch(r"\d+[сч]\d+[а-я]+|\d+\s*[хx×]\s*\d+\s*мм", value, re.I):
            return True
        # Профиль 25х25х2, задвижка 30с... и «сталь 1 дюйм» не являются марками.
        if re.search(r"\d\s*[х×x]\s*\d+\s*[х×x]\s*\d", ev, re.I):
            return True
        if re.search(r"\b(?:клапан|задвижка|кран|затвор)\b", title, re.I) and re.fullmatch(
            r"сталь\s+\d{2,3}[a-zа-я]+\w*", ev, re.I
        ):
            return True
        if re.search(re.escape(ev) + r'(?=["″/]|[.,]\d|\s*л\b|\s+\d+/)', title, re.I):
            return True
    if name == "Модель":
        brand, article = row.get("brand") or "", row.get("article") or ""
        if brand and article and key(value) == key(f"{brand} {article}"):
            return True
        if re.match(r"\s*для\s+", ev, re.I):
            # «Для учёта расхода …» описывает назначение самого узла. Проверяем
            # отдельный токен серии и его связь с артикулом того же предложения.
            stem = re.fullmatch(r"([A-ZА-Я]{1,6}\d{2,6})(?:-\d{1,3})?", value, re.I)
            return not (
                stem
                and re.match(r"для\s+(?:уч[её]та|отопления|кондиционирования)\b", ev.strip(), re.I)
                and re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", title, re.I)
                and re.match(rf"{stem[1]}(?:[A-ZА-Я]|[-.]|$)", article, re.I)
            )
    if name == "Напряжение" and re.search(
        rf"(?<![\d.,]){re.escape(value)}\s*(?:[кk]?Вт|[кk]?W)\b", ev, re.I
    ):
        return True
    if name == "Диапазон измерения" and not re.search(
        r"\b(?:манометр|термометр|вакуумметр|датчик|преобразователь|термоманометр|"
        r"мановакуумметр|измерител\w*|мультиметр|диапазон измерения)\b",
        title,
        re.I,
    ):
        return True
    if name == "Напряжение" and re.match(r"радиатор\b", title, re.I):
        return bool(re.search(re.escape(ev) + r"\s+\d+-\d+", title, re.I))
    if name == "Объем" and re.match(r"мембрана для\b", title, re.I):
        return True
    if re.match(r"насос\b", title, re.I) and re.search(r"\bкабел\w*\b", title, re.I):
        if name in {"Марка кабеля", "Количество жил", "Сечение жилы кабеля"}:
            return True
        if name == "Длина" and re.search(r"\bкабел\w*\s*" + re.escape(ev), title, re.I):
            return True
    if name == "Материал" and re.match(r"манжет\w*\s+переходн", title, re.I):
        return bool(re.search(rf"\b\w+/{re.escape(value)}\b|\b{re.escape(value)}/\w+", title, re.I))
    return False


def _article_model(row: dict) -> dict | None:
    """Самостоятельный индекс арматуры в названии, подтверждённый префиксом артикула."""
    title = row["name"]
    article = row.get("article") or ""
    if not re.match(r"(?:соединение|клапан|элемент концевой|кран|переходник)\b", title, re.I):
        return None
    match = re.fullmatch(r"([A-Z]{1,3}\d{3,5}[A-Z]?)[A-Z]\d{3,5}", article)
    if not match:
        return None
    token = match[1]
    matches = list(re.finditer(rf"(?<![\w./-]){token}(?![\w./-])", title))
    if len(matches) != 1 or re.search(
        r"(?:для|под|аналог|серия|ГОСТ|DIN|размер|тип)\s+(?:\w+\s+)?$",
        title[: matches[0].start()],
        re.I,
    ):
        return None
    fact, issue = dictionary().fact("Модель", token)
    return None if issue else dict(fact, origin="rule", evidence=token)


def validate_supplier_row(row: dict, proposals: list) -> tuple[list[dict], list]:
    """Уточняет назначения по собственной строке, сохраняя неподтверждённые отказы VLM."""
    facts, issues = validate_catalog_row(row, proposals)
    title = row["name"]
    precise = instrument_facts(title) + _named_values(title)
    exact = explicit(row)
    for f in exact:
        if f["name"] == "Модель":
            precise = [x for x in precise if x["name"] != "Модель"]
        precise.append(f)
    if not any(f["name"] == "Модель" and not _wrong_role(row, f) for f in facts + precise) and (
        model := _article_model(row) or _own_model(row)
    ):
        precise.append(model)
    if compound := re.search(r"\bковкий чугун\b", title, re.I):
        if not re.search(r"\b(?:для|с|под|в комплекте)\s", title[: compound.start()], re.I):
            fact, error = dictionary().fact("Материал", compound[0])
            if not error:
                precise.append(dict(fact, origin="rule", evidence=compound[0]))
    if steel := re.search(r"\bсталь нерж\.?(?=\s|$)", title, re.I):
        fact, issue = dictionary().fact("Материал", "нержавеющая сталь")
        if not issue and not re.search(
            r"\b(?:для|с|под|в комплекте)\s", title[: steel.start()], re.I
        ):
            precise.append(dict(fact, origin="rule", evidence=steel[0]))
    if distance := re.search(
        rf"\b(?:м/о|межосевое расстояние)\s*[:=]?\s*({NUMBER})\s*мм\b", title, re.I
    ):
        fact, error = dictionary().fact("Межосевое расстояние", distance[1], "мм")
        if not error:
            precise.append(dict(fact, origin="rule", evidence=distance[0]))
    if not any(
        f["name"] == "Тип изделия" and not _wrong_role(row, f) for f in facts + precise
    ) and (noun := _literal_type(title)):
        base, error = dictionary().fact("Тип изделия", noun.capitalize())
        if not error:
            precise.append(dict(base, origin="rule", evidence=noun))
    if re.match(r"радиатор\b", title, re.I):
        heat = {(f["value"], f["unit"]) for f in facts if f["name"] == "Теплоотдача"}
        facts = [
            f
            for f in facts
            if f["name"] != "Тепловая мощность" or (f["value"], f["unit"]) not in heat
        ]
    area = area_for(title)
    retained = {}
    models = {key(f["value"]) for f in facts if f["name"] == "Модель"}
    for existing in facts:
        if existing["name"] == "Марка" and key(existing["value"]) in models:
            continue
        other = _other_product(title, existing, facts)
        misplaced = not other and _wrong_role(row, existing)
        nominal = _partial_nominal(title, existing)
        if other or nominal or misplaced:
            issues.append(
                dict(
                    category="unrelated_role"
                    if misplaced
                    else "other_product"
                    if other
                    else "ambiguous_nominal",
                    evidence=nominal or existing["evidence"],
                    reason="Фрагмент подтверждает другое свойство или другую деталь"
                    if misplaced
                    else "Номинал совместимого изделия"
                    if other
                    else "В обозначении несколько номиналов, назначение не установлено",
                    proposal={k: existing[k] for k in ("name", "value", "unit", "evidence")},
                )
            )
        elif not any(_refines(p, existing) for p in precise):
            existing = _shade(title, existing)
            existing.setdefault("usage", ["search", "comparison"])
            retained[triplet(existing)] = existing
    for fact in precise:
        if _foreign_fragment(row, fact) and (fact not in exact or fact["name"] != "Модель"):
            continue
        if fact["name"] == "Тип изделия" and any(
            f["name"] == "Тип изделия" and fact["evidence"] in f["evidence"]
            for f in retained.values()
        ):
            continue
        result = tag(fact, area)
        result.setdefault("usage", ["search", "comparison"])
        retained[triplet(result)] = result
    unresolved = [
        issue
        for issue in issues
        if not (
            isinstance(issue, dict)
            and issue["category"]
            in {"unsupported_interpretation", "unsupported_rule", "ungrounded"}
            and explains_proposal(title, issue["proposal"], precise)
        )
    ]
    return list(retained.values()), unresolved


def _proposal(f: dict) -> dict:
    return {k: f.get(k) for k in ("name", "value", "unit", "evidence")}


def _isolation(f: dict, reason: str) -> dict:
    return dict(
        category="isolated", reason=reason, evidence=f.get("evidence"), proposal=_proposal(f)
    )


def reconcile(row: dict, proposals: list, item: dict) -> tuple[list[dict], list]:
    """Совмещает подтверждения этого SKU. Отсутствие значения в ответе не является опровержением."""
    facts, issues = validate_supplier_row(row, [f for f in proposals if valid_shape(f)])
    for field in proposals:
        if not valid_shape(field):
            issues.append(
                _isolation(
                    field if isinstance(field, dict) else {},
                    "Нарушена структура отдельного свойства",
                )
            )
    selected = {triplet(f): f for f in facts}
    old = item.get("previous") or {}
    same = old.get("hash") == item.get("hash") and "stale" not in old
    earlier = [f for f in old.get("facts", []) if isinstance(f, dict)]
    # Свободная цитата модели часто захватывает соседний номинал или код комплектации.
    # Отключаем самостоятельную публикацию такого предположения без независимой опоры.
    confirmed = {triplet(f) for f in earlier if same and valid_shape(_proposal(f))}
    for k, f in list(selected.items()):
        if (
            f["name"] == "Модель"
            and f["origin"] == "vlm"
            and k not in confirmed
            and not re.search(
                r"\bмодель\s*[:=]?\s*" + re.escape(f["value"]) + r"(?![\w./-])", row["name"], re.I
            )
        ):
            issues.append(_isolation(f, "Границы модели не подтверждены независимо"))
            del selected[k]
    facts = list(selected.values())
    pending = [f for f in earlier if valid_shape(_proposal(f)) and triplet(f) not in selected]
    # Старая цитата проходит проверку именно по текущему SKU. Повторно проверяем
    # прежние трактовки даже без изменения хеша, в том числе единицы и роль детали.
    if pending:
        checked, _ = validate_supplier_row(row, [_proposal(f) for f in pending])
        by_key = {triplet(f): f for f in checked}
        for f in pending:
            k = triplet(f)
            new = by_key.get(k)
            if (
                new is None
                and same
                and f["name"]
                in {"Материал", "Модель", "Длина", "Условный проход", "Номинальное давление"}
                and f["evidence"] in row["name"]
                and not _wrong_role(row, f)
                and not _partial_nominal(row["name"], f)
            ):
                # Сохраняем исходную нормализацию при неизменной цитате и проверенном назначении.
                new = tag(f, area_for(row["name"]))
            if (
                new is None
                and same
                and f["name"] == "Условный проход"
                and f["evidence"] in row["name"]
                and re.match(r"дренаж\b", row["name"], re.I)
                and not incompatible(row, f)
                and re.fullmatch(r"(?:Ду|DN)\s*" + re.escape(f["value"]), f["evidence"], re.I)
            ):
                new = dict(f, usage=["search"], limitation="Номинал для совместимого клапана")
            if new is None or any(_refines(x, f) for x in facts):
                issues.append(
                    _isolation(f, "Не прошло повторную проверку актуальной цитаты или уточнено")
                )
                continue
            if f.get("usage") == ["search"]:
                new = dict(new, usage=["search"])
            selected[k] = dict(new, carried="verified" if same else "revalidated")
    grouped = {}
    for f in selected.values():
        grouped.setdefault(f["name"], []).append(f)
    result = []
    for name, group in grouped.items():
        if len(group) > 1 and name == "Модель":
            longest = max(group, key=lambda f: len(f["value"]))
            if longest["value"] in row["name"] and all(
                f["value"] in longest["value"] for f in group
            ):
                result.append(longest)
                for f in group:
                    if f != longest:
                        issues.append(_isolation(f, "Неполное обозначение модели"))
                continue
        if len(group) > 1 and name == "Тип изделия":
            # «Редуктор» и «Редуктор кислородный» уточняют друг друга.
            head = key(row["name"])
            types = [f for f in group if (head + " ").startswith(key(f["value"]) + " ")]
            if types:
                result.append(max(types, key=lambda f: len(f["value"])))
                continue
        if (
            len(group) > 1
            and name == "Условный проход"
            and all(
                re.search(
                    r"\b(?:DN|Ду)\s*" + re.escape(f["value"]) + r"(?=\s|$)", row["name"], re.I
                )
                for f in group
            )
        ):
            result.extend(dict(f, usage=["search"]) for f in group)
            continue
        if len(group) > 1 and name in {
            "Модель",
            "Марка стали",
            "Условный проход",
            "Номинальное давление",
            "Диаметр корпуса",
            "Частота",
            "Напряжение",
            "Материал",
            "Цвет",
            "Длина",
            "Наружный диаметр",
            "Тип изделия",
        }:
            precise = [f for f in group if f["origin"] == "rule" and "carried" not in f]
            for f in group:
                if len(precise) == 1 and f == precise[0]:
                    result.append(f)
                else:
                    issues.append(_isolation(f, "Конфликт значений одного свойства"))
        else:
            result.extend(group)
    # У переходной детали несколько присоединений. Первое число само
    # по себе не является единственным диаметром для строгого сравнения.
    for f in result:
        if f["name"] == "Наружный диаметр" and re.search(
            r"\bДн\s*\d+(?:[.,]\d+)?\s*[xх×]\s*\d+(?:[.,]\d+)?\s*[xх×]", row["name"], re.I
        ):
            f.update(usage=["search"], limitation="Составное обозначение диаметров")
    # Формат событий словаря требует исходное имя и у унаследованных признаков.
    return [dict(f, original_name=f.get("original_name") or f["name"]) for f in result], issues
