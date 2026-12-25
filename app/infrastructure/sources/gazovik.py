# app/infrastructure/sources/gazovik.py
"""Разбор газового оборудования по независимым таблицам и заголовкам исполнений."""

import re
from collections import Counter, defaultdict
from decimal import Decimal

from openpyxl.utils import column_index_from_string

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint, normalized
from app.domain.gazovik import payment, title
from app.infrastructure.sources.gazovik_facts import described, read_fields, variant_facts
from app.infrastructure.sources.gazovik_layout import layouts
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, finish, flat, grids, money
from app.infrastructure.sources.santech.rules import prices

VERSION = "gazovik-gas-equipment-v2"
DASH = re.compile(r"^[-–—−\s]+$")
PAIR = re.compile(r"^([\d\s.,]+)\s*\|\s*([\d\s.,]+)$")
STATES = ("numeric", "pair", "on_request", "free", "dash")


def classify(raw):
    value = flat(raw)
    if not value:
        return None
    if DASH.fullmatch(value):
        return "dash"
    if PAIR.fullmatch(value):
        return "pair"
    if re.match(r"^(?:по\s+запросу|договорн)", value, re.I):
        return "on_request"
    if value.casefold() == "бесплатно":
        return "free"
    return "numeric" if prices(value)[1] == "numeric" else None


def canonical(text):
    return " ".join(text.casefold().replace("ё", "е").split())


def headings(grid, start, stop, column):
    """Читает контекст текущего блока, включая подписи над обеими парами цен."""
    state = {}
    detail = {}
    for n in range(start, stop):
        yield " · ".join(dict.fromkeys(v for v in (*state.values(), *detail.values()) if v))
        line = grid.line(n)
        left = flat(line.get("A"))
        right = flat(line.get("E"))
        if "цен" in flat(line.get("B")).lower() and "цен" in flat(line.get("F")).lower():
            detail = {"pair": left if column.model == "A" else right}
            continue
        price_header = grid.text(n, column.price)
        if (
            re.search(
                r"общепромышлен|взрывозащищ|механическим ручным|ручным взводом|^муфтовые$|^фланцевые$",
                price_header,
                re.I,
            )
            and n > start
            and ("B" in line or "F" in line)
            and not any(classify(line.get(k)) for k in ("B", "C", "F", "G"))
        ):
            detail["column"] = price_header
        packed = re.sub(r"\s+", "", left).lower()
        if any(w in packed for w in ("корпусах", "клапаныдвойные")) and len(line) <= 2:
            state["construction"] = ("Двойной клапан, " if "двойн" in packed else "") + (
                "алюминиевый корпус" if "алюмини" in packed else "стальной корпус"
            )
            if "медленнымоткрытием" in packed:
                state["opening"] = "Медленное открытие"
        if re.match(r"(двух|тр[её]х)позиционные", left, re.I):
            state["positions"] = left
            state.pop("normal", None)
            state.pop("group", None)
        if len(line) <= 3:
            for word in [left, flat(line.get("D")), flat(line.get("C"))]:
                if "нормально-открытые" in re.sub(r"\s+", "", word.lower()):
                    state["normal"] = "Нормально открытое"
            side = right if right and column.model == "E" else left
            pure = re.sub(r"\s+", "", side.lower())
            if pure in ("муфтовые", "фланцевые", "безрегуляторарасхода", "срегуляторомрасхода"):
                state["group"] = (
                    side if " " not in side.strip() or "регулятора" in side.lower() else pure
                )


def subsections(grid, start, stop, column):
    value = ""
    for n in range(start, stop):
        yield value
        line = grid.line(n)
        title = flat(line.get(column.model) or line.get("A"))
        if not title or classify(title) or len(title) < 3:
            continue
        if column.mode == "thermo":
            continue
        if column.variant == "@boiler" and title.startswith("На базе котлов"):
            value = title
        elif column.variant.startswith("@") and column.variant != "@boiler":
            if column.model in line and (
                title.startswith(
                    ("С одной линией", "С основной", "При параллельной", "При последовательной")
                )
            ):
                value = title
        elif column.mode == "axial" and title.startswith("Компенсатор осевой"):
            value = title
        elif column.mode == "length" and title in ("Полнопроходные", "Стандартнопроходные"):
            value = title
        elif (
            column.mode == "described"
            and (len(line) == 1 or (len(line) <= 3 and "Цена" in flat(line.get(column.price))))
            and title not in ("Наименование", "Название")
            and not title.startswith(("*", "Цены на", "Стоимость"))
        ):
            value = title


def models(grid, r, col, raw, state, start):
    def text(c):
        span = grid.span(r, c)
        return grid.text(r, c) if span.left == column_index_from_string(c) else ""

    if col.mode == "paired":
        amounts = PAIR.fullmatch(flat(raw))
        if state == "pair" and not amounts:
            raise SourceFormatError("Не распознана парная цена")
        return [
            (label, amounts[i] if amounts else raw)
            for i, c in enumerate(("G", "H"), 1)
            if (label := text(c)) and not DASH.fullmatch(label)
        ]
    label = text(col.model)
    if col.mode == "irvis" and (not label or label in ("Наименование", "Название")):
        candidates = {
            grid.text(n, col.model, direct=True)
            for n in range(start + 1, grid.height + 1)
            if grid.text(n, col.model, direct=True).startswith("ИРВИС-")
        }
        if len(candidates) == 1:
            label = candidates.pop()
    if col.mode == "element":
        span = grid.span(r, col.price)
        if r != span.top:
            return []
        names = list(
            dict.fromkeys(
                grid.text(i, col.model)
                for i in range(span.top, span.bottom + 1)
                if grid.text(i, col.model) and not DASH.fullmatch(grid.text(i, col.model))
            )
        )
        return [(" / ".join(names), raw)] if names else []
    if not label or DASH.fullmatch(label) or label in ("Наименование", "Название", "Код"):
        return []
    if grid.title == "Термобрест_10":
        coil_codes = re.findall(r"(?:ВН|РТБ)-?[\d.-]+(?:\s*\(ЭС\))?", label)
        if coil_codes and " ".join(coil_codes) == label:
            return [(part, raw) for part in coil_codes]
    if col.mode == "sensors":
        return [(part.strip(), raw) for part in label.split(",") if part.strip()]
    return [(label, raw)]


def read_item(grid, r, col, group, sub, model, raw, state, notes):
    diagnostics = []
    params = read_fields(grid, r, col.fields, diagnostics)
    variant = sub if col.mode == "thermo" else col.variant
    if variant.startswith("@"):
        variant = sub
    elif sub and col.mode != "thermo":
        variant = " · ".join(filter(None, (variant, sub)))
    if grid.title == "MADAS_4" and (
        style := re.search(r"исполнения\s+[«\"]?(Стандарт|Компакт-2|Компакт)", group, re.I)
    ):
        variant = " · ".join(filter(None, (style[1], variant)))
    code = None
    if col.mode == "mpn" or grid.title in ("КРАНЫ_1", "ALSO"):
        code = model.strip("*#¹² ")
    if grid.title == "КЛАПАНЫ" and "КЭГ-" in model:
        if m := re.search(r"\b(ИБЯЛ\.[\d.-]+)$", model):
            code = m[1]
    if grid.title == "КЛАПАНЫ" and (m := re.search(r"[KК]ПЗ-(\d+)\b", model)):
        stated = params.get("Условный проход", ("",))[0]
        if stated.isdecimal() and stated != m[1]:
            diagnostics.append(
                f"DN {stated} расходится с обозначением {model}. Требуется подтверждение."
            )
            del params["Условный проход"]
    price = cents(money(raw)) if state in ("numeric", "pair") else None
    if col.mode == "length" and price is not None:
        neighbours = [grid.val(r, k) for k in ("D", "F", "G", "H", "J") if k != col.price]
        positive = [money(v) for v in neighbours if classify(v) == "numeric"]
        if positive and Decimal(price) < min(positive) / 2:
            diagnostics.append(
                f"Цена {price} выбивается из ряда длин. До подтверждения исключена из расчёта."
            )
            price = None
    accessory = (
        col.mode in ("option", "option_net", "element", "accessory")
        or state == "free"
        or re.search(
            r"^(ВЧ-датчик|Расш\. диапазона|Двойной сч\. механизм|Исполнение (?:2?У)|Исп\. с масл)",
            model,
        )
        is not None
    )
    if grid.title == "Термобрест_10":
        powers = params.get("Мощность", ("", None))[0].split()
        codes = re.findall(r"(?:ВН|РТБ)-?[\d.-]+(?:\s*\(ЭС\))?", grid.text(r, col.model))
        if model in codes:
            code = model.removesuffix(" (ЭС)")
            if len(codes) == len(powers):
                params["Мощность"] = (powers[codes.index(model)], "Вт")
        if "(ЭС)" in model:
            params["Энергосберегающее исполнение"] = ("да", None)
    if grid.title.startswith("Термобрест_"):
        note = next(
            (
                n
                for n in notes.get("footnotes", [])
                if re.search("напряжением? питания\\s*220", n, re.I)
            ),
            "",
        )
        if note:
            params["Напряжение питания по прайсу"] = ("220", "В")
        climate = next(
            (
                m[1]
                for n in notes.get("footnotes", [])
                if (m := re.search(r"для климатического исполнения\s+([Уу][З3]\.1)", n, re.I))
            ),
            None,
        )
        if climate:
            params["Климатическое исполнение по прайсу"] = (climate, None)
        if "**" in model and "**" in note and "обычном исполнении" in note:
            params["Энергосберегающее исполнение"] = ("нет", None)
    heading = group
    if grid.title == "КЛАПАНЫ" and "КЭГ-" in model:
        group = "Клапаны электромагнитные КЭГ"
    category = group
    if col.mode == "element":
        params = {"Совместимые фильтры": (model, None)}
        label = f"Фильтроэлемент для {model}"
    elif col.mode == "axial":
        label = f"Компенсатор осевой DN{model}"
    else:
        label = model
    if state == "free":
        if not accessory:
            raise SourceFormatError("Бесплатная цена вне блока опций")
        price = "0.00"
    brand = None
    if grid.title.startswith("Термобрест_"):
        brand = "Термобрест"
    elif grid.title.startswith("MADAS_"):
        brand = "MADAS"
    elif grid.title == "ALSO":
        brand = "ALSO"
    elif grid.title == "КРАНЫ_1":
        brand = "LD"
    desc = params.get("Краткие характеристики", ("",))[0]
    described(" ".join((model, variant, desc)), params)
    variant_facts(variant, params)
    if col.mode == "thermo":
        variant_facts(
            variant.replace("стальной корпус", "сталь").replace("алюминиевый корпус", "алюминий"),
            params,
        )
    if brand:
        params["Бренд"] = (brand, None)
    if variant:
        params["Исполнение"] = (variant, None)
    if col.mode != "element":
        params["Товарная группа"] = (category, None)
    if model.endswith(("**", "*")):
        params["Сноска обозначения"] = (model[len(model.rstrip("*")) :], None)
    if grid.title in ("MADAS_3", "MADAS_4") and model.endswith("*"):
        params["Мембрана"] = ("двойная" if model.endswith("**") else "усиленная", None)
    references = {k: v[0] for k, v in params.items() if k.startswith("Сноска")}
    for key in references:
        del params[key]
    if col.mode == "element":
        params["Тип изделия"] = ("Фильтроэлемент", None)
    if state == "free":
        params["Тип изделия"] = ("Дополнительная опция", None)
    full_name = " · ".join(dict.fromkeys(v for v in (label, variant, desc) if v))
    if col.mode == "mpn" or brand == "Термобрест":
        dn = params.get("Условный проход", ("",))[0]
        if dn and not re.search(rf"\bDN\s*{re.escape(dn)}\b", full_name, re.I):
            full_name += f", DN{dn}"
    technical = {
        k: v
        for k, v in params.items()
        if k not in ("Бренд", "Товарная группа", "Сноска обозначения")
    }
    identity = fingerprint(
        [
            normalized(model),
            normalized(group),
            normalized(variant),
            sorted((k, normalized(v[0]), v[1]) for k, v in technical.items()),
        ]
    )
    source_values = dict(
        name=title(heading, full_name),
        unit="компл." if model.lower().startswith("комплект ") else "шт.",
        model=model if col.mode not in ("element", "axial") else None,
        article=code,
        mpn=code,
        brand=brand,
        size=params.get("Условный проход", (None,))[0],
        execution=variant or None,
        configuration=desc or None,
        listed_price="По запросу" if state == "on_request" else price,
        vat_mode="excluded" if col.mode == "option_net" else "included",
        currency="EUR" if grid.title.startswith("MADAS_") else "RUB",
    )
    # Пересекающиеся модели без заводского MPN требуют полного описания исполнения.
    if not code:
        source_values["technical_characteristics"] = (
            "; ".join(
                f"{k}: {v[0]}{(' ' + v[1]) if v[1] else ''}" for k, v in sorted(technical.items())
            )
            or group
        )
    row = product_row(source_values, {}, grid.title, r)
    row["source_key"] = identity
    row["source_details"] = {
        "profile": "gazovik",
        "name": full_name,
        "sheet": grid.title,
        "row": r,
        "group": heading,
        "cell": grid.anchor(r, col.price),
    }
    if notes.get("payment_cell") and payment(notes.get("payment")):
        row["source_details"].update(rule="CBR_EUR_PAYMENT", payment_cell=notes["payment_cell"])
    row["values"]["category_path"] = list(dict.fromkeys([grid.title, category]))
    row["raw"].update(
        name=full_name,
        param=[dict(name=k, value=v, unit=u) for k, (v, u) in params.items()],
        source_terms={
            "supplier_note": notes["warning"],
            "payment_note": notes.get("payment"),
            **({"price_status_label": flat(raw)} if state == "on_request" else {}),
        },
        source_group=group,
        price_cell=grid.anchor(r, col.price),
        price_column=col.price,
        source_price=flat(raw),
        model_cell=grid.anchor(
            r, "H" if col.mode == "paired" and grid.text(r, "H") == model else col.model
        ),
        source_references=references,
        accessory=accessory,
        source_model=model,
        source_cells=grid.line(r),
        group_designation=bool(re.search(r"\.{3}|…|(?:,\s*[-А-ЯA-Z]+\d)", model)),
        diagnostics=diagnostics,
    )
    return row


def read_sheet(grid, lanes, checkpoint):
    blocks = []
    for lane in lanes:
        starts = []
        for r in range(1, grid.height + 1):
            matched = [
                (len(mark), grid.text(r, at, direct=True), cols, at)
                for at, mark, cols in lane
                if canonical(grid.text(r, at, direct=True)).startswith(canonical(mark))
            ]
            if matched:
                _, group, cols, at = max(matched, key=lambda candidate: candidate[0])
                starts.append((r, group, cols, at))
        for i, (r, group, cols, at) in enumerate(starts):
            blocks.append(
                (r, starts[i + 1][0] if i + 1 < len(starts) else grid.height + 1, group, cols, at)
            )
    notes = {
        "warning": next(
            (
                grid.text(n, "A")
                for n in range(1, grid.height + 1)
                if grid.text(n, "A").startswith("Точную цену")
            ),
            "",
        )
    }
    if not notes["warning"]:
        raise SourceFormatError(f"{grid.title}: не распознана шапка коммерческих условий")
    footnotes = list(
        dict.fromkeys(
            flat(v)
            for r in range(1, grid.height + 1)
            for v in grid.line(r).values()
            if re.match(
                r"^(?:\*+|¹\s*[–-]|ВНИМАНИЕ|Все цены|Цены (?:указаны|на клапаны|для)|При заказе литер|Катушки с индексом)",
                flat(v),
                re.I,
            )
        )
    )
    notes["footnotes"] = footnotes
    if grid.title.startswith("MADAS_"):
        payment_cells = [
            (grid.anchor(n, c), flat(v))
            for n in range(1, grid.height + 1)
            for c, v in grid.line(n).items()
            if "оплата в рублях" in flat(v).casefold()
        ]
        notes["payment"] = next((t for _, t in payment_cells), "")
        if len({t for _, t in payment_cells}) == 1:
            notes["payment_cell"] = payment_cells[0][0]
    cells = {}
    rows = []
    skipped = {}
    for start, stop, group, cols, at in blocks:
        contexts = {}
        for col in cols:
            if col.mode == "thermo":
                contexts[col] = list(headings(grid, start, stop, col))
            elif col.mode in ("axial", "length", "described") or col.variant.startswith("@"):
                contexts[col] = list(subsections(grid, start, stop, col))
        for r in range(start, stop):
            if r % 32 == 0:
                checkpoint(len(rows), None)
            for col in cols:
                span = grid.span(r, col.price)
                if span.left != column_index_from_string(col.price):
                    continue
                raw = grid.val(r, col.price)
                state = classify(raw)
                if state is None:
                    continue
                anchor = grid.anchor(r, col.price)
                cells[anchor] = state
                if state == "dash":
                    skipped[anchor] = "Исполнение не представлено (прочерк)"
                    continue
                for ordinal, (model, amount) in enumerate(
                    models(grid, r, col, raw, state, start), 1
                ):
                    sub = contexts[col][r - start] if col in contexts else ""
                    item = read_item(grid, r, col, group, sub, model, amount, state, notes)
                    # Одно наблюдение в реестре имеет координату (лист, строка).
                    # Ценовая колонка и модель выделяют полосу таблицы; подлинная
                    # координата остаётся доступной и для нескольких моделей в ячейке.
                    item["sheet"] = f"{grid.title} · {col.model}/{col.price}" + (
                        f" №{ordinal}" if ordinal > 1 else ""
                    )
                    item["source_details"].update(
                        group_cell=grid.anchor(start, at), start=start, stop=stop - 1
                    )
                    item["raw"].update(sheet=grid.title, row=r)
                    rows.append(item)
    represented = {row["raw"]["price_cell"] for row in rows}
    missing = set(cells) - represented - set(skipped)
    if missing:
        raise SourceFormatError(
            f"{grid.title}: нет обозначений для цен {', '.join(sorted(missing)[:18])}"
        )
    stats = dict(Counter(cells.values()))
    stats.update(
        merged_ranges=grid.merge_count,
        source_cells=len(cells),
        extracted=len(rows),
        numeric_offers=sum("numeric" in row["values"]["price_flags"].values() for row in rows),
        requested_offers=sum("on_request" in row["values"]["price_flags"].values() for row in rows),
        accessories=sum(bool(row["raw"]["accessory"]) for row in rows),
        groups=sum(row["raw"]["group_designation"] for row in rows),
        skipped=skipped,
        notes=footnotes,
        diagnostics=[
            dict(row=row["row"], cell=row["raw"]["price_cell"], message=d)
            for row in rows
            for d in row["raw"]["diagnostics"]
        ],
    )
    return rows, stats


class GazovikParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        rows = []
        coverage = {}
        issues = []
        seen = {}
        for grid in grids(book, archive, self.settings, checkpoint):
            if not (lanes := layouts(grid.title)):
                raise SourceFormatError(f"Неизвестная структура листа {grid.title}")
            items, report = read_sheet(grid, lanes, checkpoint)
            if not items:
                raise SourceFormatError(f"{grid.title}: не найдены товарные данные")
            by_key = defaultdict(list)
            for item in items:
                by_key[item["source_key"]].append(item)
            for key, observations in by_key.items():
                if key in seen:
                    raise SourceFormatError(
                        "Исполнение повторяется в двух независимых товарных разделах"
                    )
                seen[key] = True
                for duplicate in observations[1:]:
                    duplicate["primary"] = False
                if (
                    len(
                        {
                            (
                                v["values"]["listed_price"],
                                tuple(v["values"]["price_flags"].values()),
                            )
                            for v in observations
                        }
                    )
                    > 1
                ):
                    refs = ", ".join(
                        v["raw"]["price_cell"] + " = " + v["raw"]["source_price"]
                        for v in observations
                    )
                    issue = (
                        "Одно исполнение имеет противоречащие цены: "
                        + refs
                        + ". Требуется подтверждение поставщика."
                    )
                    for item in observations:
                        item["raw"]["diagnostics"].append(issue)
                        item["values"].update(
                            listed_price=None, price_flags={"listed_price": "missing"}
                        )
                        report["diagnostics"].append(
                            dict(row=item["row"], cell=item["raw"]["price_cell"], message=issue)
                        )
            report["numeric_offers"] = sum(
                "numeric" in v["values"]["price_flags"].values() and v["primary"] for v in items
            )
            report["distinct_offers"] = len(by_key)
            rows.extend(items)
            coverage[grid.title] = report
            issues.extend(dict(sheet=grid.title, **d) for d in report["diagnostics"])
            if len(rows) > self.settings.upload_max_rows:
                raise SourceFormatError("Превышен лимит исполнений")
        return finish(rows, VERSION, checkpoint, {"sheet_coverage": coverage}, issues)
