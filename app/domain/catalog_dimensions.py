# app/domain/catalog_dimensions.py
"""Проверяемые признаки из названия позиции. Код заказа в разборе не участвует."""

import re
from collections.abc import Iterator
from decimal import Decimal

from app.domain.catalog_characteristics import triplet
from app.domain.catalog_enrichment import tag
from app.domain.characteristics import decimal_text, dictionary
from app.domain.terms import area_for

NUMBER = r"\d+(?:[.,]\d+)?"
AXIS = r"\s*[xх×]\s*"
LENGTH = r"мм|см|м"
CHAIN = re.compile(
    rf"(?<!\w)(?<!\d[.,])(?P<value>{NUMBER}(?:{AXIS}{NUMBER}){{1,3}})\s*(?P<unit>{LENGTH})\b(?!\s*[xх×/]\s*\d)",
    re.I,
)
GAUGE = re.compile(
    rf"(?<!\w)(?:(?P<role>внутренний|наружный)\s+)?(?:диаметр(?:ом|а)?\s*(?:d\b)?|[dø⌀])\s*[=:]?\s*"
    rf"(?P<value>{NUMBER})\s*(?P<unit>{LENGTH})\b",
    re.I,
)
THICKNESS = re.compile(
    rf"\b(?:толщин(?:а|ой|ы|у|е)(?:\s+(?P<part>стенки|реза|линии|(?:закрепляемого )?материала|лезвия|троса|пл[её]нки))?|(?P<wall>стенка))"
    rf"\s*[:=]?\s*(?P<value>{NUMBER}(?:\s*[-–]\s*{NUMBER})?)\s*(?P<unit>мм|мкм|см)\b",
    re.I,
)
PHYSICAL = re.compile(
    rf"(?<![\w.,/×\-])({NUMBER})\s*(кг|г|мл|л|вт|квт|шт)\b(?!\s*[/²³×]|\s*[xх]\s*\d)", re.I
)
FINISH = re.compile(r"(?<![\w-])(?:глянцев|матов)(?:ый|ая|ое|ые|ую)\b|глянец/мат\b", re.I)
LAYERS = re.compile(
    rf"(?<![\d.,])({NUMBER})\s*мм,\s*(\d+)\s*сло(?:я|ев|ёв|й),\s*([^,]+),\s*"
    r"(?:матов|глянцев)",
    re.I,
)
FILM = re.compile(r"\bпл[её]нка\s+мономерная\b", re.I)
FILAMENT = re.compile(r"\b(?:filament|филамент)\b", re.I)
COLOR = re.compile(
    r"(?i)\b(?:бел|черн|чёрн|сер|красн|ж[её]лт|зел[её]н|син|голуб|прозрачн|фиолетов|оранжев|розов|коричнев|золот|серебр|салатов|кремов|бежев|флуоресцентн|натуральн)\w*\b"
)
NUMBERED = re.compile(r"(?i)(?<!\w)\*?(?:[a-zа-я]{0,4}\d{2,6}[а-яa-z]{1,3}|[a-zа-я]+\d{3,})(?!\w)")
Fact = tuple[str, str, str | None, str, str]


def _fact(name: str, value: str, evidence: str, unit: str | None = None, reason: str = "") -> Fact:
    return name, value.strip(), unit, evidence, reason


def _number(raw: str) -> str:
    return decimal_text(Decimal(raw.replace(",", ".")))


def _dimensions(text: str) -> Iterator[Fact]:
    for m in CHAIN.finditer(text):
        left = text[: m.start()].lower()
        reason = ""
        label = "Размер"
        if re.search(r"\bс окном\s*$", left):
            label = "Размер окна"
            reason = "Размер окна, а не всего изделия"
        elif re.search(r"\bдля\s+[^,;()]{0,40}$", left) and (
            "(" in left[-42:] or CHAIN.search(left)
        ):
            reason = "Размер совместимого изделия"
        elif re.search(r"(?:\bупаковк[аиeе]|\bкоробк[аиeе]|упак\.?)\s*[:=-]?\s*$", left):
            label = "Размер в упаковке"
        elif re.search(
            r"(?:\b[dø]|диаметр|резьба|фрез[аы]?|зон[аы] печати|поле печати|вставк[аи]|основани[ея]|заготовк[иа]|материал[а]?|окн[оа]|макс\.?|до|для|паз)\s*[:=]?\s*$",
            left,
        ) or re.search(r"\b(?:болт|саморез|винт|гайка|сверло|фреза|нож)\b", left):
            reason = "Размер детали, оснастки или рабочей зоны. Оси не указаны"
        elif re.search(r"\d\s*[xх×]\s*$", left) or re.search(
            r"(?i)^\s*[xх×]\s*\d", text[m.end() :]
        ):
            reason = "Составная размерная запись"
        vals = re.split(AXIS, m["value"], flags=re.I)
        yield _fact(label, "×".join(map(_number, vals)), m[0], m["unit"].lower(), reason)
    for m in THICKNESS.finditer(text):
        part = (m["part"] or ("стенки" if m["wall"] else "")).lower().replace("ё", "е")
        label = ("Толщина " + part.removeprefix("закрепляемого ")).strip()
        span = re.split("[-–]", m["value"])
        reason = "Диапазон, не точное значение" if len(span) > 1 else ""
        if re.search(r"(?:до|от|под|для|не более|не менее)\s*$", text[: m.start()], re.I):
            reason = "Ограничение допустимой толщины"
        yield _fact(label, "–".join(_number(s) for s in span), m[0], m["unit"].lower(), reason)
    for m in re.finditer(rf"(?i)\bдиаметр(?:ом)?\s+звена\s+({NUMBER})\s*мм\b", text):
        yield _fact("Диаметр звена", _number(m[1]), m[0], "мм")
    for m in re.finditer(rf"(?i)\b({NUMBER})\s*(?:mm|мм)\s*\(диаметр фрезы\)", text):
        yield _fact("Диаметр фрезы", _number(m[1]), m[0], "мм")
    for m in re.finditer(rf"(?i)\b[dmм]({NUMBER}{AXIS}{NUMBER})\s*мм\b", text):
        yield _fact(
            "Размер",
            "×".join(map(_number, re.split(AXIS, m[1], flags=re.I))),
            m[0],
            "мм",
            "Обозначение резьбы или размер оснастки",
        )
    for m in re.finditer(rf"(?i)\bдиаметр (внешний|крепления изделия)\s*({NUMBER})\s*мм\b", text):
        label = "Наружный диаметр" if m[1].lower() == "внешний" else "Диаметр крепления"
        yield _fact(label, _number(m[2]), m[0], "мм")
    for m in re.finditer(rf"(?i)(?<!\w)[dø⌀]\s*=?\s*({NUMBER}\s*[-–]\s*{NUMBER})\s*мм\b", text):
        yield _fact("Диаметр", m[1], m[0], "мм", "Диапазон, не точное значение")
    for m in GAUGE.finditer(text):
        left = text[: m.start()].lower()
        role = m["role"]
        label = "Диаметр"
        reason = ""
        for suffix, field in (
            (r"знач(?:ок|к[аи]|ков)", "Диаметр значка"),
            (r"зеркал[оа]?", "Диаметр зеркала"),
            (r"вставк(?:ой|а|и)", "Диаметр вставки"),
            (r"вкладыш(?:а|ем)?", "Диаметр вкладыша"),
            (r"баз[аы]", "Диаметр базы"),
            (r"зажим[а]?", "Диаметр зажима"),
            (r"отверсти[ея]", "Диаметр отверстия"),
            (r"шар(?: для сублимации)?", "Диаметр шара"),
        ):
            if re.search(r"\b" + suffix + r"[, ]*$", left):
                label = field
                break
        if role:
            label = role.capitalize() + " диаметр"
        elif label == "Диаметр" and re.search(
            r"(?:для|под|до|троса|втулки|диск[а]?|стержня|кабеля|труб[ыу]|фрезы|рулона|подшипника|шланга)\s*$",
            left,
        ):
            reason = "Совместимый диаметр или размер детали"
        unit = m["unit"].lower()
        value = Decimal(m["value"].replace(",", "."))
        if unit != "мм" and dictionary().definitions.get(label, {}).get("units") == ["мм"]:
            value *= dictionary().unit(unit)[2] / dictionary().unit("мм")[2]
            unit = "мм"
        yield _fact(label, decimal_text(value), m[0], unit, reason)
    for m in re.finditer(rf"\bзаготовок\s+({NUMBER})\s*(мм|см)\b", text, re.I):
        yield _fact("Размер заготовки", _number(m[1]), m[0], m[2].lower())


def _amounts(text: str) -> Iterator[Fact]:
    for m in PHYSICAL.finditer(text):
        left = text[: m.start()].lower().rstrip()
        if re.search(
            r"(?:\bот|\bдо|\bболее|менее|\bна|\bпод|\bдля|нагрузк[аи]|усилие|грузоподъемность|мощностью до|[\d,.-]\s*[xх×])$",
            left,
        ):
            continue
        if re.search(r"[<>≤≥±/–-]$|\b(?:макс|мин)\.?$", left) or re.match(
            r"\s*[-–/]", text[m.end() :]
        ):
            continue
        unit = m[2].lower()
        if unit == "шт":
            if not re.search(
                r"(?i)упак|комплект|пачк|набор|фасовк|коробк",
                left + " " + text[m.end() : m.end() + 10].split(",")[0].strip(),
            ) and not left.endswith((",", "(")):
                continue
            label = "Количество"
        elif unit in ("кг", "г"):
            label = "Вес"
        elif unit in ("мл", "л"):
            label = "Объем"
        else:
            label = "Мощность"
            unit = {"вт": "Вт", "квт": "кВт"}[unit]
        if (
            re.search(r"(?i)\bдля\b[^,;]*$", left)
            or re.search(r"(?i)\b(?:секция|радиатор|конвектор)\b", text)
            and label == "Мощность"
        ):
            yield _fact(label, _number(m[1]), m[0], unit, "Совместимый товар или тепловая нагрузка")
        else:
            yield _fact(label, _number(m[1]), m[0], unit)
    for m in re.finditer(rf"(?i)\b(высота|ширина|длина)\s*[:=]?\s*({NUMBER})\s*({LENGTH})\b", text):
        yield _fact(m[1].capitalize(), _number(m[2]), m[0], m[3].lower())
    for m in re.finditer(rf"(?i)(?<![\w.,])({NUMBER})\s*г\s*/\s*м[²2]\b", text):
        yield _fact("Плотность", _number(m[1]), m[0], "г/м²")


def _film(text: str) -> Iterator[Fact]:
    series = re.search(r"(?i)\bсерия\s+([^,]+)", text)
    if series and re.fullmatch(r"(?i)[а-яёa-z0-9./-]+(?: [A-Z][a-z]+)?", series[1]):
        yield _fact("Серия", series[1], series[0])
    if not (film := FILM.search(text)):
        return
    yield _fact("Тип изделия", film[0], film[0])
    if not series:
        return
    chunks = [s.strip() for s in text[series.end() :].split(",") if s.strip()]
    # Обозначение может следовать за серией либо находиться после размера.
    for i, chunk in enumerate(chunks):
        if i in (0, len(chunks) - 1) and NUMBERED.fullmatch(chunk):
            label = (
                "Маркировка" if i and NUMBERED.fullmatch(chunks[0]) else "Техническое обозначение"
            )
            yield _fact(label, chunk, chunk)
        if i and FINISH.fullmatch(chunk) and re.fullmatch(r"[а-яёА-ЯЁ -]+", chunks[i - 1]):
            yield _fact("Цвет", chunks[i - 1], chunks[i - 1])
    if m := re.search(r"(?i)\bм\s+([a-zа-я]\d{2,})\s*$", text):
        yield _fact("Маркировка", m[1], m[1])


def _materials(text: str, category: str) -> Iterator[Fact]:
    if match := re.search(r"(?i)\bтиснение\s*[:№]?\s*([\d]+)\b", text):
        yield _fact("Тиснение", match[1], match[0])
        if m := re.match(r"\s*\(([а-яёА-ЯЁ -]+)\)", text[match.end() :]):
            yield _fact("Фактура", m[1], m[0])
    if match := re.search(
        r"(?i)\b(сменная оснастка пресса для вальцовки|пресс для вальцовки|резак для вырубки бумажных заготовок|[её]лочный шар)\b",
        text,
    ):
        yield _fact("Тип изделия", match[0], match[0])
    if m := re.search(r"(?i)\bалюминиев\w+ вставк\w+", text):
        yield _fact("Материал вставки", "алюминий", m[0])
        if m := re.search(r"(?i)\bпластик(?:овый)?\b", text):
            yield _fact("Материал", "пластик", m[0])
    if "листов" in category.lower() or re.search(r"(?i)\bлист(?:овой)?\b", text):
        if m := re.match(
            r"(?i)(АБС|ПЭТ(?:-Г)?|Полистирол(?: HIPS)?(?: светорассеивающий)?)\b", text
        ):
            yield _fact("Материал", m[1], m[0])
            if "зеркальный" in text.lower():
                yield _fact("Поверхность", "зеркальный", text.split(",")[0])
            if "листов" in category.lower():
                yield _fact("Тип изделия", "Лист", m[0] + " · " + category)
        if re.search(r"(?i)\bАКП\b", text) and (m := re.search(r"(?i)\bполиэстер\b", text)):
            yield _fact("Покрытие", m[0], m[0])
    if FILAMENT.search(text) and re.search(r"(?i)\b3d\b", text):
        if m := re.search(
            r"(?i)\b(PETG|ABS|PLA|TPU|HIPS|SBS|PVA|PA)\b\s*,?\s*([а-яё -]+?)\s*(?:пластик)?\s*,?\s*(?=\d+\s*(кг|г))",
            text,
        ):
            yield _fact("Материал", m[1], m[1])
            yield _fact("Цвет", m[2].strip(), m[2].strip())
        if m := re.search(rf"(?i)\b(?:кг|г)[, ]+({NUMBER})\s*мм\b", text):
            yield _fact("Диаметр нити", _number(m[1]), m[0], "мм")
    if layers := LAYERS.search(text):
        yield _fact("Количество слоев", layers[2], layers[0], "шт")
        if m := re.search(r"(?i)\b(АБС|акрил|ПВХ|ABS),\s*$", text[: layers.start()]):
            yield _fact("Материал", m[1], m[1])
        # Без слова «толщина» единственная линейная величина относится
        # к толщине только в формате листа для гравировки с парой габаритов.
        if "грав" in (category + " " + text).lower() and CHAIN.search(text, layers.end()):
            yield _fact("Толщина", _number(layers[1]), layers[0], "мм")
        else:
            yield _fact(
                "Размер",
                _number(layers[1]),
                layers[0],
                "мм",
                "Роль одиночной величины не подписана",
            )
        color = layers[3].strip()
        if m := re.match(r"(?i)(шагренев\w*|текстурированн\w*|гладк\w*)\s+", color):
            yield _fact("Фактура", m[1], m[1])
            color = color[m.end() :]
        color = re.sub(r"^\d+\s+", "", color)
        if "-" in color and COLOR.search(color) and not re.search(r"\d", color):
            yield _fact("Цвет", color, color)
    if m := re.search(r"(?i)\b(ч[её]рный|белый|серый) провод\b", text):
        yield _fact("Цвет провода", m[1], m[0])
    if m := re.search(r"(?i)\bПВХ[- ]пластик\b", text):
        yield _fact("Материал", "ПВХ", m[0])
    for m in FINISH.finditer(text):
        if not re.match(r"(?i)\s+(?:подложк|основ|покрыти|кле|сторон)", text[m.end() :]):
            yield _fact("Поверхность", m[0], m[0])
    for m in re.finditer(r"(?i)(?:^|,\s*)([а-яё]+(?:[- ][а-яё]+){0,2})(?=\s*(?:,|$))", text):
        value = m[1]
        if (
            not layers
            and COLOR.search(value)
            and "-" in value
            and not re.search(r"(?i)свет|пленк|плёнк|корпус", value)
        ):
            yield _fact("Цвет", value, value)


def _equipment(text: str) -> Iterator[Fact]:
    if m := re.search(r"(?i)\bугол заточки\s*(\d+(?:[.,]\d+)?)\s*(?:°|град)", text):
        yield _fact("Угол заточки", _number(m[1]), m[0], "град")
    if m := re.match(
        r"(?i)алюминиевая\s+(одно|двух|тр[её]х)секционная\b[^,]*?\b(лестница(?:-стремянка)?)\b",
        text,
    ):
        yield _fact("Тип изделия", m[2], m[2])
        yield _fact("Материал", "алюминий", m[0])
        count = {"одно": "1", "двух": "2", "трех": "3"}[m[1].lower().replace("ё", "е")]
        yield _fact("Количество секций", count, m[0], "шт")
    if m := re.match(r"(?i)лист пл[её]нки для [а-яё]+ печати\s+([AА]\d)\b", text):
        yield _fact("Формат", m[1], m[0])
    if m := re.search(r"(?i)\b(?:белый|серый|ч[её]рный) клей,\s*(белая|ч[её]рная|серая)\b", text):
        yield _fact(
            "Цвет",
            {"белая": "белый", "серая": "серый", "черная": "черный"}[
                m[1].lower().replace("ё", "е")
            ],
            m[1],
        )


def _rules(row: dict) -> Iterator[Fact]:
    text = row["name"]
    yield from _dimensions(text)
    yield from _amounts(text)
    for m in re.finditer(rf"(?i)(?<!\w)(h\s*=|ширина реза)\s*({NUMBER})\s*({LENGTH})\b", text):
        label = "Высота" if m[1].lower().startswith("h") else "Ширина реза"
        if label == "Высота" and re.search(
            r"(?i)зажим|клипса|букв[ыа]|ножк[аи]", text[: m.start()]
        ):
            yield _fact(label, _number(m[2]), m[0], m[3].lower(), "Высота элемента")
        else:
            yield _fact(label, _number(m[2]), m[0], m[3].lower())
    yield from _materials(text, str(row.get("category") or ""))
    yield from _film(text)
    yield from _equipment(text)
    if re.search(r"(?i)\bлестниц[аы]\b", text):
        for m in re.finditer(r"(?i)(?<![\w.,/–-])(\d+)\s+секци(?:и|й|я)\b", text):
            yield _fact("Количество секций", m[1], m[0], "шт")
    for m in re.finditer(r"(?i)\b(офсет|вылет)\s+(\d+(?:[.,]\d+)?)\s*мм\b", text):
        yield _fact(m[1].capitalize(), _number(m[2]), m[0], "мм", "Размер элемента")
    for m in re.finditer(r"(?i)\bток\s+(\d+(?:[.,]\d+)?)\s*[АA]\b", text):
        yield _fact("Ток", _number(m[1]), m[0], "А", "Вид тока не указан")
    for m in re.finditer(r"(?i)\b(\d+)\s*[ВV][.,;/]\s*(\d+)\s*[ВV]\b", text):
        for value in m.groups():
            yield _fact("Напряжение", value, m[0], "В", "Названы разные номиналы")
    # Отдельная маркировка изготовителя. Ни регистр, ни расположение не доказывают бренд.
    for pattern in (
        r"^([A-Z]{4,}(?:-[A-Z]{3,})?)\s+(?=[А-ЯЁ][а-яё])",
        r"^(?:АБС|ПЭТ|ПВХ)\s+([A-Z]{4,})(?=[,;])",
        r"[,;]\s*([A-Z]{4,})(?=,\s*\d+(?:[.,]\d+)?\s*[xх×])",
    ):
        if m := re.search(pattern, text):
            yield _fact(
                "Маркировка изделия",
                m[1],
                m[1],
                None,
                "Отдельное обозначение без установленной роли",
            )


def title_requirements(text: str) -> list[dict]:
    """Те же явно подписанные исполнения в строке запроса, без сведений из каталога."""
    tooling = re.search(
        r"(?i)\b(?:пресс(?:а)? для вальцовки (?:значков|зеркал)|резак для вырубки бумажных заготовок)\b",
        text,
    )
    sheet_material = re.match(r"(?i)^(?:АБС|ПЭТ(?:-Г)?|Полистирол)\b", text)
    sheet = (
        sheet_material
        and re.search(r"(?i)\bтиснение\s*\d+", text)
        and THICKNESS.search(text)
        and CHAIN.search(text)
    )
    if not tooling and not sheet:
        return []
    verified = []
    for name, value, unit, quote, reason in _rules({"name": text}):
        if reason:
            continue
        fact, error = dictionary().fact(name, value, unit)
        if not error:
            verified.append(dict(fact, origin="rule", evidence=quote))
    fields = {f["name"] for f in verified}
    if sheet and {"Размер", "Толщина", "Тиснение"} <= fields:
        # Только полная запись листового пластика с размером, рельефом и толщиной.
        verified.extend(
            [
                dict(name="Тип изделия", value="Лист", unit=None, origin="rule", evidence=text),
                dict(
                    name="Материал",
                    value=sheet_material[0],
                    unit=None,
                    origin="rule",
                    evidence=sheet_material[0],
                ),
            ]
        )
        if m := re.search(r"(?i)(?:^|,\s*)(серый|ч[её]рный|белый)(?=\s*,)", text):
            verified.append(
                dict(
                    name="Цвет",
                    value=m[1].lower().replace("ё", "е"),
                    unit=None,
                    origin="rule",
                    evidence=m[1],
                )
            )
    elif not (tooling and fields & {"Диаметр значка", "Диаметр зеркала"}):
        return []
    return verified


def _superseded(f: dict, text: str, names: set[str], axes: set[str]) -> str:
    name, value = f["name"], f["value"]
    if name == "Цвет" and re.search(
        rf"(?i)\b{re.escape(value)}\s+(?:клей|задник|провод)\b", text.replace("ё", "е")
    ):
        return "Цвет детали или слоя"
    if name in names:
        return "Уточнено по исходному фрагменту"
    if (
        name in {"Диаметр внешней оболочки", "Диаметр крепления изделия"}
        and "Диаметр крепления" in names
    ):
        return "Роль определена по подписи диаметра"
    if name == "Диаметр" and any(
        n.lower().startswith("диаметр ") or n.lower().endswith(" диаметр") for n in names
    ):
        return "Уточнена роль диаметра"
    if name == "Толщина" and any(n.startswith("Толщина ") for n in names):
        return "Толщина части или материала"
    if name in ("Глянцевая", "Матовая", "Тип поверхности") and "Поверхность" in names:
        return "Характер поверхности указан явно"
    if (
        name
        in (
            "Длина",
            "Ширина",
            "Высота",
            "Длина рулона",
            "Ширина рулона",
            "Габариты",
            "Размеры",
            "Габаритные размеры",
            "Размер листа",
        )
        and axes
    ):
        if not re.search(rf"(?i)\b(?:{name}|[lwh]\s*=)\s*[:=]?\s*\d", text) and (
            value in axes
            or re.search(r"[×хx]", value)
            or any(t in f.get("evidence", "") for t in axes)
        ):
            return "Порядок чисел не определяет оси"
    if name in ("Модель", "Техническое обозначение") and (
        CHAIN.search(value)
        or value.upper() == "3D"
        or FILAMENT.search(text)
        and value.upper() in ("ABS", "PETG", "PLA")
    ):
        return "Размер или материал не является моделью"
    if name == "Материал" and "Материал вставки" in names and "алюмин" in value.lower():
        return "Материал принадлежит вставке"
    return ""


def combine(row: dict, facts: list, issues: list) -> tuple[list, list]:
    """Дополняет проверенные факты размерами и назначением частей."""
    text = row["name"]
    area = area_for(text)
    chosen = {}
    claimed = set()
    axes = set()
    for name, value, unit, evidence, reason in _rules(row):
        f, error = dictionary().fact(name, value, unit)
        if error or reason:
            reason = reason or error
            f = dict(name=name, value=value, unit=unit, usage=["search"], search_reason=reason)
        else:
            claimed.add(name)
        if name.startswith("Размер") and "×" in value and not re.match(r"(?i)[dmм]\d", evidence):
            axes.update(value.split("×"))
        result = tag(dict(f, origin="rule", evidence=evidence), area)
        chosen[triplet(result)] = result
    for f in facts:
        if triplet(f) in chosen:
            if f.get("evidence") and f["evidence"] != chosen[triplet(f)].get("evidence"):
                chosen[triplet(f)]["citations"] = [chosen[triplet(f)]["evidence"], f["evidence"]]
            continue
        if f.get("usage") == ["search"] and any(
            x["value"] == f["value"]
            and x.get("unit") == f.get("unit")
            and "диаметр" in x["name"].lower()
            and "диаметр" in f["name"].lower()
            for x in chosen.values()
        ):
            issues.append(
                dict(
                    category="role",
                    reason="Роль диаметра установлена по точной подписи",
                    previous=f,
                )
            )
            continue
        if (
            axes
            and re.search("размер|ширин|длин|высот", f["name"], re.I)
            and re.search("[xх×]", f["value"])
            and re.search("ширин|длин|высот", f["name"], re.I)
        ):
            issues.append(dict(category="role", reason="Подписи осей отсутствуют", previous=f))
            continue
        if reason := _superseded(f, text, claimed, axes):
            issues.append(dict(category="role", reason=reason, previous=f))
            continue
        chosen[triplet(f)] = tag(f, area)
    if not any(f["name"] == "Тип изделия" for f in chosen.values()):
        m = re.match(
            r"(?i)^(?:(?:промежуточн\w+|запасн\w+|пл[её]ночн\w+)\s+)?(?:плата|серводвигатель|двигатель|датчик|шкив|нож|кронштейн|держатель|картридж|петля|панель|фреза|фильтр|ремень|саморез|переходник|губка|лист пл[её]нки)(?=\s|,|$)",
            text,
        )
        if m:
            f, error = dictionary().fact("Тип изделия", m[0])
            if not error:
                chosen[triplet(f)] = tag(dict(f, origin="rule", evidence=m[0]), area)
    return list(chosen.values()), issues
