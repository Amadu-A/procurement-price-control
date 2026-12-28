# app/domain/catalog_evidence.py
"""Значения с явным назначением в прайсе товара. Категория не служит цитатой."""

import re
from collections.abc import Iterator

from app.domain.catalog_instruments import NUMBER
from app.domain.characteristics import dictionary, key
from app.domain.ld_fittings import valve_medium
from app.domain.rotorica import tool_model


def _model_text(row: dict) -> str:
    """Отделяет коммерческий хвост, оставляя обозначение собственного изделия целиком."""
    title = row["name"]
    for field in ("article", "brand"):
        if v := row.get(field):
            title = re.sub(rf"\s+{re.escape(v)}\s*[.,;]?\s*$", "", title, flags=re.I)
    return title


# Короткое обозначение арматуры в отдельном токене и префикс артикула с суффиксом исполнения.
def article_model(row: dict) -> str | None:
    article = row.get("article") or ""
    if not (m := re.fullmatch(r"([A-Z]{1,3}\d{2,5}[A-Z]{0,2})[A-Z]\d{3,5}", article)):
        return None
    code = m[1]
    matches = list(re.finditer(rf"(?<![\w./-]){code}(?![\w./-])", _model_text(row)))
    if matches and re.search(
        r"\bдля (?:рукояток|фильтра|привода)\b[^;]+$", row["name"][: matches[0].start()], re.I
    ):
        return None
    if len(matches) != 1 or re.fullmatch(r"(?:PN|DN|M|G|IP|AISI|ISO)\d+", code):
        return None
    if re.search(
        r"\b(?:для|под|аналог|серия|ГОСТ|DIN|размер|тип|вместо|с приводом)\s+(?:\w+\s+){0,2}$",
        row["name"][: matches[0].start()],
        re.I,
    ):
        return None
    return code


_POWERED = re.compile(
    r"^(?:насос|установка|станция|электропривод|сервопривод|двигатель|"
    r"электродвигатель|модуль|блок|реле|контроллер|термостат|кот[её]л|привод|пресс-инструмент|"
    r"вентилятор|конвектор|водонагреватель|катушка|пульт|регулятор|терморегулятор|станок|аппарат)\b",
    re.I,
)
_VOLT = re.compile(
    r"(?<![\w.,/–-])(?:([13])\s*[xх×]\s*)?(\d{2,3}(?:[-–]\d{2,3})?)\s*[ВV]\b(?:\s*[/,]?\s*(\d{2,3})\s*(?:Гц|Hz)\b)?",
    re.I,
)
_COMPONENT = re.compile(
    r"\b(?:для|без|в комплекте|под|из комплекта)\s+(?:\w+\s+)?(?:проставк|насос|датчик|двигател|задвижк|затвор|труб|переходник|арматур|радиатор|вентил|кран|клапан|фитинг|муфт|привод|кабел|манометр|термометр|сч[её]тчик)\w*\b",
    re.I,
)
_INSTRUMENT = re.compile(r"^(?:манометр|вакуумметр|мановакуумметр|термоманометр)\b", re.I)
_METER = re.compile(r"^(?:теплосч[её]тчик|водосч[её]тчик|сч[её]тчик|расходомер)\b", re.I)
_CODE = re.compile(
    r"(?<![\w./-])(?:[A-ZА-ЯЁ]{2,13}(?:\s+[A-Z]{1,4})?|[A-ZА-ЯЁ][a-zа-яё]{2,})"
    r"\s+\d{1,5}(?:[*х×x]\d{1,4})?(?:\s+[A-Z]{1,3})?"
    r"(?=\s+(?:\d+\s*(?:секц|[ВV]\b)|[13][х×x]\d+[ВV])|$)"
    r"|(?<![\w./-])[A-Z]{1,4}\d{1,5}\s+[A-Z]{1,6}-[A-Z0-9-]+(?=\s+\d+\s*[ВV]\b|$)"
)
_BAD = re.compile(
    r"(?:\b(?:ГОСТ|DIN|ISO|EN|AISI|PN|DN|Ду|Ру|Дн|SDR|RAL|IP|ТУ|класс|исполнение|тип|сталь|марка|серия|арт)\b|^(?:№|No\.?)\s*\d|^(?:[GMМ]\s*\d+(?:[/х×x]\d+)?|R\s*\d{1,2}(?:/\d+)?)$)",
    re.I,
)


def designation(row: dict) -> str | None:
    if model := tool_model(row):
        return model
    title = _model_text(row)
    if _INSTRUMENT.match(title):
        if m := re.search(
            r"(?<!\w)Т(?:МВ?|В)[-‐‑–]\d{3}[РТ][А-Я]*(?:\.[\w]+)+(?![\w.‐‑–-])", title, re.I
        ):
            return m[0]
    if m := re.match(
        r"(?:кран|клапан|переходник)\s+(?:латунн\w*|шарово\w*|стальн\w*)\s+([A-Z]\d{3,5}[A-Z]?)\s+(?:Ду|DN)\s*\d",
        title,
        re.I,
    ):
        return m[1]
    if v := article_model(row):
        return v
    # Вентиляционное оборудование без отдельного индекса в тексте. Артикул
    # из двух частей подтверждается явным семейством в разделе самого поставщика.
    code = row.get("article") or ""
    if (
        re.match(r"вентилятор\b", title, re.I)
        and re.fullmatch(r"[A-Z]{2,6} \d{2,4}", code)
        and row["name"].endswith(" " + code)
        and row.get("brand")
        and row["name"].endswith(f" {row['brand']} {code}")
        and re.search(rf"\b{code.split()[0]}\b", row.get("category") or "")
    ):
        return code
    matches = []
    for m in _CODE.finditer(title):
        v = m[0]
        if _BAD.search(v) or re.match(r"\d", v) or not re.search(r"\d", v):
            continue
        if row.get("brand") and key(v).startswith(key(row["brand"]) + " "):
            continue
        if re.search(r"\b[A-Z][a-z]{2,}\s+$", title[: m.start()]) and re.match(
            r"[A-Z][a-z]{2,}\s+\d+", v
        ):
            continue
        if key(v) in {key(row.get(n) or "") for n in ("brand", "article")}:
            continue
        if re.search(
            r"\b(?:для|без|с|под|серия|серии|в комплекте|привод|насосом|ГОСТ|мощностью)\s+(?:\w+\s+)?$",
            title[: m.start()],
            re.I,
        ):
            continue
        if re.match(
            r"(?:пресс-инструмент|верстак|радиатор|электропривод|контроллер|конвектор|кондиционер|вентилятор|пульт|термостат|водонагреватель|нагреватель|тепловентилятор|насос|станция|кот[её]л)\b",
            title,
            re.I,
        ):
            matches.append(v)
    return matches[0] if len(matches) == 1 else None


def _measures(row: dict) -> Iterator[tuple]:
    text = _model_text(row)
    head = _COMPONENT.split(text, 1)[0].split(";", 1)[0]
    if re.match(r"(?:муфта|переход|тройник|адаптер)\b", text, re.I) and re.search(
        r"\b(?:под муфту грувлок|для ПЭ труб)\b", text, re.I
    ):
        for m in re.finditer(r"\b(Ду|DN|PN|Ру)\s*(\d{1,4})(?=\s|$)", text, re.I):
            yield m[1], m[2], None, m[0]
    if re.search(r"\bпод муфту грувлок ковкий чугун\b", text, re.I) and (
        m := re.search(r"\bковкий чугун\b", text, re.I)
    ):
        yield "Материал", m[0], None, m[0]
    if _METER.match(text) and (
        m := re.search(r"\b(?:Ду|DN)\s*(\d{1,3})[-–]0[,.]\d+(?=\s|$)", head, re.I)
    ):
        yield "Условный проход", m[1], None, m[0]
    if _POWERED.match(text):
        supplies = list(_VOLT.finditer(head))
        if len(supplies) == 1:
            m = supplies[0]
            if m[1]:
                yield "Количество фаз", m[1], "шт", m[0]
            if m[3]:
                yield "Частота", m[3], "Гц", m[0]
            if m[2].isdigit():
                yield "Напряжение", m[2], "В", m[0]
    if m := re.search(
        r"(?<![\w-])(?:Дн|D)\s*=?\s*(" + NUMBER + r")(?:\s*мм)?(?=$|\s|[хx×])", head, re.I
    ):
        if not re.search(
            r"\s+(?:кабел|решетк|крышк|штуцер|фланцем|выход)\w*\s*$", head[: m.start()], re.I
        ) and re.match(
            r"(?:труб[ак]|тройник|крестовина|воздуховод|отвод|фитинг|муфта|переход|угольник|кольцо|опора|манжета|заглушка|ревизия|водорозетка|воронка|седелка|реш[её]тка|анемостат|дефлектор|редуктор|фланец|соединитель|хомут|зонт|вентилятор|адаптер|рекуператор|диффузор)\b",
            head,
            re.I,
        ):
            if not re.match(
                r"\s*[хx×]\d+\s*(?:[хx×]\s*\d+\s*)?(?!гр)\b(?!\s*(?:гр|°|мм))",
                head[m.end() :],
                re.I,
            ) or re.match(r"труба\b", head, re.I):
                yield "Наружный диаметр", m[1], "мм", m[0]
    for pattern, label, unit in (
        (r"\bSDR\s*(\d+(?:[.,]\d+)?)\b", "SDR", None),
        (r"\bRAL\s*(\d{4})\b", "Цвет RAL", None),
        (r"\bAISI\s*(\d{3}[A-Z]{0,2})\b", "Марка стали", None),
        (r"\bТмакс\s*[=:]?\s*([+-]?\d+)\s*°?[СC]\b", "Максимальная температура", "°C"),
        (r"(?<!\d)(\d+)\s*секци[ийя]\b", "Количество секций", "шт"),
        (r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:гр|°)(?=$|\s)", "Угол", "°"),
    ):
        if label == "Количество секций" and not re.match("радиатор", head, re.I):
            continue
        if label == "Угол" and not re.match(
            "отвод|угол|тройник|крестовина|колено|привод|электропривод", head, re.I
        ):
            continue
        if len(found := list(re.finditer(pattern, head, re.I))) == 1:
            m = found[0]
            yield label, m[1], unit, m[0]
    if re.match(
        r"(?:труба|тройник|угольник|отвод|кольцо|муфта|манжета|переход|кран|заглушка|крестовина|клапан|ревизия|опора|задвижка|фитинг|фланец|шланг|скоба|прокладка|патрубок|анемостат|соединитель)\b",
        text,
        re.I,
    ):
        if m := re.match(
            r"\S+\s+(PP-(?:R|MD|H|M)|PE-X[ab]/EVOH|НПВХ|ПЭ\d+|латунь|бронза|резина|пластик|чугун|силикон|паронит)(?=\s|$)",
            head,
            re.I,
        ):
            yield "Материал", m[1], None, m[1]


def explicit(row: dict) -> list[dict]:
    result = []
    values = list(_measures(row))
    if model := designation(row):
        values.append(("Модель", model, None, model))
    if medium := valve_medium(row):
        values.append(("Газовый", medium[0], None, medium[1]))
    for label, value, unit, quote in values:
        fact, issue = dictionary().fact(label, value, unit)
        if not issue and quote in row["name"]:
            result.append(dict(fact, origin="rule", evidence=quote))
    return result


def incompatible(row: dict, fact: dict) -> bool:
    """Запрет смысловых подмен, в том числе в старых подтверждениях."""
    n, v = fact["name"], str(fact["value"])
    unit = key(fact.get("unit") or "")
    title = row["name"]
    ev = fact["evidence"]
    if n == "Материал" and re.search(r"\b(?:на|под)\s+" + re.escape(ev) + r"(?!\w)", title, re.I):
        return True
    if n in {"Высота секции", "Тепловая мощность секции"} and not re.search(
        r"секци[ияйю]", title, re.I
    ):
        return True
    if n == "Модель":
        if re.search(r"\b[A-Z][a-z]{2,}\s+" + re.escape(v) + r"(?!\w)", title) and re.match(
            r"[A-Z][a-z]{2,}\s+\d+", v
        ):
            return True
        if re.match(r"\d", v) and re.search(r"\b[A-ZА-Я]{2,}\s+" + re.escape(v) + r"(?!\w)", title):
            return True
        if row.get("brand") and key(v).startswith(key(row["brand"]) + " "):
            return True
    if n == "Размер перелива" and not re.search(r"размер перелива", title, re.I):
        return True
    if (
        n == "Техническое обозначение"
        and re.match(r"фланец\b", title, re.I)
        and re.fullmatch(r"тип\s+\d{2}", v, re.I)
        and re.search(r"\b" + re.escape(v) + r"\b", title, re.I)
    ):
        return False
    if n == "Техническое обозначение" and re.match(r"(?:[Qq]\w*\s*=|SDR\s*\d|RAL\s*\d)", v, re.I):
        return True
    if n in {"Модель", "Марка", "Техническое обозначение", "Серия"}:
        if re.search(r'\d\s*(?:[х×x]\d+(?:[.,]\d+)?\s*)?(?:мм\b|["″])', v, re.I):
            return True
        if (
            n == "Модель"
            and re.search(r"\d\s*[х×x]\s*\d", v, re.I)
            and not re.match("радиатор", title, re.I)
        ):
            return True
        if n == "Модель" and re.search(re.escape(v) + r'["″]', title, re.I):
            return True
        if n == "Модель" and re.search(
            r"\b(?:для (?:фильтра|рукояток|привода|насоса)|в комплекте)\b[^;]{0,48}" + re.escape(v),
            title,
            re.I,
        ):
            return True
        if (
            n == "Модель"
            and re.match(r"\d", v)
            and re.search(r"\b[A-Z]+-[A-Z]+\s+" + re.escape(v), title)
        ):
            return True
        if (
            n == "Модель"
            and re.search(r"\d", v)
            and re.search(r"\b(?:исп\.|тип)\s*$", title.split(v)[0], re.I)
        ):
            return True
        if _BAD.search(v) or re.fullmatch(
            r"(?:[№#]|No\.?)\s*\d+|[МM]\d+[-х×x]\d+(?:[.,]\d+)?", v, re.I
        ):
            return True
        if re.search(r"(?<!\w)" + re.escape(v) + r"[‐‑–.-]\w", title, re.I) and not re.search(
            r"(?<![\w./-])" + re.escape(v) + r"(?![\w./-])", title, re.I
        ):
            return True
    if (
        n == "Тип изделия"
        and not key(title).startswith(key(v).split()[0])
        and not _INSTRUMENT.match(title)
        and not re.search("термометр", title, re.I)
    ):
        return True
    if n.startswith("Резьба") and row.get("article") and key(ev) == key(row["article"]):
        return True
    if n == "Условный проход":
        if re.search(r"\b(?:DN|Ду)\s*\d+\s*[-–]\s*(?:DN|Ду)\s*\d+", title, re.I):
            return True
        if re.match(
            r"(?:кронштейн|креп[её]ж|скоба|крепление|комплект креплений|диск|электропривод)\b",
            title,
            re.I,
        ) and re.search(r"\bдля\b.+\b(?:DN|Ду)", title, re.I):
            return True
    if n == "Напряжение" and re.search(
        r"\d\s+в\s+(?:сборе|комплекте|коробке|бухте|упаковке|одном|наличии|ящике|наборе|кассете)\b",
        title,
        re.I,
    ):
        return True
    if n == "Количество секций" and not re.match("радиатор|секци|конвектор", title, re.I):
        return True
    if n == "Материал" and re.search(
        r"\bдля (?:врезки в )?" + re.escape(ev) + r"\s+труб", title, re.I
    ):
        return True
    if n in {"Модель", "Техническое обозначение", "Марка"}:
        if re.search(r"\b(?:DN|PN|Ду|Ру)\s*\d", v, re.I):
            return True
        if re.search(r"\d$", v) and re.search(
            re.escape(v) + r"\s*(?:секци[ийя]|гр\b|°|мм\b|к?Вт\b|шт\b|(?-i:[ВV])\b)", title, re.I
        ):
            return True
        if re.search(
            r"\s+(?:[A-Z]+/)?(?:PVC|ПВХ|NBR|EPDM|LoRa|Wi-?Fi|Zigbee|RS-?485|GSM)$", v, re.I
        ):
            return True
    if n in {"Модель", "Марка", "Техническое обозначение"}:
        if re.fullmatch(
            r"(?:[нН]?ПВХ|PVC|ПЭ\d*|PP(?:-(?:MD|[BRMH]))?|EPDM|NBR|[GA]\d+[,./]\d+|\d+[СC]|[A-ZА-Я]\d+[х×x]\d+)",
            v,
            re.I,
        ):
            return True
        if re.search(
            r"\b(?:для|под)\s+(?:\w+\s+){1,2}" + re.escape(v) + r"(?=\s|$)", title, re.I
        ) and re.match(r"клапан|адаптер|насадка|шар|ремкомплект", title, re.I):
            return True
        if re.search(r"\b(?:СО|CO)\s+\d+\s+" + re.escape(v), title, re.I):
            return True
    if n == "Марка стали" and re.fullmatch(r"\d+[х×x]\d{2,4}", v, re.I):
        return True
    if (
        n in {"Условный проход", "Номинальное давление"}
        and re.search(r"[\w./-]" + re.escape(ev) + r"(?!\d)", title, re.I)
        and not re.search(r"(?<![\w./-])" + re.escape(ev) + r"(?![\w./-])", title, re.I)
    ):
        return True
    if n == "Гидрозаполнение" and re.search(r"\bпод гидрозаполнение", title, re.I):
        return True
    if (
        n == "Длина"
        and re.search(r"\b(?:датчик|кабел)\w*\s+" + re.escape(ev), title, re.I)
        and not re.match("кабель|датчик", title, re.I)
    ):
        return True
    if n == "Материал":
        if re.search(
            r"(?:реш[её]тк\w*|для труб|сальник\w*|(?<!-)\bклин(?:а|ом|е)?\b)\s+" + re.escape(ev),
            title,
            re.I,
        ):
            return True
        # Составной материал шара не отменяет отдельное указание материала корпуса.
        combination = re.search(
            r"(?:чугун|сталь|силикон)\s*\+\s*(?:NBR|EPDM|резина)|PVC кабель", title, re.I
        )
        if combination and ev not in title[: combination.start()]:
            return True
    if (
        n.startswith("Резьба")
        and re.search(r"\b(?:гайка|кран-букса)\b.*" + re.escape(ev), title, re.I)
        and not re.match(r"(?:гайка|кран-букса)\b", title, re.I)
    ):
        return True
    if n.startswith("Зона действия") and (
        unit in {"мкм", "µm"} or not re.search(r"датчик|сенсор|радиус|зона действия", title, re.I)
    ):
        return True
    if n == "Номинальное давление" and not re.search(
        r"\b(?:Ру|PN|номинальное давление)\s*[:=]?\s*\d", title, re.I
    ):
        return True
    if n == "Условный проход" and re.search(r"\b(?:ду|dn)\s*\d+\s*(?:МПа|бар|кПа)\b", title, re.I):
        return True
    if n in {"Условный проход", "Номинальное давление", "Длина", "Материал", "Наружный диаметр"}:
        if (
            n == "Материал"
            and re.match(r"(?:мембрана|манжета|ниппель)\b", title, re.I)
            and re.search(r"\b(?:резина|стальной)\b", title, re.I)
        ):
            return False
        if (
            n in {"Номинальное давление", "Условный проход"}
            and re.match(r"(?:муфта|переход|тройник|адаптер)\b", title, re.I)
            and re.search(r"\b(?:под муфту грувлок|для ПЭ труб)\b", title, re.I)
        ):
            return False
        if (
            n == "Длина"
            and re.match("трос|шланг|пружина|патрубок|кабель|трубка", title, re.I)
            and re.match(r"L\s*=", ev, re.I)
        ):
            return False
        if (
            n == "Материал"
            and re.search(r"\bковкий чугун\b", title, re.I)
            and re.search("под муфту", title, re.I)
        ):
            return False
        if (
            n == "Условный проход"
            and re.match(r"дренаж\b", title, re.I)
            and len(re.findall(r"\b(?:Ду|DN)\s*\d+", title, re.I)) == 1
        ):
            return False
        # Назначение фитинга не переносит его собственные параметры на соседний прибор.
        own = re.sub(
            r"^(?:кран\s+для манометра|(?:угольник|тройник)\s+для подключения радиатора|отвод\s+(?:\(колено\)\s+)?под муфту(?=\s+(?:\d+гр\s+)?грувлок))\b",
            lambda m: " " * len(m[0]),
            title,
            flags=re.I,
        )
        own = title[: len(_COMPONENT.split(own, 1)[0])]
        if fact["evidence"] not in own and fact["evidence"] in title[len(own) :]:
            return True
    if n in {"Частота", "Напряжение"}:
        if n == "Частота" and unit not in {"гц", "hz", "кгц"}:
            return True
        if (
            n == "Напряжение"
            and re.search(r"\d\s*[-–]\s*\d+\s*[ВV]\b", title, re.I)
            and "-" not in v
            and "–" not in v
        ):
            return True
        if (
            n == "Напряжение"
            and re.search(r"(?<!\d)" + re.escape(v) + r"\s*(?:Гц|Hz)\b", title, re.I)
            and not re.search(r"(?<!\d)" + re.escape(v) + r"\s*[ВV]\b", title, re.I)
        ):
            return True
    return False
