# app/infrastructure/sources/fiztech/thermometers.py
"""Ценовые матрицы термометров Физтех и локальные условия конкретного блока."""

import re
from decimal import Decimal
from statistics import median

from pdfplumber.page import Page
from pdfplumber.table import Table
from pdfplumber.utils import extract_text

from .common import clean, money

_STEMS = {"ОШ": "осевой", "РШ": "радиальный", "УШ": "универсальный"}
_MODEL = r"ТБф-\d+Н?"
_PRICE = "цена без НДС"
_ZERO = Decimal(0)
_MARK = re.compile(r"\s*\[(\d+)\]")


def _require(ok, reason: str) -> None:
    if not ok:
        raise ValueError(f"ФИЗТЕХ · термометры · {reason}")


def _text(page: Page, bbox: tuple, *, marked=False) -> str:
    """Отмечаем верхний индекс по кеглю и базовой линии, дубль белой метки читаем один раз."""
    x0, top, x1, bottom = bbox
    chars = [
        c
        for c in page.chars
        if x0 <= (c["x0"] + c["x1"]) / 2 < x1 and top <= (c["top"] + c["bottom"]) / 2 < bottom
    ]
    if not marked or not chars:
        return extract_text(chars)
    size = median(c["size"] for c in chars)
    large = [c for c in chars if c["size"] >= size * 0.75 or not c["text"].isdecimal()]
    marks = []
    for c in chars:
        if c["size"] >= size * 0.75 or not c["text"].isdecimal():
            continue
        if not any(
            0 <= c["x0"] - b["x1"] + size * 0.2 < size
            and abs(c["top"] - b["top"]) < size * 0.45
            and c["bottom"] < b["bottom"] - size * 0.15
            for b in large
        ):
            large.append(c)
            continue
        for i, old in enumerate(marks):
            if abs(old["x0"] - c["x0"]) + abs(old["top"] - c["top"]) < size * 0.65:
                if c["non_stroking_color"] == (1, 1, 1):
                    marks[i] = c
                break
        else:
            marks.append(c)
    return extract_text(large + [dict(c, text=f"[{c['text']}]") for c in marks])


def _references(page: Page) -> dict:
    """Описание пары моделей общее для нескольких классов IP, таблицу шкал ищем по заголовку."""
    doc = page.pdf
    if hasattr(doc, "_thermometer_ref"):
        return doc._thermometer_ref
    ref = {"connections": {}, "scales": [], "sections": {}, "liquid": {}, "orientations": {}}
    for p in doc.pages:
        txt = p.extract_text()
        if "Тип присоединения:" in txt:
            title = txt.partition("Тип присоединения:")[0]
            for model in re.findall(_MODEL, title):
                ref["sections"][model] = (title.split("ТБф")[0].strip(), p.page_number)
                found = re.search(rf"{model}\s+-\s+([^\n]+резьба[^\n]*)", txt)
                if found:
                    ref["connections"][model] = found[1]
                elif "без резьбы на штоке" in txt:
                    ref["connections"][model] = (
                        txt.split("Тип присоединения:")[1].splitlines()[0].strip()
                    )
        if "Материал гильзы" in txt and "ТЖф" in txt:
            for label, key in re.findall(r"(Латунь|Нержавеющая сталь)\s*-\s*(\d)", txt):
                ref["liquid"][key] = label.lower()
            for label, key in re.findall(r"(Прямое|Угловое)\s*-\s*(\d)", txt):
                ref["orientations"][key] = label.lower()
        if re.search(r"ТАБЛИЦА\s+№\s*\d+.+ДИАПАЗОНА ПОКАЗАНИЙ", txt):
            for table in p.find_tables():
                grid = table.extract()
                if len(grid) < 3 or "измерений" not in (grid[0][1] or ""):
                    continue
                classes = [s.removeprefix("кт. ") for s in grid[1][2:]]
                for scale, measurement, *ticks in grid[2:]:
                    ref["scales"].append(
                        dict(
                            indication=scale,
                            measurement=measurement,
                            divisions_and_step=dict(zip(classes, ticks, strict=True)),
                        )
                    )
                ref["scale_page"] = p.page_number
    doc._thermometer_ref = ref
    return ref


def _notes(page: Page, bottom: float, limit: float) -> dict:
    """У соседних примечаний одинаковая базовая линия. Разделяем их по рамкам."""
    notes = {}
    for rect in page.curves + page.rects:
        if not (
            bottom <= rect["top"] < rect["bottom"] <= limit and rect["width"] > page.width * 0.3
        ):
            continue
        text = clean(
            _text(page, (rect["x0"], rect["top"], rect["x1"], rect["bottom"])).replace("-\n", "")
        )
        marker = re.match(r"(\d+)\s*[-–]", text)
        key = (
            marker[1]
            if marker
            else next((k for k in ("ВАЖНО", "*", "Стоимость ТБф") if text.startswith(k)), None)
        )
        if key:
            _require(notes.setdefault(key, text) == text, f"противоречивое примечание {key}")
    return notes


def _price(raw: str, audit: dict) -> tuple[str | None, str]:
    text = clean(raw)
    if not text:
        status = "missing"
    elif text in ("–", "-", "—", "−"):
        status = "dashes"
    elif text.casefold() == "по запросу":
        status = "requests"
    else:
        status = "numeric"
    amount = money(text) if status == "numeric" else None
    _require(status != "numeric" or amount, f"неизвестная цена «{raw}»")
    audit[status] += 1
    return amount, status


def _grid(header: Table, body: Table):
    """Проверяем совпадение сеток и покрытие строк многострочными ячейками."""
    h, b = header.extract(), body.extract()
    xs = sorted({c[0] for c in body.cells} | {body.bbox[2]})
    hx = sorted({c[0] for c in header.cells} | {header.bbox[2]})
    _require(
        len(xs) == len(hx) and all(abs(x - y) < 1 for x, y in zip(xs, hx, strict=True)),
        "колонки смещены",
    )
    headers = []
    for left, right in zip(xs[:-1], xs[1:], strict=True):
        labels = []
        for row, values in zip(header.rows, h, strict=True):
            for box, value in zip(row.cells, values, strict=True):
                if box and box[0] <= (left + right) / 2 < box[2]:
                    labels.append(clean(value))
        _require(labels, "нет заголовка столбца")
        headers.append(labels)
    active = {}
    rows = []
    y = [row.bbox[1] for row in body.rows] + [body.bbox[3]]
    for i, (row, values) in enumerate(zip(body.rows, b, strict=True)):
        expanded = []
        for j, (box, value) in enumerate(zip(row.cells, values, strict=True)):
            if box:
                active[j] = (box, value)
            _require(j in active, "нет ячейки в начале группы")
            bound, raw = active[j]
            _require(
                bound[1] <= y[i] and bound[3] >= y[i + 1] and bound[2] == xs[j + 1],
                "неоднозначное объединение в таблице",
            )
            expanded.append((bound, raw))
        rows.append(expanded)
    return headers, rows


def _field(headers, pattern: str) -> int:
    result = [i for i, path in enumerate(headers) if re.search(pattern, path[0], re.I)]
    _require(len(result) == 1, f"ожидался один столбец «{pattern}»")
    return result[0]


def _specialized(common: dict, diameter: int) -> dict:
    """По диаметру выбираем класс и обечайку до разделения базовых и условных параметров."""
    selected = common.copy()
    for key in ("Класс точности", "Обечайка"):
        raw = common.get(key, "")
        if "d." in raw:
            parts = [
                s.split(" - d.")[0].strip()
                for s in raw.split("|")
                if str(diameter) in re.findall(r"\d+", s.partition("d.")[2])
            ]
            _require(len(parts) == 1, f"не определено поле {key} для Ø{diameter}")
            selected[key] = parts[0]
    return selected


def _properties(heading: str) -> dict:
    fields = {}
    key = ""
    for line in heading.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            fields[key] = value.strip()
        elif key and (line[:1].islower() or line.startswith("0...")):
            fields[key] += " " + line
    return fields


def _variant(heading: str, models: list[str], ip: str, notes: dict, headers: list) -> list:
    """Если под шапкой цены есть отдельные подгруппы моделей, формулу не применять."""
    prices = [(j, path) for j, path in enumerate(headers) if path[0].startswith(_PRICE)]
    _require(prices, "нет ценового столбца")
    _require(
        all(
            any(re.search(r"диаметр|резьба|^[UL] |^ваша цена|^цена без НДС", h, re.I) for h in hs)
            for hs in headers
        ),
        "неизвестный столбец матрицы",
    )
    direct = any("ТБф-" in " ".join(path) for _, path in prices)
    columns = []
    for j, path in prices:
        stem = path[-1]
        _require(stem in _STEMS, "неизвестная шапка цен")
        explicit = re.findall(_MODEL, " ".join(path))
        if direct:
            _require(len(explicit) == 1 and explicit[0] in models, "не подтверждена модель в шапке")
            columns.append((j, explicit[0], stem, _ZERO, None))
        else:
            columns.append((j, models[0], stem, _ZERO, None))
    if len(models) == 2 and not direct:
        formula = notes.get("Стоимость ТБф", "")
        match = re.fullmatch(
            rf"Стоимость {models[1]} {ip} рассчитывается с наценкой к указанной цене \+([\d ,]+) руб\.",
            formula,
        )
        _require(match, f"не подтверждена формула {models[1]}")
        delta = Decimal(match[1].replace(" ", "").replace(",", "."))
        _require(delta > 0, "неподтверждённая наценка")
        columns.extend([(j, models[1], stem, delta, formula) for j, _, stem, _, _ in columns])
    expected = {"ОШ", "РШ"} if "ОБЩЕПРОМЫШЛЕННЫЕ" in heading else set(_STEMS)
    _require(
        len(columns) == len(expected) * len(models)
        and {(model, stem) for _, model, stem, _, _ in columns}
        == {(m, s) for m in models for s in expected},
        "неполный набор вариантов штока",
    )
    return columns


def _option(value: str, notes: dict) -> tuple[str | None, str]:
    if not (mark := _MARK.search(value)):
        return None, ""
    note = notes.get(mark[1], "")
    amount = re.search(r"стоимость увеличивается на ([\d ,]+) руб", note, re.I)
    _require(amount, f"не установлена доплата по сноске {mark[1]}")
    return str(Decimal(amount[1].replace(" ", "").replace(",", "."))), note


def _options(props: dict, threads: str, notes: dict, axis: str) -> dict:
    extra = {}
    for name, value in (
        ("class", props.get("Класс точности", "")),
        ("diameter", props.get("Диаметр штока", "")),
        ("thread", threads),
        ("pms", props.get("Виброзащита", "")),
    ):
        amount, note = _option(value, notes)
        extra[name + "_add_rub"] = amount
        if not amount:
            continue
        if name == "thread":
            length = re.search(rf"≥\s*{axis}\s*(\d+)", note)
            _require(length, "нет условия по длине для резьбы")
            extra["thread_min_mm"] = int(length[1])
            extra["thread_options"] = [
                _MARK.sub("", v) for v in threads.splitlines() if _MARK.search(v)
            ]
        elif name == "pms":
            temp = re.search(r"≤\s*(\d+)", note)
            _require(temp and "ПМС-300" in value, "неизвестное ограничение заполнения")
            extra["pms_max_c"] = int(temp[1])
            extra["discount_on_markup"] = (
                False if "Скидка на наценку не предоставляется" in note else None
            )
    return extra


def _scale(note: str, stem: str) -> dict:
    if not note:
        return {}
    bounds = re.findall(r"(?:(ОШ|РШ|УШ)\s*)?≥\s*(\d+)", note)
    values = [int(val) for key, val in bounds if key in ("", stem)]
    _require(len(values) == 1, f"не определены ограничения {stem} по шкале")
    end = re.search(r"до\s*(\d+)", note)
    return dict(scale_min_c=values[0], scale_max_c=int(end[1]) if end else None)


def _bounds(label: str, notes: dict) -> tuple[int, int, str]:
    digits = re.fullmatch(r"(\d+)(?:\s*[-–—]\s*(\d+))?", _MARK.sub("", label))
    _require(digits, f"неизвестная длина {label}")
    mark = _MARK.search(label)
    low, high = int(digits[1]), int(digits[2] or digits[1])
    _require(low <= high and (not mark or mark[1] in notes), "неподтверждённая длина или сноска")
    return low, high, notes[mark[1]] if mark else ""


def _bulb(text: str, axis: str) -> list:
    groups = re.findall(rf"термобаллона\s+(≥?\d+)\s*мм:\s*{axis}([\d, ]+)", text)
    return [
        dict(diameter_mm=size, lengths_mm=[int(n) for n in re.findall(r"\d+", values)])
        for size, values in groups
    ]


def _choices(properties: dict, threads: str, ref: dict, kit_limit: str) -> dict:
    """Сохраняем допустимые исполнения отдельно от выбранных и базовых значений."""
    accuracy = properties.get("Класс точности", "")
    probe = properties.get("Диаметр штока", "")
    classes = re.findall(r"\d+,\d+", accuracy)
    tagged = re.search(r"(\d+)\s*\[\d+\]", probe)
    kit = re.search(r"до\s*(\d+)", kit_limit)
    ranges = []
    limits = properties.get("Диапазон показаний термометра", "").replace("...", "…")
    listed = set()
    if "…" in limits:
        for start, end in re.findall(r"(-\d+)…0…(\d+)", limits):
            listed.add(f"{start}…{end}")
        if zero := re.search(r"(?<![\d…])0…([\d, ]+)", limits):
            listed.update(f"0…{n}" for n in re.findall(r"\d+", zero[1]))
    for row in ref["scales"]:
        values = row["indication"].split("…")
        interval = f"{values[0]}…{values[-1]}"
        if not listed or interval in listed:
            ranges.append(interval)
    result = dict(
        base_threads=[s for s in threads.splitlines() if not _MARK.search(s)],
        probe_options=[int(s) for s in re.findall(r"\d+", _MARK.sub("", probe))],
        optional_probe_mm=int(tagged[1]) if tagged else None,
        scales=ranges,
        sleeve_max_c=int(kit[1]) if kit else None,
    )
    for key, value in zip(("accuracy", "optional_accuracy"), classes, strict=False):
        result[key] = str(Decimal(value.replace(",", ".")).normalize())
    return result


def _matrix(page, headers, rows, heading, notes, ref, audit):
    models = list(dict.fromkeys(re.findall(_MODEL, heading)))
    ips = set(re.findall(r"IP\d+", heading))
    _require(len(models) in {1, 2} and len(ips) == 1, "не определена модель или защита")
    ip = ips.pop()
    di = _field(headers, "диаметр")
    li = _field(headers, r"^[UL] ")
    ti = _field(headers, "резьба")
    axis = headers[li][0][0]
    columns = _variant(heading, models, ip, notes, headers)
    props = _properties(heading)
    included = notes.get("ВАЖНО", "")
    package = (
        "с гильзой ГЗЛ-РТ"
        if "в комплекте с гильзами ГЗЛ-РТ" in included
        else "без гильзы"
        if "без гильз в комплекте" in included
        else ""
    )
    _require(package, "не подтверждён состав комплекта")
    definition = re.search(r"Указана монтажная [^.]+", included)
    _require(definition, "не определено основание монтажной длины")
    thread_groups = {}
    bounds = {}
    for row in rows:
        diameter = re.fullmatch(r"(?:d\.\s*)?(\d+)", row[di][1])
        _require(diameter, "не подтверждён диаметр корпуса")
        d = int(diameter[1])
        length = _text(page, row[li][0], marked=True)
        low, high, restriction = _bounds(length, notes)
        _require(
            all(high < a or low > b for a, b in bounds.setdefault(d, [])),
            "перекрываются интервалы одной группы",
        )
        bounds[d].append((low, high))
        if row[ti][0] not in thread_groups:
            thread_groups[row[ti][0]] = _text(page, row[ti][0], marked=True)
        threads = thread_groups[row[ti][0]]
        _require(threads, "не определены доступные резьбы")
        _require(row[ti][0][1:4:2] == row[di][0][1:4:2], "несовместимые группы резьб и диаметров")
        common = _specialized(props, d)
        option = _options(common, threads, notes, axis)
        if "ПМС-300" in common.get("Виброзащита", ""):
            _require(option["pms_add_rub"], "неизвестна наценка за гидрозаполнение")
        _require(
            all(row[j][0][1:4:2] == row[li][0][1:4:2] for j, _, _, _, _ in columns),
            "нет связи цены с длиной",
        )
        directions = {j: _price(row[j][1], audit) for j in sorted({c[0] for c in columns})}
        for j, model, stem, add, formula in columns:
            amount, status = directions[j]
            if status in {"missing", "dashes"}:
                continue
            price = str(Decimal(amount) + add) if amount else None
            size = str(low) if low == high else f"{low}–{high}"
            features = {
                "Тип изделия": "Термометр биметаллический",
                "Степень защиты": ip,
                "Диаметр корпуса": f"{d} мм",
                "Расположение штока": _STEMS[stem],
                "Монтажная длина": f"{axis}{size} мм",
                "Комплектность": package,
                headers[ti][0].capitalize() + " (варианты)": "; ".join(
                    _MARK.sub("", threads).splitlines()
                ),
            }
            if "ГЗЛ-РТ" in package:
                features["Материал гильзы"] = "латунь"
                if limit := re.search(r"ГЗЛ-РТ (до [^\n]+)", heading):
                    features["Допустимая температура комплекта"] = limit[1]
            for key in (
                "Климатическое исполнение",
                "Корпус",
                "Обечайка",
                "Стекло",
                "Класс точности",
                "Виброзащита",
                "Шток",
                "Рабочее давление на штоке",
            ):
                if key in common:
                    features[key] = common[key].split("|")[0].strip()
                    if key in {"Виброзащита", "Класс точности"} and "|" in common[key]:
                        features[key + " (опция)"] = _MARK.sub(
                            "", common[key].partition("|")[2]
                        ).strip()
            if "Диаметр штока" in common:
                features["Диаметр штока (доступные варианты)"] = _MARK.sub(
                    "", common["Диаметр штока"]
                )
            if model in ref["connections"]:
                features["Тип присоединения"] = ref["connections"][model]
            if "Диапазон показаний термометра" in common:
                features["Общие пределы показаний"] = _MARK.sub(
                    "", common["Диапазон показаний термометра"].split(" (согласно")[0]
                )
            selected = dict(
                model=model,
                ip=ip,
                diameter_mm=d,
                axis=axis,
                length_min_mm=low,
                length_max_mm=high,
                stem=stem,
                package=package,
            )
            context = ref["sections"].get(model)
            warning = None
            citation = re.search(r"Таблице №\d+,? стр\.?\s*(\d+)", heading)
            if citation and ref.get("scale_page") != int(citation[1]):
                warning = f"В описании указана стр. {citation[1]}, фактическая таблица шкал — {ref.get('scale_page', 'не найдена')}"
            yield dict(
                name=f"Термометр биметаллический {model} {ip}, Ø{d} мм, {axis}{size} мм, {stem}, {package}",
                model=model,
                price=price,
                features=features,
                identity=selected,
                block=f"{model} {ip}",
                header=" / ".join([headers[di][0], headers[li][0], *headers[j], headers[ti][0]]),
                row=" | ".join([row[di][1], row[li][1], row[j][1], row[ti][1]]),
                bbox=row[j][0],
                status="request" if not amount else "calculated" if formula else "direct",
                notes=notes,
                formula=formula,
                warning=warning,
                common=heading,
                threads=threads,
                section=context[0] if context else heading.split(model)[0].strip(),
                section_page=context[1] if context else page.page_number,
                thermo=dict(
                    **selected,
                    base_rub=amount,
                    model_add_rub=str(add),
                    **option,
                    **_choices(
                        common, threads, ref, features.get("Допустимая температура комплекта", "")
                    ),
                    **_scale(restriction, stem),
                    standard_lengths=sorted({low, high}),
                    long_stems=_bulb(notes.get("*", ""), axis),
                    length_label=headers[li][0].rstrip(" *"),
                    length_note=definition[0],
                    scale_note=restriction,
                    scale_page=ref.get("scale_page"),
                ),
            )


def _small_table(headers, rows, heading, ref, audit):
    pi = _field(headers, _PRICE)
    titles = [path[0] for path in headers]
    liquid = any("модель" in t for t in titles)
    if liquid:
        _require(len(headers) == 5, "неизвестная шапка ТЖф")
        mi = _field(headers, "модель")
        ci = _field(headers, r"L корпуса")
        li = _field(headers, r"L гильзы")
    else:
        _require(len(headers) == 3 and "НАКЛАДНЫЕ" in heading, "неизвестный тип термометра")
        di = _field(headers, "диаметр")
        model = re.search(_MODEL, heading)
        protection = re.search(r"IP\d+", heading)
        _require(model and protection, "нет модели или IP накладного термометра")
    for row in rows:
        amount, status = _price(row[pi][1], audit)
        if status in {"missing", "dashes"}:
            continue
        base = dict(
            price=amount,
            bbox=row[pi][0],
            header=" / ".join(t for t in titles if "ваша цена" not in t),
            row=" | ".join(raw for _, raw in row if raw),
            common=heading,
            status="request" if not amount else "direct",
        )
        if not liquid:
            diameter = re.fullmatch(r"d\.\s*(\d+)", row[di][1])
            _require(diameter, "не подтверждён диаметр корпуса")
            facts = dict(model=model[0], ip=protection[0], diameter_mm=int(diameter[1]))
            yield dict(
                **base,
                name=f"Термометр накладной {model[0]} {protection[0]}, Ø{diameter[1]} мм",
                model=model[0],
                block=model[0],
                identity=facts,
                thermo={
                    **facts,
                    "accuracy": _properties(heading).get("Класс точности", "").replace(",", "."),
                },
                features={
                    **_properties(heading),
                    "Тип изделия": "Термометр накладной",
                    "Диаметр корпуса": diameter[1] + " мм",
                },
            )
            continue
        lengths = row[ci][1].split()
        sleeve = row[li][1]
        _require(
            row[ci][0][1:4:2] == row[mi][0][1:4:2] and row[li][0][1:4:2] == row[pi][0][1:4:2],
            "не подтверждены границы модели и длины гильзы ТЖф",
        )
        _require(
            lengths and all(s.isdigit() for s in [*lengths, sleeve]), "не подтверждены длины ТЖф"
        )
        pairs = row[mi][1].splitlines()
        _require(
            len(pairs) == 2 and len({s.partition("/")[0].strip()[:-1] for s in pairs}) == 1,
            "неполная пара исполнений ТЖф",
        )
        seen = set()
        for entry in pairs:
            part = re.fullmatch(r"(ТЖф-\d(\d)\d)\s*/\s*(прямое|угловое)", entry)
            _require(part and part[2] in ref["liquid"], "нет материала или исполнения ТЖф")
            _require(
                part[3] not in seen and ref["orientations"].get(part[1][-1]) == part[3],
                "код ТЖф не соответствует исполнению",
            )
            seen.add(part[3])
            material = ref["liquid"][part[2]]
            facts = dict(
                model=part[1],
                axis="L",
                length_min_mm=int(sleeve),
                length_max_mm=int(sleeve),
                orientation=part[3],
                sleeve_material=material,
            )
            props = _properties(heading)
            props.pop("Материал, контактирующий с измеряемой средой", None)
            _require("Резьба на гильзе" in props, "нет данных о резьбе ТЖф")
            props["Резьба на гильзе (варианты)"] = props.pop("Резьба на гильзе")
            yield dict(
                **base,
                model=part[1],
                block="ТЖф",
                identity=facts,
                thermo={
                    **facts,
                    "body_lengths": [int(s) for s in lengths],
                    "base_threads": props["Резьба на гильзе (варианты)"].split(" | "),
                },
                name=f"Термометр жидкостный {part[1]}, {part[3]} исполнение, гильза {material}, L{sleeve} мм",
                features={
                    **props,
                    "Тип изделия": "Термометр жидкостный",
                    "Исполнение": part[3],
                    "Материал гильзы": material,
                    "L корпуса (варианты)": ", ".join(lengths) + " мм",
                    "L гильзы": sleeve + " мм",
                },
            )


def parse(page: Page) -> list[dict]:
    """Распознаём независимо каждую пару шапка–матрица в порядке расположения на листе."""
    text = page.extract_text()
    n = text.count(_PRICE)
    if not n:
        if "ДИАПАЗОНА ПОКАЗАНИЙ" in text and "ЦЕНА ДЕЛЕНИЯ" in text:
            page.fiztech_audit = dict(
                tables=0,
                numeric=0,
                missing=0,
                dashes=0,
                requests=0,
                unparsed=0,
                scales=_references(page)["scales"],
            )
        if re.search(r"ваша цена|цена\s+без\s+ндс", text, re.I):
            raise ValueError("ФИЗТЕХ · неизвестная шапка таблицы термометров")
        return []
    ref = _references(page)
    tables = page.find_tables()
    starts = [i for i, t in enumerate(tables) if any(_PRICE in (s or "") for s in t.extract()[0])]
    _require(n == len(starts), "не все шапки цен привязаны к сетке")
    audit = page.fiztech_audit = dict(
        tables=n, numeric=0, missing=0, dashes=0, requests=0, unparsed=0
    )
    result = []
    liquid_description = ""
    for i in starts:
        _require(i + 1 < len(tables) and i + 1 not in starts, "утрачена таблица цен")
        head, body = tables[i : i + 2]
        headers, rows = _grid(head, body)
        _field(headers, "ваша цена")
        before = tables[i - 1].bbox[3] if i else page.bbox[1]
        heading = _text(page, (page.bbox[0], before, page.bbox[2], head.bbox[1]), marked=True)
        if any("модель" in path[0] for path in headers):
            if "ТЕРМОМЕТРЫ ЖИДКОСТНЫЕ" in heading:
                liquid_description = heading[heading.index("ТЕРМОМЕТРЫ ЖИДКОСТНЫЕ") :]
            _require(liquid_description, "не установлена связь таблицы ТЖф с описанием")
            heading = liquid_description
        section = dict(
            tables=1,
            numeric=0,
            missing=0,
            dashes=0,
            requests=0,
            unparsed=0,
            bbox=(*head.bbox[:3], body.bbox[3]),
        )
        if any("резьба" in path[0] for path in headers):
            limit = tables[i + 2].bbox[1] if i + 2 < len(tables) else page.bbox[3]
            notes = _notes(page, body.bbox[3], limit)
            offers = list(_matrix(page, headers, rows, heading, notes, ref, section))
        else:
            offers = list(_small_table(headers, rows, heading, ref, section))
        _require(offers, "таблица без подтверждённых позиций")
        section["block"] = " / ".join(dict.fromkeys(i["block"] for i in offers))
        audit.setdefault("blocks", []).append(section)
        for metric in ("numeric", "missing", "dashes", "requests", "unparsed"):
            audit[metric] += section[metric]
        result.extend(offers)
    return result
