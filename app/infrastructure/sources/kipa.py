# app/infrastructure/sources/kipa.py
"""Сводный прайс насосов КИПА либо четыре части одной редакции."""

import re
from collections import Counter, defaultdict

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.kipa import PARTS
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.grandfar import Table, header, repeated, table
from app.infrastructure.sources.kipa_facts import characteristics
from app.infrastructure.sources.matrix_book import Grid, cents, decimal, finish, grids

TITLES = {
    "ЦНК": "Трехскоростные циркуляционные насосы с мокрым ротором",
    "МНВ": "Вертикальные многоступенчатые центробежные насосы",
    "ИНК": "Линейные циркуляционные насосы",
    "ИНЛ": "Линейные циркуляционные насосы",
}
SERIES = {part: {"МНВ", "МНВН"} if part == "MNV" else {tab} for part, tab in PARTS.items()}


def _block(grid: Grid, part: str) -> Table:
    tab = PARTS[part]
    if grid.title.upper() in TITLES and grid.title.upper() != tab:
        raise SourceFormatError(f"{grid.title}!A2: название листа расходится с серией {tab}")
    if header(grid.text(2, "C")) != header(TITLES[tab]) or grid.span(2, "C").right <= 3:
        raise SourceFormatError(f"{grid.title}!C2: неверная шапка насосов {tab}")
    starts = [
        (r, c)
        for (r, c), cell in grid.cells.items()
        if isinstance(cell.value, str) and header(cell.value) in {"модель", "код"}
    ]
    if starts != [(3, 2)] or header(grid.text(3, "B")) != "модель":
        raise SourceFormatError(f"{grid.title}: требуется одна таблица моделей с заголовком B3")
    result = table(grid, 3, 2, False)
    fields = {"DN": "мм", "Напряжение питания": ""}
    if part == "CNK":
        fields.update({"Мощность": "Вт", "Максимальный расход": "м³/ч", "Максимальный напор": "м"})
    else:
        fields.update(
            {"Мощность": "кВт", "Номинальная производительность": "м³/ч", "Номинальный напор": "м"}
        )
        if part == "MNV":
            fields["Материал проточной части"] = ""
        else:
            fields["Частота вращения"] = "об/мин"
    if fields != {label: unit for label, (_, unit) in result.columns.items()}:
        raise SourceFormatError(f"{grid.title}: неверный состав полей или единицы {tab}")
    return result


def read_item(grid: Grid, t: Table, n: int, part: str, columns: dict) -> dict:
    model = grid.text(n, t.model, direct=True)
    prefix = re.match(r"(МНВН|МНВ|ЦНК|ИНК|ИНЛ)(?=\d)", model)
    if not prefix or prefix[0] not in SERIES[part]:
        raise ValueError(f"{t.model}{n}: отсутствует модель или неверная серия для {part}")
    series = prefix[0]
    facts, name, sources = characteristics(grid, t, n, model, series)
    price = decimal(grid.val(n, t.price, direct=True), t.price + str(n))
    if not price or cents(price) == "0.00":
        raise ValueError("нет цены")
    raw = dict(
        brand="КИПА",
        name=name,
        mpn=model,
        model=model,
        series=series,
        unit="шт",
        price_unit="шт",
        price_quantity="1",
        currency="USD",
        vat_mode="included",
        listed_price=cents(price),
    )
    item = product_row(raw, {}, grid.title, n, chosen="listed_price")
    item["source_key"] = model
    item["values"].update(category_path=[grid.text(2, "C"), series], **facts.identity)
    item["raw"].update(
        kipa=True,
        kipa_part=part,
        sheet=grid.title,
        row=n,
        columns=columns,
        price_cell=t.price + str(n),
        group=grid.line(2),
        headings=grid.line(3),
        units=grid.line(t.units_row),
        param=facts.params,
        param_sources=sources,
        modes=facts.modes,
        technical=facts.extra,
        source_terms=dict(single_gross_price=True),
    )
    return item


def _read_sheet(grid: Grid, part: str) -> list[dict]:
    block = _block(grid, part)
    if any(n <= block.units_row for n in grid.hidden_rows):
        raise SourceFormatError(f"{grid.title}: скрыта шапка таблицы")
    columns = {block.model, block.price, *(col for col, _ in block.columns.values())}
    rows = []
    for n in range(block.units_row + 1, grid.height + 1):
        cells = grid.line(n)
        if not cells:
            continue
        if n in grid.hidden_rows or not cells.keys() <= columns:
            raise SourceFormatError(f"{grid.title}:{n}: скрытая строка или лишние данные")
        try:
            rows.append(read_item(grid, block, n, part, cells))
        except ValueError as exc:
            raise SourceFormatError(f"{grid.title}:{n}: {exc}") from exc
    return rows


def _document(parts: dict[str, list[dict]], checkpoint, version: str) -> SourcePriceList:
    rows, issues = [], []
    models = defaultdict(list)
    for code, items in parts.items():
        series = {item["values"]["series"] for item in items}
        if series != SERIES[code]:
            raise SourceFormatError(
                f"{code}: ожидаются серии {', '.join(sorted(SERIES[code]))}, "
                f"получены {', '.join(sorted(series)) or 'пустой лист'}"
            )
        for item in items:
            models[item["source_key"]].append(item)
            rows.append(item)
    for group in models.values():
        if len(group) > 1:
            repeated(group, issues)
    for item in rows:
        item["source_details"] = dict(
            profile="kipa_xlsx", name=item["values"]["name"], params=item["raw"]["param"]
        )
    return finish(
        rows,
        version,
        checkpoint,
        dict(
            structured_only=True,
            series=dict(Counter(r["values"]["series"] for r in rows)),
            kipa_series=dict(Counter(r["values"]["series"] for r in rows if r["primary"])),
        ),
        issues,
    )


class KipaParser(GenericParser):
    version = "kipa-xlsx-v2"

    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        code = config.get("kipa_part")
        if code is not None and code not in PARTS:
            raise SourceFormatError(f"Неизвестный код книги КИПА {code}")
        required = {code} if code else set(PARTS)
        parts = {}
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                raise SourceFormatError(f"{sheet.title}: скрытый лист КИПА")
        for grid in grids(book, archive, self.settings, checkpoint):
            marker = grid.text(2, "A").upper().replace("МНВ(Н)", "МНВ")
            part = next((p for p, label in PARTS.items() if marker == label), None)
            if not part or part not in required:
                raise SourceFormatError(f"{grid.title}!A2: неожиданный раздел КИПА {marker}")
            if part in parts:
                raise SourceFormatError(f"{grid.title}: повторён раздел {marker}")
            parts[part] = _read_sheet(grid, part)
        if missing := required - parts.keys():
            labels = ", ".join(sorted(PARTS[p] for p in missing))
            raise SourceFormatError(f"Нет листа {labels}. Предыдущий прайс оставлен действующим")
        return _document(parts, checkpoint, self.version)

    def combine(self, parts: dict[str, SourcePriceList]) -> SourcePriceList:
        if parts.keys() != PARTS.keys():
            raise SourceFormatError("Требуется комплект CNK, MNV, INK и INL")
        rows = {code: list(parts[code].rows) for code in PARTS}
        return _document(rows, lambda *_: None, self.version)
