# app/infrastructure/sources/vzlet_armatura.py
"""Комплекты арматуры для расходомеров. Исходная калькуляция хранится в наблюдении."""

import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from lxml import etree

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import finish, grids

VERSION = "vzlet-armatura-xlsx-v1"
_CATEGORY = [
    "Контрольно-измерительные приборы",
    "Комплектующие расходомеров",
    "Комплекты присоединительной арматуры",
]
_HEADERS = [
    "номеркомплекта",
    "номенклатура",
    "итого себестоимость, без ндс",
    "к",
    "цена",
    "примечание",
]
_KIT = re.compile(
    r"(?:К-т|Комплект)(?: присоединительной)? арматуры\s*№\s*(?P<number>[1-4])(?P<suffix>-Ф)?\s+"
    r"Д[Уу]\s*(?P<dn>\d+(?:\s*[xх×]\s*\d+)?)\s+для\s+"
    r"(?P<meter>ЭР,\s*ЭМ\s*\(МО и МА\)|ТЭР)(?P<material>\s*\(нерж\.\s*сталь\))?",
    re.I,
)
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def numeric_cells(archive, sheet):
    """Читает исходные десятичные лексемы OOXML до преобразования openpyxl в float."""
    result = {}
    with archive.open(sheet._worksheet_path) as data:
        for _, row in etree.iterparse(
            data,
            events=("end",),
            tag=_NS + "row",
            load_dtd=False,
            resolve_entities=False,
            no_network=True,
        ):
            cells = {}
            for cell in row.iterfind(_NS + "c"):
                col = cell.get("r", "").rstrip("0123456789")
                if col in ("C", "D", "E") and cell.get("t", "n") == "n":
                    cells[col] = cell.findtext(_NS + "v")
            if cells:
                result[int(row.get("r"))] = cells
            row.clear()
            while row.getprevious() is not None:
                del row.getparent()[0]
    return result


def positive(cells, column, r):
    raw = cells.get(column)
    try:
        value = Decimal(raw or "")
        if value.is_finite() and value > 0:
            return value
    except InvalidOperation:
        pass
    raise SourceFormatError(f"{column}{r}: ожидается положительное число")


def kit_row(grid, n, cells, config):
    original = grid.val(n, "B", direct=True)
    name = grid.text(n, "B")
    match = _KIT.fullmatch(name)
    if not match:
        raise SourceFormatError(f"{grid.title}:{n}: не распознано исполнение комплекта")
    number = match["number"]
    suffix = bool(match["suffix"])
    stainless = bool(match["material"])
    ter = match["meter"].upper() == "ТЭР"
    diameters = re.split(r"\s*[xх×]\s*", match["dn"], flags=re.I)
    size = "×".join(diameters)
    execution = number + ("-Ф" if suffix else "")
    compatibility = "ТЭР" if ter else "ЭР, ЭМ (МО и МА)"
    identity_key = f"kit-{number}{'f' if suffix else ''}:dn{'x'.join(diameters)}:{'stainless' if stainless else 'material-unknown'}:{'ter' if ter else 'er-em-mo-ma'}"
    auxiliary = grid.val(n, "A", direct=True)
    if auxiliary is not None and str(auxiliary) != number:
        raise SourceFormatError(f"A{n}: номер расходится с наименованием комплекта")
    cost, final = (positive(cells, col, n) for col in ("C", "E"))
    for col in ("C", "E"):
        if grid.cell(n, col).data_type == "f":
            raise SourceFormatError(f"{col}{n}: ожидается исходная числовая сумма")
    cell_d = grid.cell(n, "D")
    formula = cell_d.value if cell_d is not None and cell_d.data_type == "f" else None
    if formula and formula.replace("$", "").replace(" ", "").upper() != f"=E{n}/C{n}":
        raise SourceFormatError(f"D{n}: неизвестная формула коэффициента")
    derived = bool(formula and not cells.get("D"))
    coefficient = final / cost if derived else positive(cells, "D", n)
    role = config.get("kit_price_role") or "unconfirmed"
    currency = (config.get("commercial") or {}).get("currency")
    if role == "purchase" and not currency:
        raise SourceFormatError("Для подтверждённой цены поставки нужна валюта источника")
    params = {
        "Тип изделия": "Комплект присоединительной арматуры",
        "Номер комплекта": number,
        "Исполнение": execution,
        "Совместимые модели": "ТЭР" if ter else "ЭР, ЭМ",
        "Единица измерения": "компл",
    }
    if not ter:
        params["Совместимые исполнения"] = "МО, МА"
    if stainless:
        params["Материал"] = "Нержавеющая сталь"
    units = {}
    if len(diameters) == 1:
        params["Условный проход"] = size
        units["Условный проход"] = "мм"
    else:
        params["Типоразмер"] = size
        for label, diameter in zip(
            ("Первый условный проход", "Второй условный проход"), diameters, strict=True
        ):
            params[label] = diameter
            units[label] = "мм"
    raw = dict(
        name=f"Комплект присоединительной арматуры №{execution} Ду{size} для ВЗЛЕТ {compatibility}"
        + (", нержавеющая сталь" if stainless else ""),
        unit="компл",
        price_unit="компл",
        price_quantity="1",
        execution=execution,
        size=size,
        variant=params.get("Материал"),
        configuration=compatibility,
        technical_characteristics=f"Комплект присоединительной арматуры №{execution}; Ду{size}; {compatibility}",
        vat_mode="unknown",
        currency=currency,
    )
    terms = {"price_purpose": role, "price_date_origin": "В документе дата не указана"}
    if role == "purchase":
        raw["listed_price"] = str(final)
        terms["price_labels"] = {"listed_price": "Цена поставки"}
    else:
        label = (
            "Расчётная отпускная цена"
            if role == "internal_sale"
            else "Исходная цена (назначение не подтверждено)"
        )
        terms["additional_prices"] = {label: str(final)}
    row = product_row(raw, {}, grid.title, n, chosen="listed_price" if role == "purchase" else None)
    row["source_key"] = identity_key
    row["values"]["category_path"] = _CATEGORY
    row["raw"].update(
        original_name=original,
        auxiliary_kit_number=auxiliary,
        source_price=str(final),
        private_calculation=dict(
            cost_without_vat=str(cost),
            coefficient=str(coefficient),
            coefficient_formula=formula,
            derived=derived,
            note=grid.val(n, "F"),
        ),
        source_terms=terms,
        param=[dict(name=k, value=v, unit=units.get(k)) for k, v in params.items()],
    )
    return row


class VzletArmaturaParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        if len(book.worksheets) != 1:
            raise SourceFormatError("Ожидается один лист с калькуляцией комплектов")
        sheets = list(grids(book, archive, self.settings, checkpoint))
        if len(sheets) != 1 or [sheets[0].text(1, c).casefold() for c in "ABCDEF"] != _HEADERS:
            raise SourceFormatError("Не распознана шапка комплекта арматуры ВЗЛЕТ")
        grid = sheets[0]
        numbers = numeric_cells(archive, book.worksheets[0])
        rows = []
        by_key = defaultdict(list)
        counts = Counter()
        for n in range(2, grid.height + 1):
            if not grid.line(n):
                continue
            row = kit_row(grid, n, numbers.get(n, {}), config)
            by_key[row["source_key"]].append(row)
            rows.append(row)
            counts["coefficient_formulas"] += bool(
                row["raw"]["private_calculation"]["coefficient_formula"]
            )
        issues = []
        for observations in by_key.values():
            for repeated in observations[1:]:
                repeated["primary"] = False
            if len({Decimal(item["raw"]["source_price"]) for item in observations}) < 2:
                continue
            refs = {str(item["row"]): item["raw"]["source_price"] for item in observations}
            diagnostic = (
                "Разные цены одного исполнения в строках "
                + ", ".join(refs)
                + ". Требуется подтверждение."
            )
            for item in observations:
                item["values"].update(
                    listed_price=None,
                    price_flags={"listed_price": "missing"},
                    is_available_in_source=False,
                )
                terms = item["raw"]["source_terms"]
                terms.pop("additional_prices", None)
                terms.update(conflicting_prices=refs, price_status_label=diagnostic)
                issues.append(dict(sheet=grid.title, row=item["row"], message=diagnostic))
        return finish(rows, VERSION, checkpoint, dict(counts), issues)
