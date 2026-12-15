# app/infrastructure/sources/kpsr_matrix.py
"""Сверка ценовых матриц КПСР. Из формул читаются только адреса и константы критериев."""

import re
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from functools import cache

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.matrix_book import cents, flat

# Строка DN, начало цен, ячейка скидки, колонка кода привода.
LAYOUT = {
    "КПСР ТВВ": (11, "J", "U", "I"),
    "КПСР Энергетика": (12, "K", "Y", "J"),
    "КПСР Энергетика СЧ": (12, "K", "U", "J"),
    "КПСР Пар": (12, "K", "S", "J"),
    "КПСР Энергетика НЖ": (12, "K", "S", "J"),
    "Трёхходовые КССР": (11, "K", "U", "J"),
    "Регуляторы РА": (13, "E", "P", None),
    "Под привод": (8, "E", "S", None),
}
CRITERION = re.compile(r"Расчёт!\$([B-I]):\$\1")
REFERENCE = re.compile(r"(?:'([^']+)'!)?\$?([A-Z]{1,3})\$?(\d{1,7})")
PRICE = "=SUMIFS(Расчёт!$J:$J,"
CONTROL = ("Трёхпозиционное", "Аналоговое", "1–100 Ом", "0–10 В", "4–20 мА")


def criteria(formula, grid):
    """Только локальные ссылки текущей матрицы и простые литералы SUMIFS."""
    expression, _, suffix = formula[len(PRICE) :].partition(")")
    args = expression.split(",")
    if len(args) % 2 or len(args) > 16 or not suffix.startswith("*(1-"):
        return {}
    result = {}
    for col, value in zip(args[::2], args[1::2], strict=True):
        field = CRITERION.fullmatch(col)
        if not field or field[1] in result:
            return {}
        if address := REFERENCE.fullmatch(value):
            if address[1] and address[1] != grid.title:
                return {}
            value = grid.text(int(address[3]), address[2])
        elif re.fullmatch(r'"[^"]+"|\d+', value):
            value = value.strip('"')
        else:
            return {}
        if not value:
            return {}
        result[field[1]] = value
    return result


def signals(grid, n, code_col, header):
    """Знаки управления относятся только к своим заголовкам и реальным объединениям."""
    start = 4 if code_col == "I" else 5
    cols = [get_column_letter(i) for i in range(start, start + 5)]
    if not all(
        token in grid.text(header, c).lower()
        for token, c in zip(("точ", "аналог", "100", "10", "20"), cols, strict=True)
    ):
        return {}
    fields = {}
    for label, indices in (("Тип управления", range(2)), ("Обратная связь", range(2, 5))):
        options = [CONTROL[i] for i in indices if grid.text(n, cols[i]) == "+"]
        if options:
            fields[label] = " / ".join(options)
    return fields


def drive_details(grid, n, code_col, header):
    maker = grid.text(n, "A")
    model = grid.text(n, "B").replace("*", "").replace(" с ФБ", " ФБ")
    result = {}
    if maker and maker != "ПНЕВМО ПРИВОД":
        result["Производитель привода"] = maker
    if model:
        result["Модель привода"] = model
    if "ФБ" in model:
        result["Функция безопасности"] = "Есть"
    supply = grid.text(n, "C").translate(str.maketrans("АС", "AC"))
    if m := re.fullmatch(r"(24|220|230)\s*В\s*([AD]C)?", supply):
        result["Напряжение питания"] = m[1]
        if m[2]:
            result["Тип тока"] = m[2]
    force = grid.text(n, "D")
    if code_col == "J" and force.isdigit() and "усилие" in grid.text(header - 2, "D").lower():
        result["Усилие привода"] = force
    result.update(signals(grid, n, code_col, header))
    return result


def related(grid, n, col):
    """Числовые строки под группой приводов. Дальше границы модели не идём."""
    if grid.title != "КПСР ТВВ":
        return {}
    end = grid.span(n, "B").bottom
    for line in range(n + 1, min(end + 2, n + 6)):
        label = grid.text(line, "D")
        value = grid.text(line, col)
        if label.startswith("Перекрываемый перепад") and re.fullmatch(r"\d+(?:[.,]\d+)?", value):
            return {"Перекрываемый перепад давления": value}
        if label.startswith("Время закр") and re.fullmatch(r"\d+(?:\s*/\s*\d+)?", value):
            return {"Время закрытия" if value.isdigit() else "Варианты времени закрытия": value}
        if grid.text(line, "B") and grid.text(line, "B") != grid.text(n, "B"):
            break
    return {}


class Matrices:
    """Привязывает сведения к единственной строке по критериям и контрольной сумме."""

    def __init__(self):
        self.by_row = defaultdict(list)
        self.drives = defaultdict(list)
        self.discounts = {}
        self.accessories = []
        self.stats = Counter()

    def scan(self, archive, sheets, rows, checkpoint):
        @cache
        def index(fields):
            by_key = defaultdict(list)
            for n, raw in rows.items():
                by_key[tuple(flat(raw.get(k)) for k in fields)].append(n)
            return by_key

        days = set()
        # По тем же уже проверенным границам читается исключительно кэш книги.
        cached = load_workbook(archive.fp, read_only=True, data_only=True, keep_links=False)
        try:
            for title, (header, start, discount, code) in LAYOUT.items():
                sheet = sheets[title]
                prices = {}
                for line in cached[title].iter_rows(max_row=sheet.height, max_col=sheet.width):
                    for cell in line:
                        if cell.value is not None:
                            prices[cell.coordinate] = cell.value
                if "Цена РФ (RUB), без НДС" not in flat(prices.get(start + str(header - 1))):
                    raise SourceFormatError(
                        f"{title}: проверьте валюту, режим НДС и заголовки матрицы"
                    )
                day = flat(prices.get("D3" if code or title == "Регуляторы РА" else "E3"))
                if not (match := re.fullmatch(r"[сc]\s*(\d{2}\.\d{2}\.\d{4})", day)):
                    raise SourceFormatError(f"{title}: не определена дата прайса")
                days.add(datetime.strptime(match[1], "%d.%m.%Y").date())
                self.discounts[title] = prices.get(discount + str(header - 1))
                self.read_matrix(sheet, prices, rows, index, header, code)
                checkpoint(0, None)
        finally:
            cached.close()
        if len(days) != 1:
            raise SourceFormatError("Разные даты прайса на листах КПСР")
        return days.pop()

    def read_matrix(self, grid, prices, rows, index, header, code):
        title = grid.title
        # Индекс явных технических строк нужен и для кодов с нулевым кэшем.
        metadata = {}
        group = ""
        for n in range(2, grid.height + 1):
            label = grid.text(n, "B")
            if label.startswith("Клапаны "):
                group = label
            if label.startswith("Обвес -"):
                self.accessories.append(
                    dict(
                        sheet=title,
                        row=n,
                        name=label,
                        description=grid.text(n, "D"),
                        amounts={
                            k: cents(Decimal(str(v)))
                            for k, v in prices.items()
                            if re.fullmatch(r"[K-Y]" + str(n), k)
                            and isinstance(v, (float, int))
                            and v > 0
                        },
                        status="Назначение доплаты не подтверждено",
                    )
                )
            if not code or n <= header or not re.fullmatch(r"[12]\.\d{4}", grid.text(n, code)):
                continue
            entry = dict(
                sheet=title,
                row=n,
                hidden=n in grid.hidden_rows,
                group=group,
                code=grid.text(n, code),
                fields=drive_details(grid, n, code, header),
            )
            metadata[n] = entry
            self.drives[entry["code"]].append(entry)
        for (n, c), cell in grid.cells.items():
            raw = flat(cell.value)
            val = prices.get(cell.coordinate)
            if "#REF!" in raw or val == "#REF!":
                self.stats["ref_errors"] += 1
                continue
            if val == "#N/A":
                self.stats["na_errors"] += 1
                continue
            if not raw.startswith(PRICE):
                continue
            if not isinstance(val, (int, float)) or val <= 0:
                self.stats["nonpositive_or_missing"] += 1
                continue
            self.stats["positive"] += 1
            query = criteria(raw, grid)
            if not query.get("E") or len(query) < 3:
                self.stats["unsupported"] += 1
                continue
            keys = tuple(sorted(query))
            matches = index(keys).get(tuple(query[k] for k in keys), [])
            if len(matches) != 1:
                self.stats["ambiguous" if matches else "unmatched"] += 1
                continue
            row = matches[0]
            col = get_column_letter(c)
            discount = self.discounts[title]
            if not isinstance(discount, (float, int)) or abs(
                Decimal(str(val)) - Decimal(str(rows[row]["J"])) * (1 - Decimal(str(discount)))
            ) > Decimal("0.01"):
                self.stats["inconsistent"] += 1
                continue
            if grid.text(header, col) != query["E"] or (
                code and (n not in metadata or metadata[n]["code"] != query.get("F"))
            ):
                self.stats["misaligned"] += 1
                continue
            record = {
                **metadata.get(n, {}),
                "sheet": title,
                "cell": cell.coordinate,
                "cached": cents(Decimal(str(val))),
                "criteria": query,
                "related": related(grid, n, col),
            }
            self.by_row[row].append(record)
            self.stats["confirmed"] += 1
