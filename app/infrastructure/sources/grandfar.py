# app/infrastructure/sources/grandfar.py
"""Прайс насосов и автоматических трубных муфт GRANDFAR в USD с НДС."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from openpyxl.utils import get_column_letter

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.characteristics import key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.grandfar_facts import Characteristics, positive
from app.infrastructure.sources.matrix_book import Grid, cents, finish, flat, grids
from app.infrastructure.sources.santech.rules import dates

VERSION = "grandfar-xlsx-v2"
BRAND = "GRANDFAR"
MAKER = "GRANDFAR GROUP"
# Заголовки указывают единицы в отдельной строке, кроме питания и частоты вращения.
UNITS = {
    "DN": ("мм", "дюйм"),
    "Напряжение питания": ("",),
    "Мощность": ("Вт", "кВт"),
    "Ток": ("А",),
    "Максимальный расход": ("м³/ч",),
    "Номинальная производительность": ("м³/ч",),
    "Максимальный напор": ("м",),
    "Номинальный напор": ("м",),
    "Частота вращения": ("", "об/мин"),
    "Материал рабочего колеса": ("",),
    "Материал патрубков": ("",),
    "Материал проточной части": ("",),
    "Максимальное рабочее давление": ("бар",),
    "Максимальный размер частиц": ("мм",),
    "Размер направляющих муфты": ("дюйм",),
}
HEADERS = {
    **{key(label): label for label in UNITS},
    "максимальная производ-ть": "Максимальный расход",
    "максимальная производительность": "Максимальный расход",
    "номинальная производ-ть": "Номинальная производительность",
    "номинальная частота вращения": "Частота вращения",
    "размер присеодинения": "DN",
    "размер присоединения": "DN",
    "размер направляющих": "Размер направляющих муфты",
}
HORIZONTAL = ("CHT", "CHI", "CHL", "CHJ")
NOMINAL = frozenset({"GTD", "CDL", "CDLF", *HORIZONTAL})
TYPES = {
    ("GEB", "GEM", "MEGA"): "циркуляционный интеллектуальный",
    ("GS", "UPS"): "циркуляционный трёхскоростной",
    ("GTD",): "линейный циркуляционный",
    ("CDL", "CDLF"): "вертикальный многоступенчатый центробежный",
    HORIZONTAL: "горизонтальный многоступенчатый центробежный",
    ("GF", "GFm"): "консольно-моноблочный центробежный",
    ("GSM",): "центробежный консольного типа",
    ("WQ", "WQK"): "погружной канализационный",
    ("ACS",): "трубная автоматическая",
}
BY_SERIES = {s: name for series, name in TYPES.items() for s in series}


@dataclass(frozen=True)
class Table:
    model: str
    price: str
    units_row: int
    columns: dict[str, tuple[str, str]]
    accessory: bool
    context: str


def header(text: str) -> str:
    return key(text.replace("_x000D_", " "))


def table(grid: Grid, row: int, start: int, accessory: bool) -> Table:
    model = get_column_letter(start)
    labels = {}
    for c in range(start + 1, grid.width + 1):
        col = get_column_letter(c)
        text = header(grid.text(row, col))
        if text == "цена":
            break
        label = HEADERS.get(text)
        if not label or label in labels:
            raise SourceFormatError(f"{grid.title}!{col}{row}: неизвестное или повторное поле")
        labels[label] = col
    else:
        raise SourceFormatError(f"{grid.title}!{model}{row}: не найдена цена")
    units_row = next(
        (n for n in range(row + 1, row + 4) if header(grid.text(n, col)) == "usd с ндс"), None
    )
    if not units_row:
        raise SourceFormatError(f"{grid.title}!{col}: требуется заголовок USD с НДС")
    fields = {}
    for name, letter in labels.items():
        read = header(grid.text(units_row, letter, direct=True))
        unit = next((u for u in UNITS[name] if key(u) == read), None)
        if unit is None:
            raise SourceFormatError(f"{grid.title}!{letter}{units_row}: неожиданная единица")
        fields[name] = (letter, unit)
    required = (
        {"DN", "Размер направляющих муфты"}
        if accessory
        else {"DN", "Напряжение питания", "Мощность"}
    )
    if not required <= fields.keys() or accessory and required != fields.keys():
        raise SourceFormatError(f"{grid.title}!{model}{row}: не распознан состав таблицы")
    context = header(" ".join(str(v) for v in grid.line(row - 1).values()))
    return Table(model, col, units_row, fields, accessory, context)


def tables(grid: Grid) -> list[Table]:
    result = []
    for (row, col), cell in grid.cells.items():
        if isinstance(cell.value, str) and (label := header(cell.value)) in {"модель", "код"}:
            result.append(table(grid, row, col, label == "код"))
    if not result or len({t.model for t in result}) != len(result):
        raise SourceFormatError(f"{grid.title}: не распознано расположение таблиц GRANDFAR")
    return result


def designation(model: str, block: Table) -> tuple[str, str]:
    match = re.match(r"^\d*([A-Za-z]+)(?=[-\d])", model)
    series = match[1] if match else None
    if series not in BY_SERIES or (series == "ACS") != block.accessory:
        raise SourceFormatError(f"Не распознано обозначение GRANDFAR {model!r}")
    if not block.accessory:
        hydraulic = (
            {"Номинальная производительность", "Номинальный напор"}
            if series in NOMINAL
            else {"Максимальный расход", "Максимальный напор"}
        )
        if not hydraulic <= block.columns.keys():
            raise SourceFormatError(f"{model}: проверьте колонки производительности и напора")
    return series, BY_SERIES[series]


def characteristics(
    block: Table, cells: dict, series: str, model: str, kind: str, warnings: dict
) -> Characteristics:
    facts = Characteristics()
    facts.add("Бренд", BRAND)
    facts.add("Производитель", MAKER)
    facts.add("Серия", series)
    facts.add("Модель", model)
    facts.add("Единица измерения", "шт")
    if block.accessory:
        facts.add("Тип изделия", "Муфта " + kind)
    else:
        facts.add("Тип изделия", "Насос")
        facts.add("Тип насоса", kind)
        if "мокрым" in block.context and "ротор" in block.context:
            facts.add("Тип ротора", "Мокрый")
        if series in {"GS", "UPS"}:
            facts.add("Количество скоростей", "3", "шт")
            facts.modes = [{}, {}, {}]
    for name, (col, unit) in block.columns.items():
        value = flat(cells.get(col))
        if name == "Ток" and value == "-":
            continue
        try:
            facts.read(name, value, unit)
        except ValueError as exc:
            warnings[col] = f"{name}: {exc}"
    return facts


def price(value, data_type: str, col: str, warnings: dict) -> str | None:
    if data_type == "e":
        warnings[col] = "Ошибка Excel вместо цены"
        return None
    try:
        amount = cents(Decimal(positive(flat(value).removeprefix("$"))))
        if Decimal(amount) > 0:
            return amount
    except ValueError:
        pass
    warnings[col] = "Недостоверная цена"
    return None


def observation(grid: Grid, block: Table, n: int, issues: list, counts: Counter) -> dict | None:
    line = grid.line(n)
    columns = [block.model, *(c for c, _ in block.columns.values()), block.price]
    cells = {c: line[c] for c in columns if c in line}
    if not cells:
        return None
    model = flat(cells.get(block.model))
    series, kind = designation(model, block)
    warnings = {}
    if "*" in model:
        warnings[block.model] = "Звёздочка оставлена в обозначении"
        counts["starred_models"] += 1
    facts = characteristics(block, cells, series, model, kind, warnings)
    name = f"{'Муфта' if block.accessory else 'Насос'} {kind} {BRAND} {model}"
    if block.accessory:
        for field in ("size", "execution"):
            if field in facts.identity:
                name += ", " + facts.identity[field].replace(".", ",")
    value = cells.get(block.price)
    cell = grid.cell(n, block.price, direct=True)
    amount = price(value, cell.data_type if cell else "", block.price, warnings)
    counts["three_speed_rows"] += bool(facts.modes)
    counts["couplings"] += block.accessory
    counts["text_dollar_prices"] += flat(value).startswith("$")
    counts["invalid_prices"] += amount is None
    raw = dict(
        name=name,
        article=model,
        model=model,
        series=series,
        brand=BRAND,
        manufacturer=MAKER,
        unit="шт",
        price_unit="шт",
        price_quantity="1",
        currency="USD",
        vat_mode="included",
        listed_price=amount,
    )
    # У параллельных таблиц физические номера строк совпадают. Сохраняем обе координаты.
    sheet = f"{grid.title} · {block.model}:{block.price}" if block.accessory else grid.title
    item = product_row(raw, {}, sheet, n, chosen="listed_price")
    # В наблюдении эти признаки уже есть в param. Для сопоставления они нужны в _identity.
    item["values"].update(technical_characteristics=kind, **facts.identity)
    item["source_key"] = model
    item["values"]["category_path"] = [
        "Насосное оборудование",
        "Муфты" if block.accessory else "Насосы",
        kind,
        series,
    ]
    if amount is None:
        item["values"]["price_flags"]["listed_price"] = "invalid"
        item["observed_prices"]["listed_price"] = "invalid"
    item["raw"].update(
        sheet=grid.title,
        row=n,
        columns=cells,
        price_cell=f"{block.price}{n}",
        source_price=value,
        source_terms={"single_gross_price": True},
        param=facts.params,
        **facts.extra,
    )
    if facts.modes:
        item["raw"]["modes"] = facts.modes
    for letter, message in warnings.items():
        issues.append(
            dict(sheet=grid.title, row=n, message=f"{letter}{n}: {message} ({cells.get(letter)})")
        )
    return item


def repeated(group: list[dict], issues: list) -> None:
    first = group[0]
    for item in group[1:]:
        item["primary"] = False
    if all(item["raw"]["columns"] == first["raw"]["columns"] for item in group[1:]):
        return
    refs = [f"{i['raw']['sheet']}!{i['raw']['price_cell']}" for i in group]
    reason = "Различаются данные одной модели: " + ", ".join(refs)
    common = [p for p in first["raw"]["param"] if all(p in r["raw"]["param"] for r in group)]
    different = {
        k
        for k in ("size", "configuration", "variant", "execution")
        if len({r["values"].get(k) for r in group}) > 1
    }
    for item in group:
        for field in different:
            item["values"].pop(field, None)
        item["raw"]["param"] = common
        item["values"].update(
            listed_price=None, price_flags={"listed_price": "invalid"}, is_available_in_source=False
        )
        item["raw"]["source_terms"] = {"price_status_label": reason}
        issues.append(dict(sheet=item["sheet"], row=item["row"], message=reason))


class GrandfarParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        rows, issues = [], []
        counts = Counter()
        groups = defaultdict(list)
        for grid in grids(book, archive, self.settings, checkpoint):
            counts["sheets"] += 1
            counts["merges"] += grid.merge_count
            for block in tables(grid):
                counts["tables"] += 1
                for n in range(block.units_row + 1, grid.height + 1):
                    if item := observation(grid, block, n, issues, counts):
                        rows.append(item)
                        groups[item["source_key"]].append(item)
        for group in groups.values():
            if len(group) > 1:
                repeated(group, issues)
        extra = dict(counts)
        file_dates = dates(config.get("original_filename") or "")
        if len(file_dates) == 1:
            extra["filename_date"] = file_dates.pop().isoformat()
        return finish(rows, VERSION, checkpoint, extra, issues)
