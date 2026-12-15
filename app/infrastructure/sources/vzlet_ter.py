# app/infrastructure/sources/vzlet_ter.py
"""Две геометрии прайса ВЗЛЕТ ТЭР. Строки фильтра входят в публикацию."""

from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal
from statistics import median

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.vzlet_ter import NK, configuration
from app.domain.xlsx_profile import header_key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import Grid, cents, decimal, finish, flat, grids
from app.infrastructure.sources.santech.rules import dates

HEADERS = {
    "код": "code",
    "наименование для печати": "printed",
    "номенклатура": "nom",
    "характеристика": "configuration",
    "цена": "amount",
    "валюта": "currency",
}


def layout(grid: Grid):
    cols = {}
    days = set()
    header = {}
    for n in range(1, min(30, grid.height) + 1):
        for col, v in grid.line(n).items():
            days.update(dates(v))
            token = header_key(v)
            if field := HEADERS.get(token):
                cols[field] = col
            header.setdefault(col, []).append(token)
        if len(cols) == len(HEADERS):
            labels = header[cols["amount"]]
            if not {"продажная взлет", "не включает ндс", "руб"} <= set(labels) or len(days) != 1:
                raise SourceFormatError("Не подтверждены дата, ценовая группа ВЗЛЕТ, рубли или НДС")
            return n, cols, days.pop()
    raise SourceFormatError("Не распознаны заголовки ВЗЛЕТ ТЭР")


def position(grid, n, cols, filename, day):
    data = {field: grid.val(n, col) for field, col in cols.items()}
    if not all(flat(x) for x in data.values()):
        raise ValueError("Неполная строка комплектации")
    price = decimal(data["amount"], "Цена")
    if (
        price <= 0
        or price != Decimal(cents(price))
        or header_key(data["currency"]) not in {"руб", "rub"}
    ):
        raise ValueError("Ожидалась положительная цена в рублях с точностью до копейки")
    spec = configuration(*(flat(data[k]) for k in ("nom", "printed", "configuration")))
    dn = spec.get("Условный проход")
    row = product_row(
        dict(
            name=spec.title(),
            article=flat(data["code"]),
            brand="ВЗЛЕТ",
            series="ТЭР",
            model=f"ТЭР Ду{dn}",
            unit="шт",
            price_unit="шт",
            price_quantity="1",
            currency="RUB",
            vat_mode="excluded",
            price_without_vat=cents(price),
        ),
        {},
        grid.title,
        n,
        chosen="price_without_vat",
    )
    row["source_key"] = spec.signature()
    row["values"].update(
        configuration_key=row["source_key"],
        category_path=["Расходомеры-счётчики", "ВЗЛЕТ ТЭР", f"Ду{dn}"],
    )
    row["raw"].update(
        filename=filename,
        sheet=grid.title,
        row=n,
        columns=grid.line(n),
        hidden=n in grid.hidden_rows,
        nomenclature=data["nom"],
        printed_name=data["printed"],
        source_configuration=data["configuration"],
        source_code=data["code"],
        source_price=str(data["amount"]),
        source_currency=data["currency"],
        dn=dn,
        param=list(spec.facts.values()),
        unknown=spec.unknown + (["НК"] if spec.get("Материал кабельного ввода") == NK else []),
        contradictions=spec.conflicts,
        source_terms=dict(
            price_date=day.isoformat(),
            price_labels={"price_without_vat": "Продажная (ВЗЛЕТ) без НДС"},
        ),
    )
    return row


def diagnostics(rows, issues):
    levels = defaultdict(list)
    for row in rows:
        levels[row["raw"]["dn"]].append(Decimal(row["values"]["price_without_vat"]))
    medians = {k: median(v) for k, v in levels.items()}
    observed = {}
    counts = Counter()
    unknown = Counter()
    for row in rows:
        raw = row["raw"]
        price = Decimal(row["values"]["price_without_vat"])
        key = row["source_key"]
        if key in observed:
            if observed[key] != (price, raw["source_code"]):
                raise SourceFormatError(
                    f"{row['sheet']}:{row['row']}: разные цены или коды одной комплектации"
                )
            row["primary"] = False
        observed[key] = (price, raw["source_code"])
        unknown.update(raw["unknown"])
        counts["hidden_rows"] += int(raw["hidden"])
        counts["partial_rows"] += bool(raw["unknown"] or raw["contradictions"])
        counts["extracted_parameters"] += len(raw["param"])
        messages = []
        if raw["contradictions"]:
            counts["conflicting_rows"] += 1
            messages.append("Печатное имя расходится с характеристикой. Требуется уточнение")
        if price * 2 < medians[raw["dn"]]:
            counts["unconfirmed_prices"] += 1
            message = "Цена ниже половины медианы по Ду. Требуется подтверждение"
            messages.append(message)
            raw["source_terms"].update(unconfirmed_price=True, price_status_label=message)
            raw["source_terms"]["price_labels"]["price_without_vat"] += " · требуется подтверждение"
        issues.extend(dict(sheet=row["sheet"], row=row["row"], message=s) for s in messages)
    return dict(counts, unknown_options=dict(unknown), diameters=len(levels))


class VzletTerParser(GenericParser):
    version = "vzlet-ter-v1"

    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        sheets = list(grids(book, archive, self.settings, checkpoint))
        if len(sheets) != 1:
            raise SourceFormatError("Ожидается один товарный лист ВЗЛЕТ ТЭР")
        grid = sheets[0]
        last, cols, day = layout(grid)
        rows = []
        issues = []
        for n in range(last + 1, grid.height + 1):
            line = grid.line(n)
            if not line or (
                not rows and all(flat(v) == str(i) for i, v in enumerate(line.values(), 1))
            ):
                continue
            if n % 128 == 0:
                checkpoint(len(rows), None)
            try:
                rows.append(position(grid, n, cols, config.get("original_filename"), day))
            except ValueError as exc:
                raise SourceFormatError(f"{grid.title}:{n}: {exc}") from exc
        extra = diagnostics(rows, issues)
        extra.update(merged_ranges=grid.merge_count, header_notes=grid.line(1))
        return replace(finish(rows, self.version, checkpoint, extra, issues), price_date=day)
