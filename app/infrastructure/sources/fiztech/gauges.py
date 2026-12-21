# app/infrastructure/sources/fiztech/gauges.py
"""Матрицы приборов давления ФИЗТЕХ. Связи восстанавливаются по границам ячеек."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

from pdfplumber.page import Page
from pdfplumber.table import Table

from .common import clean, money

Box = tuple[float, float, float, float]
PRICE = "цена без ндс, руб."
PERSONAL = "ваша цена"
DIRECTION = {"РШ": "радиальный", "ОШ": "осевой"}
DIAMETER = "номинальный диаметр корпуса"
RANGE = "пределы измеряемого давления"
ACCURACY = "класс точности"
STEM = "монтажная длина штока"
RIGHT = "значение дифференциала правого канала, бар"
RELAY = {
    "присоединение",
    "диапазон задаваемой уставки давления, бар",
    "диапазон задания дифференциала, бар",
    "максимальное рабочее давление, бар",
    "номинальное давление pn, бар",
}
CAPILLARY = {
    "материал",
    "резьбовое присоединение к процессу - к оборудованию",
    "монтажная длина, м",
    "максимальное давление, мпа",
}
VALVE = {"исполнение", "присоединение к процессу"}
PRICE_LABEL = re.compile(r"цена\s+без\s+ндс", re.I)


@dataclass
class Header:
    columns: dict[str, int]
    prices: dict[str, int]
    text: str
    title: str
    description: dict[str, str]
    bounds: list[float]
    height: float
    count: int = 0


def _label(value: str | None) -> str:
    # В оригинале есть опечатки и переносы внутри слова.
    return (
        clean(value)
        .lower()
        .replace("диффе- ренциала", "дифференциала")
        .replace("дифдренциала", "дифференциала")
        .replace("мнтажная", "монтажная")
    )


def _bounds(table: Table) -> list[float]:
    return [c.bbox[0] for c in table.columns] + [table.bbox[2]]


def _heading(table: Table, grid: list, title: str, props: dict) -> Header:
    labels = [_label(s) for s in grid[0]]
    cols = {k: i for i, k in enumerate(labels) if k}
    if not title or not {PRICE, PERSONAL, "модель"} <= cols.keys():
        raise ValueError(f"ФИЗТЕХ · неизвестная шапка или раздел: {labels}")
    keys = cols.keys() - {PRICE, PERSONAL, "модель"}
    prices = {"": cols[PRICE]}
    depth = 1
    if DIAMETER in keys:
        core = {DIAMETER, RANGE, "резьба"}
        if keys not in (core, core | {ACCURACY}, core | {STEM}) or len(grid) < 2:
            raise ValueError(f"ФИЗТЕХ · изменены столбцы манометров: {labels}")
        if ("Корректор нуля" in props and ACCURACY not in keys) or (
            "ТЕРМОМАНОМЕТР" in title and STEM not in keys
        ):
            raise ValueError(f"ФИЗТЕХ · утрачен столбец исполнения: {labels}")
        parent = table.rows[0].cells[cols[PRICE]]
        prices = {}
        for i, text in enumerate(grid[1]):
            cell = table.rows[1].cells[i]
            if cell:
                token = clean(text).upper()
                if (
                    token not in DIRECTION
                    or not parent
                    or not (parent[0] <= cell[0] < cell[2] <= parent[2])
                ):
                    raise ValueError("ФИЗТЕХ · штуцер вне заголовка цены без НДС")
                prices[token] = i
        if prices.keys() != DIRECTION.keys():
            raise ValueError("ФИЗТЕХ · не подтверждена пара столбцов РШ и ОШ")
        depth = 2
    elif keys not in (RELAY, RELAY | {RIGHT}, VALVE, CAPILLARY):
        raise ValueError(f"ФИЗТЕХ · неизвестный состав шапки: {labels}")
    elif "ДВОЙНОЕ" in title and RIGHT not in keys:
        raise ValueError("ФИЗТЕХ · утрачен столбец правого канала")
    if len(cols) + len(prices) - 1 != len(labels):
        raise ValueError("ФИЗТЕХ · дубли или пустые столбцы в шапке")
    raw = " / ".join(" | ".join(clean(x) for x in row) for row in grid[:depth])
    return Header(
        {k: cols[k] for k in cols if k not in (PRICE, PERSONAL)},
        prices,
        raw,
        title,
        props,
        _bounds(table),
        table.rows[0].bbox[3] - table.bbox[1],
    )


def _body(table: Table, grid: list, h: Header, start: int) -> Iterator[tuple]:
    """Заполнить только доказанные объединения. Пустая ячейка прерывает группу."""
    bounds = _bounds(table)
    if len(bounds) != len(h.bounds) or any(
        abs(x - y) > 2 for x, y in zip(bounds, h.bounds, strict=True)
    ):
        raise ValueError(f"ФИЗТЕХ · смещены столбцы продолжения таблицы {h.title}")
    active: dict[int, tuple[str, Box]] = {}
    rows = table.rows
    tops = [row.bbox[1] for row in rows] + [table.bbox[3]]
    for i in range(start, len(rows)):
        for j in (*h.columns.values(), *h.prices.values()):
            cell = rows[i].cells[j]
            if cell:
                if cell[0] != bounds[j] or cell[2] != bounds[j + 1]:
                    raise ValueError(f"ФИЗТЕХ · неоднозначное объединение {cell}")
                active[j] = clean(grid[i][j]), cell
            if j not in active or active[j][1][3] < tops[i + 1]:
                raise ValueError(f"ФИЗТЕХ · отсутствует граница ячейки {h.title}, {i}, {j}")
        fields = {k: active[j][0] for k, j in h.columns.items()}
        if not all(fields.values()):
            raise ValueError(f"ФИЗТЕХ · пустой признак исполнения {fields}")
        raw = " | ".join(fields.values())
        if RIGHT in fields:
            j = h.columns["присоединение"]
            thread, span = active[j]
            indices = [k for k in range(start, len(rows)) if span[1] <= tops[k] < span[3]]
            if len(thread.split()) != len(indices):
                raise ValueError(f"ФИЗТЕХ · неясная связь резьб с правым каналом {raw}")
            fields["присоединение"] = thread.split()[indices.index(i)]
        yield fields, raw, {k: active[j] for k, j in h.prices.items()}


def _description(lines: list[dict]) -> tuple[str, dict[str, str]]:
    titles = []
    props: dict[str, str] = {}
    key = ""
    for pos, line in enumerate(lines):
        chars = line["chars"]
        if chars[0]["size"] > 10:
            if not line["text"].startswith(("С ЭТИМИ", "Дополнительные", "Рекомендации")):
                titles.append(clean(line["text"]))
            continue
        # Отделить соседнюю колонку свойств или выноску к иллюстрации.
        parts = [""]
        for i, ch in enumerate(chars):
            gap = ch["x0"] - chars[i - 1]["x1"] if i else 0
            if gap > ch["size"] * 2:
                parts.append("")
            elif gap > ch["size"] * 0.15:
                parts[-1] += " "
            parts[-1] += ch["text"]
        for part in parts if len(parts) > 1 else [line["text"]]:
            if part.startswith("Внешний корректор на стрелке"):
                props["Корректор"] = clean(part)
                continue
            name, _, value = clean(part).partition(":")
            if value and not name.startswith(("Рекомендации", "ЗИП")):
                if name.startswith("и влажности") and pos:
                    name = clean(lines[pos - 1]["text"] + " " + name)
                key = name
                props[key] = clean(value)
            elif key and (props[key].endswith((";", ",", "|")) or part.startswith("(")):
                props[key] += " " + clean(part)
    return " · ".join(titles), props


def _pressure_option(text: str, pressure: str) -> str:
    """Выбрать материал или класс для указанного производителем верхнего предела."""
    matches = re.findall(r"(\d+(?:,\d+)?)\s*([кМ])Па", pressure)
    if not matches:
        raise ValueError(f"ФИЗТЕХ · не подтверждён предел для {text}")
    maximum = max(
        Decimal(v.replace(",", ".")) / (1000 if unit == "к" else 1) for v, unit in matches
    )
    if " - " in text and "(" not in text:
        value, limits = text.split(" - ", 1)
        return value if maximum in map(Decimal, re.findall(r"\d+", limits)) else ""
    for spec in text.split("; "):
        condition = re.fullmatch(r"(.+?) \((?:от (-?\d+) )?до (\d+) МПа\)", spec)
        if condition and Decimal(condition[2] or 0) <= maximum <= Decimal(condition[3]):
            return condition[1]
    raise ValueError(f"ФИЗТЕХ · не определён материал для {pressure}: {text}")


def _conditional(text: str, diameter: str, ip: str, pressure: str, model: str) -> str:
    """Условия в описаниях бывают до или после значения, в том числе с IP."""
    selected, fallback = [], []
    for item in map(str.strip, text.split("|")):
        match = re.search(r"(?:для )?d\.\s*(\d+(?:,\s*\d+)*)(?:\s+(IP\d+))?", item)
        if match:
            # Вариант «d. 63 IP54, d. 100, 160» ограничен по IP только для 63.
            if any(
                diameter in re.split(r",\s*", sizes) and (not seal or seal == ip)
                for sizes, seal in re.findall(r"d\.\s*(\d+(?:,\s*\d+)*)(?:\s+(IP\d+))?", item)
            ):
                selected.append((item[: match.start()] or item[match.end() :]).strip(" -"))
        elif re.search(r" - \d+(?:; \d+)* МПа$|\(от -?\d+ до \d+ МПа\)", item):
            if option := _pressure_option(item, pressure):
                selected.append(option)
        elif " - БКН" in item or " - МП" in item:
            value, options = item.split(" - ", 1)
            if any(
                model == s or model.startswith(s + " ") for s in options.rstrip(")").split(", ")
            ):
                selected.append(value)
        elif item:
            fallback.append(item)
    return " | ".join(selected or fallback)


def _properties(h: Header, fields: dict, model: str) -> dict[str, str]:
    diameter = fields.get(DIAMETER, "").split(" ")[0]
    explicit = re.search(r"IP\d+", fields.get(DIAMETER, "") + " " + h.title)
    ip = explicit[0] if explicit else ""
    props: dict[str, str] = {}
    common = dict(h.description)
    if ACCURACY in fields:
        common["Класс точности"] = fields[ACCURACY].replace(" ", " | ")
    for name, info in common.items():
        value = _conditional(info, diameter, ip, fields.get(RANGE, ""), model)
        if name in ("Степень IP", "Степень защиты корпуса реле"):
            name = "Степень защиты"
            value = ip or value
        if not value:
            continue
        if "*" in value:
            parts = re.split(r" \| |/|, (?=[А-Яа-я])", value)
            options = [s.replace("*", "") for s in parts if "*" in s]
            normal = [s for s in parts if "*" not in s]
            props[f"{name} (под заказ)"] = " | ".join(options)
            value = " | ".join(normal)
        if value:
            props[name + (" (варианты)" if "|" in value else "")] = value
    return props


def _gauge(fields: dict, props: dict, model: str, direction: str, h: Header) -> str:
    pressure = fields[RANGE]
    kind = "Манометр"
    if ":" in pressure:
        prefix, pressure = map(str.strip, pressure.split(":", 1))
        gas = re.fullmatch(r"(.+) \((.+) корпус\)", prefix)
        if gas:
            props["Измеряемая среда"], props["Цвет корпуса"] = gas.groups()
            kind = "Манометр сварочный"
        else:
            kind = prefix.removesuffix("ы")
    if not re.search(r"(?:к|М)Па|стандартному ряду", pressure):
        raise ValueError(f"ФИЗТЕХ · неясные пределы давления {pressure}")
    if pressure.startswith(("-", "−", "–", "—")):
        kind = "Вакуумметр" if re.search(r"[-−–—]\s*0 кПа$", pressure) else "Мановакуумметр"
    if re.search(r"…|\.\.\.", pressure):
        props["Задание пределов"] = "ряд верхних пределов"
    props["Вид давления"] = {
        "Вакуумметр": "вакуумметрическое",
        "Мановакуумметр": "вакуумметрическое и избыточное",
        "Тягомер": "разрежение",
        "Тягонапоромер": "разрежение и избыточное",
    }.get(kind, "избыточное")
    if "ТЕРМОМАНОМЕТР" in h.title:
        kind = "Термоманометр"
    if re.match(r"Д[АВМ]\s*20(?:05|10)ф", model):
        kind += " электроконтактный"
    if "АММИАЧНЫЕ" in h.title:
        props["Измеряемая среда"] = "аммиак"
    diameter = fields[DIAMETER].split(" ")[0]
    if not diameter.isdecimal():
        raise ValueError(f"ФИЗТЕХ · неизвестный диаметр {diameter}")
    props.update(
        {
            "Тип изделия": kind,
            "Исполнение": h.title,
            "Диаметр корпуса": diameter + " мм",
            "Пределы измеряемого давления": pressure,
            "Расположение штуцера": direction,
            "Штуцер": DIRECTION[direction],
        }
    )
    threads = fields["резьба"].split()
    normal = [t for t in threads if not t.endswith("*")]
    if normal:
        props["Резьба" if len(normal) == 1 else "Резьба (варианты)"] = " | ".join(normal)
    if "*" in fields["резьба"]:
        props["Резьба под заказ"] = " | ".join(t.rstrip("*") for t in threads if t.endswith("*"))
    if STEM in fields:
        props["Монтажная длина штока"] = fields[STEM]
    accuracy = props.get("Класс точности")
    parts = [
        f"{kind} {model}",
        "Ø" + props["Диаметр корпуса"],
        props.get("Степень защиты"),
        props.get("Измеряемая среда"),
        pressure,
        fields.get(STEM),
        direction,
        "кл. " + accuracy if accuracy else None,
        props.get("Корректор нуля"),
    ]
    return ", ".join(filter(None, parts))


def _accessory(fields: dict, props: dict, model: str) -> str:
    if "присоединение" in fields:
        kind = "Реле давления"
    elif "исполнение" in fields:
        kind = "Блок клапанный игольчатый"
    else:
        kind = "Капиллярная трубка"
    props["Тип изделия"] = kind
    parts = []
    for key, value in sorted(fields.items()):
        if key == "модель":
            continue
        key, _, unit = key.replace("мпа", "МПа").replace(" pn", " PN").partition(", ")
        name = key[0].upper() + key[1:]
        if name == "Материал" and name in props:
            name = "Код материала"
        props[name] = clean(f"{value} {unit}")
        if key.startswith(("максимальное", "номинальное", "материал")):
            continue
        prefix = ""
        if "дифференциал" in key:
            prefix = "правый канал " if "правого" in key else "дифференциал "
        parts.append(prefix + props[name])
    return f"{kind} {model}, " + ", ".join(parts)


def _contacts(page: Page) -> str:
    """Общее условие электроконтактных приборов в начале соответствующего раздела."""
    for source in reversed(page.pdf.pages[: page.page_number]):
        text = source.extract_text()
        if "контактная группа" in text.lower():
            m = re.search(r"По умолчанию используется Исполнение [IVX]+\. Под заказ[^.]+\.", text)
            if m:
                return m[0]
    return ""


def _offers(
    h: Header, fields: dict, row: str, prices: dict, notes: str, audit: dict, seen: set
) -> Iterator[dict]:
    models = re.split(r",\s+(?=[А-Я])", fields["модель"])
    for direction, (raw, box) in prices.items():
        amount = money(raw)
        request = "запрос" in raw.lower()
        if box not in seen:
            seen.add(box)
            key = "numeric" if amount else "requests" if request else "dashes" if raw else "missing"
            audit[key] += 1
        if not amount and not request:
            continue
        for token in models:
            model = re.sub(r"\s+РШ;\s*ОШ$", "", token).replace("*", "").strip()
            props = _properties(h, fields, model)
            if direction:
                name = _gauge(fields, props, model, direction, h)
            else:
                name = _accessory(fields, props, model)
            if "*" in token and "под заказ" in notes.lower():
                props["Условие изготовления"] = "под заказ"
            h.count += 1
            identity = {k: re.sub(r"\*(?=\s|$)", "", v) for k, v in fields.items() if k != "модель"}
            identity.update(model=model, direction=direction, section=h.title)
            for k in ("Степень защиты", "Класс точности", "Корректор нуля"):
                if props.get(k):
                    identity[k] = props[k]
            yield dict(
                name=name,
                model=model,
                features=props,
                block=h.title,
                identity=identity,
                price=amount,
                status="request" if request else "direct",
                bbox=box,
                header=clean(h.text + " → " + PRICE + " " + direction),
                row=f"{row} | {raw}",
                notes=notes,
                common="\n".join(f"{k}: {v}" for k, v in h.description.items()),
            )


def _notes(lines: list[dict], top: float, title: str) -> str:
    """Общая сноска страницы и пояснения, относящиеся именно к этому блоку."""
    notes = []
    after = True
    for line in lines:
        text = line["text"]
        if text.startswith("*"):
            notes.append(text)
        if line["top"] <= top:
            continue
        if line["chars"][0]["size"] > 10:
            after = False
        if not after:
            continue
        if "ГИДРОЗАПОЛНЕНИЯ" in title and text.startswith("Гидрозаполнение возможно"):
            notes.append(text)
        elif text.startswith("ЗИП:") or re.search(r" - \d+ шт\.?$", text):
            notes.append(text)
    return "\n".join(notes)


def parse(page: Page) -> list[dict]:
    """Сверить текстовые шапки с сеткой и разобрать только подтверждённые группы."""
    text = page.extract_text()
    expected = len(PRICE_LABEL.findall(text))
    if not expected:
        if re.search(r"ваша\s+цена|РШ\s+ОШ", text, re.I) and "модель" in text.lower():
            raise ValueError("ФИЗТЕХ · утрачена шапка цен приборов давления")
        return []
    audit = page.fiztech_audit = dict(
        tables=0, numeric=0, missing=0, dashes=0, requests=0, unparsed=0
    )
    lines = page.extract_text_lines(y_tolerance=2)
    notes = ""
    correction = re.search(r"точного измерения (без|с) корректор", text, re.I)
    result: list[dict] = []
    seen: set[Box] = set()
    bottom = page.bbox[1]
    h = None
    for table in page.find_tables():
        grid = table.extract()
        top = table.bbox[1]
        before = [line for line in lines if bottom <= line["top"] < top]
        start = 0
        if any(PRICE_LABEL.search(clean(s)) for s in grid[0]):
            if h and not h.count:
                raise ValueError(f"ФИЗТЕХ · отсутствуют строки раздела {h.title}")
            title, props = _description(before)
            keys = {_label(s) for s in grid[0]}
            if h and not title and VALVE <= keys and VALVE <= h.columns.keys():
                title, props = h.title, h.description
            if h and "КЛЕММНАЯ КОЛОДКА" in h.title and "КЛЕММНАЯ КОЛОДКА" in title and not props:
                props = dict(h.description)
            if not props:
                raise ValueError(f"ФИЗТЕХ · нет описания блока {title}")
            if correction and DIAMETER in keys:
                props["Корректор нуля"] = (
                    "без корректора" if correction[1].lower() == "без" else "с корректором"
                )
            h = _heading(table, grid, title, props)
            notes = _notes(lines, top, title)
            audit["tables"] += 1
            section = dict(
                tables=1,
                numeric=0,
                missing=0,
                dashes=0,
                requests=0,
                unparsed=0,
                block=title,
                bbox=table.bbox,
            )
            audit.setdefault("blocks", []).append(section)
            start = len(h.prices)
        elif 2 <= len(grid[0]) <= 4 and (
            clean(grid[0][0]).startswith("Сочленение с") or clean(grid[0][1]).startswith("d.")
        ):
            # Таблицы доплат не задают цену самостоятельного прибора.
            audit.setdefault("options", []).append(grid)
            bottom = max(bottom, table.bbox[3])
            continue
        elif not h or before or not 0 <= top - bottom <= h.height:
            raise ValueError(f"ФИЗТЕХ · неподтверждённое продолжение: {grid[0]}")
        for fields, row, prices in _body(table, grid, h, start):
            result.extend(_offers(h, fields, row, prices, notes, section, seen))
        section["bbox"] = (*section["bbox"][:3], table.bbox[3])
        bottom = table.bbox[3]
    for metric in ("numeric", "missing", "dashes", "requests", "unparsed"):
        audit[metric] = sum(sec[metric] for sec in audit.get("blocks", []))
    if audit["tables"] != expected or not h or not h.count or not result:
        raise ValueError("ФИЗТЕХ · не все цены приборов давления связаны с таблицами")
    electric = [x for x in result if "электроконтактный" in x["features"]["Тип изделия"]]
    if electric and (note := _contacts(page)):
        contacts = re.findall(r"\b[IVX]+\b", note)
        for item in electric:
            item["notes"] = clean(item["notes"] + " " + note)
            item["features"]["Контактная группа"] = contacts[0]
            item["features"]["Контактная группа (под заказ)"] = ", ".join(contacts[1:])
            item["identity"]["Контактная группа"] = contacts[0]
    return result
