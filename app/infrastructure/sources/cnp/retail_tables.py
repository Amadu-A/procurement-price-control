# app/infrastructure/sources/cnp/retail_tables.py
"""Шапки CNP, область ценовых колонок, сопоставление оригинальных значений двух форматов."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

from openpyxl.utils import get_column_letter

from app.infrastructure.sources.cnp.retail_documents import Sheet, Table, key, require

MONEY = re.compile(r"^(?:USD|Цена .*(?:USD|\$))", re.I)
NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")
ABSENT = {"", "-", "---", "-----", "—", "нет", "исполнение отсутствует", "отсутствует"}
REQUEST = {"по запросу", "по запрсоу", "по запр."}


def price_number(value: str) -> Decimal | None:
    val = value.replace(" ", "").replace(",", ".")
    return Decimal(val) if NUMBER.fullmatch(val) else None


@dataclass
class Layout:
    head: int
    price: int
    article: int
    model: int
    name: int
    power: int
    stock: int
    version: str
    labels: dict[int, str]


def layouts(sheet: Sheet, n: int) -> Iterator[Layout]:
    """Родительские колонки с разной высотой и горизонтальные пары в одной таблице."""
    labels = {
        i: sheet.value(n, i)
        for i in range(1, 19)
        if sheet.value(n, i) and sheet.origin.get((n, i), (n, i))[1] == i
    }
    prices = [i for i, lbl in labels.items() if MONEY.match(lbl)]
    if not prices or len(labels) == 1:
        return
    family = sheet.name.strip()
    if family == "Запорная арматура Aikon" and prices == [6] and labels.get(2) == "Артикул":
        # В шапке ручного привода объединены B:C, в строках это разные поля.
        prices.insert(0, 3)
    for idx, price in enumerate(prices):
        left = prices[idx - 1] if idx else 0
        right = prices[idx + 1] if idx + 1 < len(prices) else 19

        def col(
            pattern: str,
            *,
            unique: bool = False,
            after: bool = False,
            price: int = price,
            left: int = left,
            right: int = right,
        ) -> int:
            found = [i for i, v in labels.items() if re.search(pattern, v, re.I)]
            if unique and len(found) == 1:
                return found[0]
            return next((i for i in found if (price < i < right if after else left < i < price)), 0)

        article = col(r"^(?:Артикул(?! контроллера)|Модель\s*/\s*арт)")
        model = col(r"^Модель$", unique=True)
        name = col(
            r"^(?:Наименование|Описание|Опция|Датчики давления|Принадлежности |Системы управления)",
            unique=True,
        )
        power = col("мощ", unique=True, after=family in ("SM", "QY"))
        stock = col("^склад$", after=True)
        if not stock and len(prices) == 1:
            stock = col("^склад$")
        if family == "NM" and not power:
            # При продолжении таблицы шапка модели повторена без подписи мощности.
            require(
                any(sheet.value(prev, 4) == "Мощность" for prev in range(1, n)),
                "Неизвестный столбец NM",
            )
            power = 4
            labels[power] = "Мощность"
        if family.startswith("NISO") or family == "NM":
            article = price - 1
        if family == "LLT(S)" and price == 10:
            model = 5
        if family == "HCM":
            name = article + 1
        if family == "Двигатели" and price == 10:
            name, model = 1, 0
        require(article or model or name, f"Неизвестный тип таблицы {family}!{n}")
        version = ""
        if family.startswith("NISO") or family == "NM":
            version = labels[article]
        elif len(prices) > 1 or family in ("NES", "SMM", "ZM", "PBS"):
            anchor = article or name
            above = sheet.value(n - 1, anchor)
            if (
                above
                and sheet.origin.get((n - 1, anchor), (n - 1, anchor))[1] == anchor
                and len(above) < 160
            ):
                version = above
        if family == "Автоматика" and len(prices) == 1 and power:
            version = next(
                (
                    x
                    for j in range(n - 1, max(n - 7, 0), -1)
                    if re.match(
                        "^(?:Преобразователи частоты|Устройства плавного пуска|Входные дроссели|Выходные дроссели)",
                        x := sheet.value(j, 1),
                    )
                ),
                "",
            )
        if family in ("SJ", "SM"):
            version = sheet.value(n - 1, 1) if family == "SJ" else ""
        if family == "LLT(S)":
            version = ", ".join([sheet.value(n - 1, model), sheet.value(n + 1, article)])
        yield Layout(n, price, article, model, name, power, stock, version, labels)


def printed(sheet: Sheet, table: Table) -> dict:
    require(len(sheet.rows) == len(table), f"Разное число строк в PDF и XLSX {sheet.name}")
    result = {}
    for (n, row), line in zip(sheet.rows.items(), table, strict=True):
        columns = [i for i, v in row.items() if v and sheet.origin.get((n, i), (n, i)) == (n, i)]
        if len(columns) == len(line):
            result.update({(n, i): v for i, v in zip(columns, line, strict=True)})
    return result


def verify_context(sheet: Sheet, start: int, end: int, pdf: dict, report: dict) -> None:
    """Сравниваем и шапки, и технический вводный текст, а не только цены."""
    for n in range(start, end + 1):
        for c, value in sheet.rows.get(n, {}).items():
            if not value or value[0].isdigit() or sheet.origin.get((n, c), (n, c)) != (n, c):
                continue
            if (n, c) not in pdf:
                # На границе страниц Acrobat повторяет один заголовок SM.
                require(
                    sheet.name.strip() == "SM" and value == "ТОЛЬКО ДЛЯ ВЕРТИКАЛЬНОЙ УСТАНОВКИ!",
                    f"Нет шапки PDF {sheet.name}!{n}",
                )
                continue
            page, shown, _ = pdf[n, c]
            expected = key(value).rstrip(".")
            actual = key(shown.replace("\x02", "-")).rstrip(".")
            if expected == actual or (value == "🔺" and shown == "🔺🔺"):
                continue
            require(
                sheet.name.strip() == "TD"
                and re.fullmatch("Максимальное рабочее давление (12|16) бар", value)
                and value.endswith(shown.removeprefix("р д "))
                and shown.startswith("р д "),
                f"Изменён контекст {sheet.name}!{get_column_letter(c)}{n}",
            )
            report["differences"].append(
                dict(
                    sheet=sheet.name,
                    row=n,
                    page=page,
                    pdf=shown,
                    xlsx=value,
                    reason="Шапка напечатана частично, значение давления совпадает с полной подписью XLSX",
                )
            )
            report["pages"][str(page)]["differences"] += 1


def compare(sheet: Sheet, n: int, layout: Layout, pdf: dict, report: dict) -> dict:
    """Проверяем отображаемую точность PDF, не округляя исходные XML-числа."""
    row, col = sheet.origin.get((n, layout.price), (n, layout.price))
    value = sheet.value(n, layout.price)
    raw = price_number(value)
    cell = f"{get_column_letter(col)}{row}"
    require((row, col) in pdf, f"Нет пары PDF {sheet.name}!{cell}")
    page, shown, rect = pdf[row, col]
    info = dict(sheet=sheet.name, row=n, cell=cell, page=page, rect=rect, xlsx=value, pdf=shown)
    display = price_number(shown)
    if raw is not None and re.fullmatch(r"#{3,}", shown) and raw == raw.to_integral():
        report["differences"].append(
            {
                **info,
                "reason": "В PDF переполнение ячейки, целая сумма подтверждена оригиналом Excel",
            }
        )
        report["pages"][str(page)]["differences"] += 1
        display = raw
    if raw is not None and display is not None:
        delta = abs(raw - display)
        quantum = Decimal(1).scaleb(display.as_tuple().exponent)
        valid = delta <= quantum / 2 + Decimal("1e-8")
        status = "numeric" if display else "zero"
    else:
        valid = key(value) == key(shown) and value.lower() in REQUEST
        status = "on_request"
    if not valid or raw != display:
        explanation = (
            "Формат отображения книги, принята напечатанная сумма PDF"
            if valid
            else "Не подтверждена сумма"
        )
        report["differences"].append({**info, "reason": explanation})
        report["pages"][str(page)]["differences"] += 1
    require(valid, f"Расхождение форматов {sheet.name}!{cell}: {value} / {shown}")
    return dict(**info, status=status, price=str(display) if display else None)


def individual(sheet: Sheet, n: int, layout: Layout, pdf: dict, report: dict) -> dict:
    """Значимые поля одной части строки не наследуют соседний блок исполнения."""

    def value(c: int) -> str:
        return sheet.value(n, c) if c else ""

    identity = layout.article or layout.model or layout.name
    row, col = sheet.origin.get((n, identity), (n, identity))
    require((row, col) in pdf, f"Нет обозначения в PDF {sheet.name}!{n}")
    page, code, rect = pdf[row, col]
    expected = key(value(identity))
    if key(code) != expected:
        decoded = key(code.replace("\x02", "-"))
        # У обрезанных печатной колонкой названий нельзя достраивать код по аналогии.
        # Полный оригинал доступен в соответствующей ячейке этой же строки XLSX.
        clipped = (
            not layout.article
            and sheet.name == "ЩУН"
            and len(decoded) >= 28
            and expected.startswith(decoded)
        ) or (
            sheet.name == "WQ" and re.search(r"\+ELB\d+W$", decoded) and expected == decoded + "Q"
        )
        quotes = decoded.replace('"', "") == expected.replace('"', "")
        require(
            decoded == expected or clipped or quotes,
            f"Разное обозначение {sheet.name}!{n}: {code} / {value(identity)}",
        )
        report["differences"].append(
            dict(
                sheet=sheet.name,
                row=n,
                page=page,
                pdf=code,
                xlsx=value(identity),
                reason="Восстановлено по XLSX, обрезано при печати"
                if clipped
                else "Кавычки или перенос в PDF",
            )
        )
        report["pages"][str(page)]["differences"] += 1
    if layout.model and (model := value(layout.model)):
        origin = sheet.origin.get((n, layout.model), (n, layout.model))
        require(
            key(pdf.get(origin, (0, ""))[1]) == key(model), f"Расхождение модели {sheet.name}!{n}"
        )
    power = value(layout.power)
    if power:
        origin = sheet.origin.get((n, layout.power), (n, layout.power))
        require(origin in pdf, f"Нет мощности PDF {sheet.name}!{n}")
        shown = pdf[origin][1]
        a, b = price_number(power), price_number(shown)
        require(
            key(shown) == key(power)
            or a is not None
            and b is not None
            and abs(a - b) < Decimal("1e-8"),
            f"Расхождение мощности {sheet.name}!{n}",
        )
        power = shown
    mark = value(layout.stock) if layout.stock else None
    if mark:
        require(
            mark.lower() == "v"
            and pdf.get(sheet.origin.get((n, layout.stock), (n, layout.stock)), (0, ""))[1].lower()
            == "v",
            f"Не подтверждён склад {sheet.name}!{n}",
        )
    return dict(
        article=value(layout.article),
        model=value(layout.model),
        description=value(layout.name),
        stock_program_mark=mark,
        power=power,
        page=page,
        rect=rect,
    )
