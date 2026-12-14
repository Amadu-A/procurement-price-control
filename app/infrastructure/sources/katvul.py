# app/infrastructure/sources/katvul.py
"""Матрицы и параллельные таблицы минераловатной теплоизоляции CUTWOOL."""

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from openpyxl.utils import get_column_letter as col

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import cents, finish, grids, money

VERSION = "katvul-insulation-v1"
BRAND = "CUTWOOL"
MAKER = "ООО «КАТВУЛ»"
MARKING = re.compile(
    r"CUTWOOL\s*®?\s*((?:CL|FO|FT|MT|MP)(?:-[A-Z]+)*(?:\s+(?:OUTSIDE|\(НФ\)))?)\s+[МM]\s*(\d+)",
    re.I,
)
DOCS = {
    "CL-Protect": "https://cutwool.ru/tsilindry-fol-girovannye-negoryuchie",
    "CL-Protect Outside": "https://cutwool.ru/tsilindry-dlya-otkrytogo-vozdukha",
}


def date_in(value):
    m = re.search(r"(?<!\d)(\d{2})[._-](\d{2})[._-](\d{4})(?!\d)", value)
    return datetime.strptime(".".join(m.groups()), "%d.%m.%Y").date() if m else None


@dataclass(frozen=True)
class Block:
    column: int
    right: int
    header: int
    title: str
    series: str
    grade: str
    kind: str
    cover: str
    date: str
    angle: str | None


def blocks(grid):
    for (r, c), cell in grid.cells.items():
        title = grid.text(r, col(c), direct=True)
        if not isinstance(cell.value, str) or "CUTWOOL" not in title:
            continue
        axis = grid.text(r + 1, col(c), direct=True).casefold()
        if not ("трубы" in axis or "название продукта" in axis):
            continue
        text = title.replace("MР", "MP").replace("МР", "MP")
        mark = MARKING.search(text)
        if not mark:
            raise SourceFormatError(f"{grid.title}:{cell.coordinate}: не распознаны серия и марка")
        series = mark[1].upper().replace("PROTECT", "Protect").replace("OUTSIDE", "Outside")
        right = grid.span(r, col(c)).right
        day = next(
            (d for n in range(c, right + 1) if (d := date_in(grid.text(r - 1, col(n))))), None
        )
        if not day:
            raise SourceFormatError(f"{grid.title}:{cell.coordinate}: отсутствует дата блока")
        kind = {
            "CL": "Цилиндр теплоизоляционный",
            "FO": "Отвод теплоизоляционный",
            "FT": "Тройник теплоизоляционный",
            "MP": "Мат прошивной",
            "MT": "Мат ламельный" if "LAM" in series else "Мат фольгированный",
        }[series[:2]]
        lower = title.casefold()
        if "неармирован" in lower:
            cover = "неармированная фольга"
        elif "без покрытия" in lower:
            cover = "без покрытия"
        elif "стеклоткан" in lower:
            cover = (
                "стеклоткань с двух сторон"
                if series == "MP"
                else (
                    "стеклоткань и негорючее фольгированное покрытие"
                    if "Protect" in series
                    else "стеклоткань и фольга"
                )
            )
        elif "усиленн" in lower:
            cover = "усиленное защитное фольгированное покрытие"
        elif "фольг" in lower:
            cover = "фольгированное покрытие"
        else:
            cover = ""
        angle = re.search(r"(\d+)\s*гр", lower)
        yield Block(
            c,
            right,
            r,
            title,
            series,
            "М" + mark[2],
            kind,
            cover,
            day.isoformat(),
            angle[1] if angle else None,
        )


def base_facts(b):
    terms = {
        "Бренд": (BRAND, None),
        "Производитель": (MAKER, None),
        "Тип изделия": (b.kind, None),
        "Серия": (b.series, None),
        "Марка": (b.grade, None),
        "Материал": ("минеральная базальтовая вата", None),
    }
    if b.cover:
        terms["Тип покрытия"] = (b.cover, None)
    if "стеклоткан" in b.cover:
        terms["Наличие стеклоткани"] = ("да", None)
    if "неармирован" in b.cover:
        terms["Армирование покрытия"] = ("нет", None)
    if "негорюч" in b.title.casefold():
        terms["Негорючее исполнение"] = ("да", None)
    if "(нг)" in b.title.casefold():
        terms["Группа горючести"] = ("НГ", None)
    if "Outside" in b.series:
        terms["Применение на открытом воздухе"] = ("да", None)
    if b.angle:
        terms["Угол отвода"] = (b.angle, "град")
    return terms


def item(grid, b, r, column, params, name, dimensions, unit, price, terms, extra):
    matrix = not b.kind.startswith("Мат")
    vat = "unknown" if matrix else "included"
    values = dict(
        name=name,
        brand=BRAND,
        manufacturer=MAKER,
        series=b.series,
        mark=b.grade,
        variant=b.kind,
        execution=b.cover or None,
        size=dimensions,
        unit=unit,
        price_unit=unit,
        price_quantity="1",
        currency="RUB",
        listed_price=cents(price),
        vat_mode=vat,
        pack_quantity=terms.get("package_conversion", {}).get("quantity"),
    )
    if not matrix:
        values["price_with_vat"] = values["listed_price"]
    if "Техническое обозначение" in params:
        values["model"] = params["Техническое обозначение"][0]
    row = product_row(values, {}, grid.title, r)
    row["source_key"] = fingerprint(
        [BRAND, b.kind, b.series, b.grade, b.cover, b.angle, dimensions]
    )
    row["values"]["category_path"] = [b.kind, b.series, b.grade]
    row["sheet"] = f"{grid.title} · {col(column)}"
    row["raw"].update(
        sheet=grid.title,
        row=r,
        price_cell=f"{col(column)}{r}",
        source_price=cents(price),
        block_title=b.title,
        date_cell=grid.anchor(b.header - 1, col(b.right)),
        block_date=b.date,
        source_terms={**terms, "price_date": b.date},
        param=[dict(name=k, value=str(v), unit=u) for k, (v, u) in params.items()],
        **extra,
    )
    return row


def matrix_rows(grid, b, stats):
    diams = col(b.column)
    first = b.header + 3
    heights = {n: money(grid.val(b.header + 1, col(n))) for n in range(b.column + 1, b.right + 1)}
    unit = "м" if b.series.startswith("CL") else "шт."
    for n in heights:
        header = grid.text(b.header + 2, col(n)).lower().replace(" ", "")
        if header != ("руб/м.п." if unit == "м" else "руб/шт."):
            raise SourceFormatError(f"{grid.title}:{col(n)}: неизвестная единица цены")
    for r in range(first, grid.height + 1):
        diameter = grid.val(r, diams, direct=True)
        if diameter is None:
            # Строка соседней матрицы подтверждает существование оси, но не изделия этого блока.
            if any(
                isinstance(c.value, (float, int)) for (rr, _), c in grid.cells.items() if rr == r
            ):
                stats["empty"] += len(heights)
            continue
        if not isinstance(diameter, (float, int)):
            continue
        for n, thickness in heights.items():
            raw = grid.val(r, col(n), direct=True)
            if raw is None:
                stats["empty"] += 1
                continue
            amount = money(raw)
            if not amount:
                stats["zero"] += 1
                continue
            if amount < 0:
                raise SourceFormatError(f"{grid.title}:{col(n)}{r}: отрицательная цена")
            params = base_facts(b)
            params["Диаметр изолируемой трубы"] = (str(diameter), "мм")
            params["Толщина теплоизоляции"] = (str(thickness), "мм")
            extra = {}
            if b.series in DOCS:
                params["Длина"] = ("1000", "мм")
                params["Техническое обозначение"] = (
                    f"CUTWOOL {b.series} {b.grade}-{diameter}.{thickness}.1000",
                    None,
                )
                extra["series_document"] = DOCS[b.series]
            if b.angle and b.column > 1:
                note = grid.text(r, col(b.column - 1))
                if "зарез" in note.casefold():
                    params["Конструктивное примечание"] = (note, None)
            size = f"Ø{diameter}×{thickness} мм"
            name = f"{b.kind}{' ' + b.angle + '°' if b.angle else ''} {BRAND} {b.series} {b.grade}, Ø{diameter} мм, толщина {thickness} мм"
            if b.cover:
                name += ", " + b.cover
            stats["priced"] += 1
            yield item(grid, b, r, n, params, name, size, unit, amount, {}, extra)


def mat_rows(grid, b, stats, issues):
    start = b.column
    if (
        tuple(
            grid.text(b.header + 2, col(start + n), direct=True).casefold()
            for n in (3, 4, 5, 9, 10)
        )
        != ("длина", "ширина", "толщина", "м2", "упаковка")
        or "с ндс" not in grid.text(b.header + 1, col(start + 9)).casefold()
    ):
        raise SourceFormatError(f"{grid.title}: не распознаны столбцы размеров, упаковки и НДС")
    for r in range(b.header + 3, grid.height + 1):
        cells = [grid.val(r, col(start + n), direct=True) for n in range(3, 11)]
        if not any(v is not None for v in cells):
            continue
        if not isinstance(cells[0], (int, float)):
            continue
        length, width, thick, pieces, area, volume, price, pack = map(money, cells)
        if min(length, width, thick, pieces, area, volume, price, pack) <= 0:
            raise SourceFormatError(f"{grid.title}:{r}: неположительное значение в таблице матов")
        errors = []
        if area != length * width * pieces / 1000000 or abs(volume - area * thick / 1000) > Decimal(
            "0.000001"
        ):
            errors.append("Геометрия упаковки расходится с размерами матов.")
        if cents(pack) != cents(price * area):
            errors.append("Исходная цена упаковки отличается от произведения цены м² на площадь.")
        issues.extend(dict(sheet=grid.title, row=r, message=e) for e in errors)
        stats["pack_discrepancies"] += len(errors)
        facts = base_facts(b)
        for label, x, u in (
            ("Длина", length, "мм"),
            ("Ширина", width, "мм"),
            ("Толщина теплоизоляции", thick, "мм"),
            ("Количество в упаковке", pieces, "шт"),
            ("Площадь упаковки", area, "м²"),
            ("Объем упаковки", volume, "м³"),
        ):
            facts[label] = (str(x), u)
        size = f"{length}×{width}×{thick} мм"
        designation = f"CUTWOOL {b.series} {b.grade}-{length}.{thick}.{width}"
        facts["Техническое обозначение"] = (designation, None)
        terms = {
            "pack_informational": True,
            "pack_price": cents(pack),
            "pack_area_m2": str(area),
            "pack_volume_m3": str(volume),
            "pack_pieces": str(pieces),
        }
        if not any("Геометрия" in e for e in errors):
            terms["package_conversion"] = {
                "unit": "упак.",
                "content_unit": "м²",
                "quantity": str(area),
                "price": cents(pack),
            }
        extra = dict(
            source_cells={col(start + n): grid.val(r, col(start + n)) for n in range(3, 11)},
            pack_price_cell=f"{col(start + 10)}{r}",
            source_product=grid.text(r, col(start)),
            diagnostics=errors,
        )
        stats["mats"] += 1
        yield item(
            grid,
            b,
            r,
            start + 9,
            facts,
            f"{b.kind} {BRAND} {b.series} {b.grade}, {size}",
            size,
            "м²",
            price,
            terms,
            extra,
        )


class KatvulParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        rows = []
        issues = []
        coverage = {}
        dates = []
        filename_day = date_in(config.get("original_filename", ""))
        for grid in grids(book, archive, self.settings, checkpoint):
            reports = []
            for b in blocks(grid):
                counts = Counter()
                mat = b.kind.startswith("Мат")
                rows.extend(
                    mat_rows(grid, b, counts, issues) if mat else matrix_rows(grid, b, counts)
                )
                if len(rows) > self.settings.upload_max_rows:
                    raise SourceFormatError("Превышен лимит товарных строк")
                if not counts["priced"] and not counts["mats"]:
                    raise SourceFormatError(f"{grid.title}: отсутствуют цены блока {b.series}")
                reports.append(dict(series=b.series, grade=b.grade, date=b.date, **counts))
                dates.append(b.date)
                checkpoint(len(rows), None)
            if not reports:
                raise SourceFormatError(f"{grid.title}: не найдены таблицы CUTWOOL")
            coverage[grid.title] = reports
        if filename_day and {filename_day.isoformat()} != set(dates):
            issues.append(
                dict(
                    message="Дата имени файла отличается от дат товарных таблиц.",
                    filename_date=filename_day.isoformat(),
                )
            )
        parsed = finish(
            rows,
            VERSION,
            checkpoint,
            dict(
                sheet_coverage=coverage,
                filename_date=filename_day.isoformat() if filename_day else None,
            ),
            issues,
        )
        return replace(parsed, price_date=datetime.fromisoformat(min(dates)).date())
