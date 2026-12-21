# app/infrastructure/sources/fiztech/equipment.py
"""Восстановление ценовых матриц допоборудования и фурнитуры ФИЗТЕХ."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from pdfplumber.page import Page
from pdfplumber.table import Table

from .common import clean, money

type Box = tuple[float, float, float, float]
_PRICE = re.compile(r"^цена\s+без\s+ндс", re.I)
_MATERIAL = r"СтН|Ст|МС"
_ORIGIN = re.compile(r"^(Импорт|Россия)( \(под заказ\))?$", re.I)


def _tables(page: Page) -> Iterator[Table]:
    """Внешние грани не всегда нарисованы. Достраиваем по заливке шапки и линиям."""
    groups: list[list[float]] = []
    for line in sorted(page.lines, key=lambda item: item["top"]):
        if not groups or groups[-1][1] + 5 < line["top"]:
            groups.append([line["top"], line["bottom"]])
        else:
            groups[-1][1] = max(groups[-1][1], line["bottom"])
    for top, bottom in groups:
        cells = [r for r in page.rects if abs(r["top"] - top) < 2]
        if not cells:
            continue
        left = min(r["x0"] for r in cells)
        right = max(r["x1"] for r in cells)
        table = page.crop((left - 3, top - 2, right + 3, bottom + 2), strict=False).find_table(
            {
                "explicit_vertical_lines": [left, right],
                "explicit_horizontal_lines": [bottom],
                "join_tolerance": 5,
                "snap_tolerance": 3,
                "intersection_tolerance": 5,
            }
        )
        if table:
            yield table


@dataclass(frozen=True)
class Cell:
    """Одна применимость цены. Несколько исполнений могут ссылаться на общий bbox."""

    bbox: Box
    header: str
    row: str
    fields: dict[str, str]
    columns: tuple[str, ...]
    raw_price: str
    price: str | None

    def offer(self, block: str, name: str, model: str, features: dict[str, str], **extra) -> dict:
        return dict(
            name=name,
            model=model,
            features=features,
            price=self.price,
            raw_price=self.raw_price,
            bbox=self.bbox,
            header=self.header,
            row=self.row,
            block=block,
            identity={"model": model, **features},
            status="request" if self.price is None else "direct",
            **extra,
        )


def _increment(audit: dict, box: Box, raw: str, counted: set[Box]) -> str | None:
    normalized = re.sub(r"^цена\s+", "", clean(raw), flags=re.I)
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", normalized):
        normalized = normalized.replace(".", "")
    value = money(normalized)
    if box not in counted:
        counted.add(box)
        field = (
            "numeric"
            if value
            else "requests"
            if "запрос" in normalized.lower()
            else "dashes"
            if normalized
            else "missing"
        )
        audit[field] += 1
    return value


def _fields(cells: dict[Box, str], heads: dict[Box, str], label: str) -> dict[str, str]:
    fields = {}
    for box, raw in sorted(cells.items()):
        title = next((title for h, title in heads.items() if h[0] <= box[0] < h[2]), None)
        if title is None:
            raise ValueError(f"ФИЗТЕХ · колонка без шапки {clean(raw)}")
        if not raw or raw.strip() in {"-", "–", "—"}:
            continue
        key = re.sub(r"-\s+", "", title)
        if key in fields:
            if key != "Модель" or clean(fields[key]).lower() != "составные части":
                raise ValueError(f"ФИЗТЕХ · неоднозначная колонка {key}")
            fields["Состав"] = clean(fields[key])
        fields[key] = raw
    if not fields.get(label):
        raise ValueError(f"ФИЗТЕХ · нет обозначения в {cells}")
    return fields


def _columns(path: dict[Box, str], box: Box, root: Box, value: str | None) -> tuple[str, ...]:
    """Шапка относится к ячейке только при полном перекрытии её ширины."""
    bounds = root[1]
    result = []
    for h, title in sorted(path.items(), key=lambda item: item[0][1]):
        if h[0] >= box[2] or h[2] <= box[0]:
            continue
        if h[0] > box[0] or h[2] < box[2]:
            if value is not None:
                raise ValueError(f"ФИЗТЕХ · неоднозначная цена под {title}")
            continue
        if not title or h[1] != bounds:
            raise ValueError(f"ФИЗТЕХ · нарушены границы шапки {title}")
        result.append(title)
        bounds = h[3]
    return tuple(result)


def _check_span(boxes: Iterable[Box], left: float, right: float) -> None:
    cursor = left
    for box in sorted(boxes):
        if box[0] != cursor:
            raise ValueError("ФИЗТЕХ · нарушены границы ячеек")
        cursor = box[2]
    if cursor != right:
        raise ValueError("ФИЗТЕХ · неполная строка таблицы")


def _matrix(table: Table, audit: dict) -> Iterator[Cell]:
    cells = {
        box: raw or ""
        for r, texts in zip(table.rows, table.extract(), strict=True)
        for box, raw in zip(r.cells, texts, strict=True)
        if box
    }
    left, top, right, bottom = table.bbox
    roots = [box for box, raw in cells.items() if box[1] == top and _PRICE.match(clean(raw))]
    if len(roots) != 1:
        raise ValueError("ФИЗТЕХ · не определены границы цен")
    root = roots[0]
    if root[2] < right:
        rest = [
            clean(raw).lower() for box, raw in cells.items() if box[1] == top and box[0] >= root[2]
        ]
        if not rest or any(not item.startswith("ваша цена") for item in rest):
            raise ValueError("ФИЗТЕХ · неизвестный столбец после цены")
    heads = {
        box: clean(raw).capitalize()
        for box, raw in cells.items()
        if box[1] == top and box[0] < root[0]
    }
    if not heads:
        raise ValueError("ФИЗТЕХ · отсутствуют характеристики таблицы")
    label = next(iter(heads.values()))
    if label not in {"Модель", "Название", "Наименование комплектующих"}:
        raise ValueError(f"ФИЗТЕХ · неизвестная таблица {label}")
    first = next(iter(heads))[3]
    path = {
        box: clean(raw)
        for box, raw in cells.items()
        if box[1] < first and root[0] <= box[0] < root[2]
    }
    body = {box: raw for box, raw in cells.items() if box[1] >= first and box[0] < root[2]}
    counts: set[Box] = set()
    if not body or any(h[3] != first for h in heads):
        raise ValueError("ФИЗТЕХ · повреждена шапка цен")
    _check_span(heads, left, root[0])
    leaves = [h for h in path if h[3] == first]
    _check_span(leaves, root[0], root[2])
    paths = [_columns(path, h, root, "") for h in leaves]
    if len(set(paths)) != len(paths):
        raise ValueError("ФИЗТЕХ · повтор столбца цены")
    for y in sorted({b[1] for b in body}):
        active = {b: body[b] for b in sorted(body) if b[1] <= y < b[3]}
        _check_span(active, left, root[2])
        desc = {b: v for b, v in active.items() if b[0] < root[0]}
        prices = {b: v for b, v in active.items() if b[0] >= root[0]}
        _check_span(desc, left, root[0])
        _check_span(prices, root[0], root[2])
        # Подзаголовок перед следующей серией кранов внутри объединённого интервала.
        if clean(desc[min(desc)]) == "Кран трехходовой" and all(b[1] < y for b in prices):
            continue
        fields = _fields(desc, heads, label)
        seen = set()
        for box, raw in sorted(prices.items()):
            value = _increment(audit, box, raw, counts)
            columns = _columns(path, box, root, value)
            if value is None and "запрос" not in raw.lower():
                continue
            if not columns or columns in seen:
                raise ValueError("ФИЗТЕХ · нет однозначной колонки цены")
            seen.add(columns)
            yield Cell(
                box,
                " | ".join((*heads.values(), *columns)),
                " | ".join(clean(v) for v in desc.values()),
                fields,
                columns,
                raw,
                value,
            )
    if counts != {b for b in body if b[0] >= root[0]} or max(b[3] for b in counts) != bottom:
        raise ValueError("ФИЗТЕХ · не все цены разобраны")


def price_tables(page: Page, tables: Iterable[Table]) -> Iterator[tuple[str, list[Cell]]]:
    """Сверка с отдельным проходом по словам охватывает и потерянные таблицы."""
    lines = page.extract_text_lines(return_chars=False)
    all_words = page.extract_words()
    words = [word for word in all_words if word["text"].lower() == "цена"]
    markers = [
        word
        for word in words
        if any(
            re.match("без", after["text"], re.I)
            and abs(after["top"] - word["top"]) < 3
            and 0 <= after["x0"] - word["x1"] < 8
            for after in all_words
        )
        and not any(
            before["text"].lower() == "ваша"
            and abs(before["top"] - word["top"]) < 3
            and 0 <= word["x0"] - before["x1"] < 8
            for before in all_words
        )
    ]
    counts = dict(tables=0, numeric=0, missing=0, dashes=0, requests=0, unparsed=0)
    page.fiztech_audit = dict(counts, blocks=[])
    for table in tables:
        titles = table.extract()[0]
        if not any(_PRICE.match(clean(v)) for v in titles):
            continue
        x, y, x1, y1 = table.bbox
        matches = [w for w in markers if x <= w["x0"] < x1 and y <= w["top"] < y1]
        if len(matches) != 1:
            raise ValueError("ФИЗТЕХ · нет независимого подтверждения границ прайса")
        markers.remove(matches[0])
        heading = next((clean(line["text"]) for line in reversed(lines) if line["bottom"] < y), "")
        audit = {**counts, "tables": 1}
        cells = list(_matrix(table, audit))
        if not cells:
            raise ValueError(f"ФИЗТЕХ · таблица без цен {heading}")
        page.fiztech_audit["blocks"].append(dict(audit, block=heading, bbox=table.bbox))
        for key in counts:
            page.fiztech_audit[key] += audit[key]
        yield heading, cells
    if markers:
        raise ValueError(f"ФИЗТЕХ · пропущено таблиц {len(markers)}")


def _conditional(raw: str, material: str) -> str:
    """Отбираем ограничения только для материала текущего столбца."""
    result = []
    for part in raw.splitlines():
        item = clean(part)
        prefix = re.fullmatch(rf"({_MATERIAL})\s*[-–]\s*(.+)", item)
        suffix = re.fullmatch(rf"(.+?)\s*\((({_MATERIAL})(?:,\s*(?:{_MATERIAL}))*)\)", item)
        if prefix:
            if prefix[1] == material:
                result.append(prefix[2])
        elif suffix:
            if material in re.split(r",\s*", suffix[2]):
                result.append(suffix[1])
        else:
            result.append(item)
    return "; ".join(result)


def characteristics(cell: Cell) -> dict[str, str]:
    result = {}
    for title in cell.columns[1:]:
        if re.fullmatch(_MATERIAL, title):
            result["Материал"] = title
        elif re.fullmatch(r"DN\d+(?:/\d+)?", title):
            result["DN"] = title
        elif re.fullmatch(r"\*\d+", title):
            result["Размер отвода"] = title
        else:
            raise ValueError(f"ФИЗТЕХ · неизвестный столбец {title}")
    inline = re.search(rf"\s({_MATERIAL})$", cell.columns[0])
    if inline:
        result["Материал"] = inline[1]
    for key, raw in cell.fields.items():
        if key in {"Модель", "Название"}:
            continue
        key = key.replace("Масимальная", "Максимальная")
        value = clean(raw)
        if key == "Материал/ d корпуса":
            key = "Диаметр корпуса" if value.startswith("d.") else "Материал"
        if key.startswith("Диаметр мембраны"):
            key = "Доступные значения · " + key
        if key.startswith("Максимальное давление, температура"):
            pressure, _, temperature = value.partition(" до ")
            if not temperature:
                raise ValueError(f"ФИЗТЕХ · нет температуры в {value}")
            result["Максимальное давление"] = pressure
            key, value = "Максимальная температура рабочей среды", "до " + temperature
        if "Материал" in result and re.search(rf"(?:^|\()({_MATERIAL})(?:\s*[-–]|,|\))", raw, re.M):
            value = _conditional(raw, result["Материал"])
            if not value and key != "Исключения":
                raise ValueError(f"ФИЗТЕХ · нет условия {key} для {result['Материал']}")
        if key in result and result[key] != value:
            raise ValueError(f"ФИЗТЕХ · противоречие для {key}")
        if value:
            result[key] = value
    return result


_FAMILY = {
    "РМ": "Разделитель сред мембранный",
    "Оф": "Отвод для охлаждения",
    "ОХ": "Охладитель радиаторный",
    "УЗП": "Устройство защиты от перегрузки",
    "БКН": "Блок клапанный игольчатый",
    "КИ": "Клапан игольчатый",
    "КТ": "Кран трёхходовой",
    "11б": "Кран трёхходовой",
    "ДУ": "Демпфирующее устройство",
    "Пр": "Переходник",
    "БП": "Бобышка",
}


def _item(cell: Cell, origin: str, notes: list[str]) -> dict:
    desc = clean(cell.fields["Модель"]).replace("- ", "-").removesuffix("*")
    membrane = re.search(r"РМ-ПФК?", desc)
    model = membrane[0] if membrane else desc
    block = next((v for k, v in _FAMILY.items() if model.startswith(k)), None)
    if not block:
        raise ValueError(f"ФИЗТЕХ · неизвестное оборудование {desc}")
    features = {"Тип изделия": block, **characteristics(cell)}
    if membrane:
        if "DN" not in features:
            raise ValueError(f"ФИЗТЕХ · нет DN для {desc}")
        features["Состав"] = desc
    if origin:
        features["Происхождение"] = origin.split(" (")[0]
        if "под заказ" in origin:
            features["Условия поставки"] = "под заказ"
    if model == "Пр" and (threads := features.get("Варианты присоединения")):
        sides = re.fullmatch(r"((?:внеш|внутр)\.\s*\S+)\s*[-–]\s*((?:внеш|внутр)\.\s*\S+)", threads)
        if not sides:
            raise ValueError(f"ФИЗТЕХ · неизвестный переходник {threads}")
        features["Резьба 1"] = sides[1]
        features["Резьба 2"] = sides[2]
    selected = [
        features[k]
        for k in (
            "DN",
            "Исполнение",
            "Длина, мм",
            "Исполнение канала подачи рабочей среды",
            "Материал",
            "Размер отвода",
        )
        if k in features
    ]
    if threshold := features.get("Диапазон срабатывания клапана, bar"):
        selected.append(f"{threshold} bar")
    if model.startswith("БКН"):
        selected.append(features["Присоединение к процессу"])
    if model == "Пр" and "Резьба 1" in features:
        selected.append(f"{features['Резьба 1']} → {features['Резьба 2']}")
    if origin:
        selected.append(origin)
    name = ", ".join([desc if membrane else f"{block} {model}", *selected])
    if model.startswith("РМ"):
        note = [
            v
            for v in notes
            if "разделител" in v or (cell.fields["Модель"].endswith("*") and v.startswith("*"))
        ]
    elif re.search(r"НДС1|руб\.1", cell.columns[0]):
        note = [v for v in notes if re.match(r"1\s*[-–]", v)]
    else:
        note = []
    return cell.offer(block, name, model, features, notes="\n".join(note))


def parse(page: Page) -> list[dict]:
    notes = [
        clean(line["text"])
        for line in page.extract_text_lines(return_chars=False)
        if "сочленени" in line["text"].lower()
    ]
    result = []
    origin = ""
    for heading, cells in price_tables(page, _tables(page)):
        if _ORIGIN.fullmatch(heading):
            origin = heading.capitalize()
        elif not heading.startswith("Разделители сред мембранные"):
            origin = ""
        for cell in cells:
            result.append(_item(cell, origin, notes))
        page.fiztech_audit["blocks"][-1]["block"] = clean(f"{result[-1]['block']} {origin}")
    return result
