# app/infrastructure/sources/coded_xlsx.py
"""Трёхколоночные серии с полным кодом в отдельной ячейке и разными условиями цены."""

import re
from collections import Counter
from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.application.import_profile import lotar_date
from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.xlsx_profile import ZENON_SKU, header_key
from app.infrastructure.sources.generic import GenericParser, mark_duplicate, product_row
from app.infrastructure.sources.matrix_book import Grid, finish, flat, grids
from app.infrastructure.sources.santech.rules import prices

_CONNECTION = re.compile(
    r"(?P<pair>(?:нр|вр|[сc]в)/(?:нр|вр|[сc]в)),\s*"
    r'(?P<size>[\d_/]+")\s*\((?P<seal>PTFE|конусная)\),\s*'
    r"(?P<steel>AISI\d+\w*)\s*\((?P<cast>[\w-]+)\)",
    re.I,
)


def sheet_grid(parser, book, archive, checkpoint, title, header, labels) -> Grid:
    if book.sheetnames != [title] or book.active.sheet_state != "visible":
        raise SourceFormatError(f"Ожидается один лист «{title}»")
    (grid,) = grids(book, archive, parser.settings, checkpoint)
    # В исходном XML Зенона есть A5, хотя A4:A5 объединены. Берём саму ячейку.
    actual = [header_key(grid.val(header, col, direct=True)) for col in "ABC"]
    if grid.width != 3 or actual != [header_key(label) for label in labels]:
        raise SourceFormatError(
            f"{title}, строка {header}. Проверьте столбцы «{'», «'.join(labels)}»"
        )
    return grid


def amount(value, coordinate: str) -> tuple[str | None, str]:
    number, status = prices(value)
    if status == "invalid" or (number and Decimal(number).normalize().as_tuple().exponent < -2):
        raise SourceFormatError(f"{coordinate}. Ожидается цена в рублях с точностью до копеек")
    if number is not None and not Decimal(number):
        return None, "zero"
    return number, status


def append(rows, seen, grid, n, data, field, path, status, terms, **extra):
    item = product_row(dict(data, currency="RUB", vat_mode="unknown"), {}, grid.title, n, field)
    item["values"].update(category_path=path, source_price_status=status)
    item["raw"].update(
        columns=grid.line(n), source_terms=terms, source_price_status=status, **extra
    )
    mark_duplicate(item, seen)
    rows.append(item)
    return item


def document(version, day, checkpoint, rows, **metadata) -> SourcePriceList:
    counts = Counter(r["raw"]["source_price_status"] for r in rows if r["primary"])
    metadata.update(
        price_status_counts=dict(counts),
        repeated_codes=len({r["source_key"] for r in rows if not r["primary"]}),
        source_rows=len(rows),
    )
    return replace(finish(rows, version, checkpoint, metadata, []), price_date=day)


def fitting_facts(name: str) -> list[dict]:
    found = _CONNECTION.search(name)
    if not found:
        return []
    seal = found["seal"]
    attrs = {
        "Тип присоединения": found["pair"].casefold().replace("c", "с"),
        "Размер": found["size"],
        "Материал уплотнения" if seal.upper() == "PTFE" else "Тип уплотнения": seal,
        "Марка стали": found["steel"],
        "Обозначение материала": found["cast"],
    }
    if name.casefold().startswith("американка "):
        attrs["Тип изделия"] = "Американка"
    return [dict(name=k, value=v) for k, v in attrs.items()]


class LotarParser(GenericParser):
    version = "lotar-v1"

    def read_book(self, book, archive, config, checkpoint):
        grid = sheet_grid(
            self,
            book,
            archive,
            checkpoint,
            "Лист_1",
            1,
            ("Наименование", "ТОП ПРАЙС ВЗЛЕТ-МСК", "Артикул"),
        )
        day = lotar_date(config.get("original_filename") or "")
        recipient = config.get("recipient_organization_guid")
        terms = dict(
            price_date=day.isoformat(),
            price_date_source="filename",
            personal_recipient="ВЗЛЕТ-МСК",
            requires_recipient_match=True,
            price_labels={"listed_price": "Персональная цена ВЗЛЕТ-МСК"},
        )
        rows, seen = [], {}
        for n in range(2, grid.height + 1):
            if n % 256 == 0:
                checkpoint(n, grid.height)
            cols = grid.line(n)
            if not cols:
                continue
            name, code = cols.get("A"), cols.get("C")
            if (
                not isinstance(code, str)
                or not code.strip()
                or not isinstance(name, str)
                or not name.strip()
            ):
                raise SourceFormatError(
                    f"Лотар, строка {n}. Проверьте наименование и полный текстовый артикул"
                )
            code = code.strip()
            number, status = amount(cols.get("B"), f"Лотар B{n}")
            if status not in {"missing", "numeric"}:
                raise SourceFormatError(
                    f"Лотар B{n}. Допустима положительная цена или пустая ячейка"
                )
            data = dict(
                name=name,
                article=code,
                brand="Лотар",
                unit="шт.",
                price_unit="шт.",
                price_quantity="1",
                purchase_price=number,
            )
            item = append(
                rows,
                seen,
                grid,
                n,
                data,
                "purchase_price",
                ["ТОП ПРАЙС ВЗЛЕТ-МСК"],
                status,
                terms,
                price_cell=f"B{n}",
                param=fitting_facts(name),
            )
            item["values"].update(
                discount_included=True,
                organization_guid=UUID(str(recipient)) if recipient else None,
            )
        return document(self.version, day, checkpoint, rows, price_date_source="filename")


def zenon_header(grid: Grid) -> tuple[date, dict]:
    branch = grid.text(3, "A", direct=True)
    if header_key(branch) != "москва лосиный остров":
        raise SourceFormatError("Зенон A3. Ожидается филиал Москва — Лосиный остров")
    stamp = re.fullmatch(r"Дата:\s*(\d{2})\.(\d{2})\.(\d{4})", grid.text(4, "A", direct=True), re.I)
    try:
        if stamp:
            return date(int(stamp[3]), int(stamp[2]), int(stamp[1])), dict(
                name=branch,
                address=grid.text(1, "B", direct=True),
                phones=grid.text(4, "B", direct=True),
            )
    except ValueError:
        pass
    raise SourceFormatError("Зенон A4. Проверьте дату филиала ДД.ММ.ГГГГ")


# Подтверждённые марки из каталога поставщика. Регистр букв и формат SKU
# недостаточны для определения бренда. В частности, «3м» бывает длиной.
_ZENON_MARK = re.compile(
    r"(?<![\w-])(?:GROSSBOND|ZENOCRYL|INFINILITE|TEXTILLER|AVERY|SISER|SUN CHEMICAL|"
    r"CHEMICA|POLI-TAPE|FESTOOL|OLFA|JHF|3M(?=™))(?![\w-])",
    re.I,
)
_REFERENCE = re.compile(
    r"[,;(/+]|\b(?:для|под|на|к|с|из|вместо|аналог\w*|совместим\w*|замен\w*|"
    r"каталог|веер|карта|образ\w*|палитра)\b",
    re.I,
)


def zenon_brand(name: str) -> str | None:
    """Берём марку изделия до пояснений и ссылок на совместимое оборудование."""
    head = _REFERENCE.split(name, maxsplit=1)[0]
    matches = _ZENON_MARK.findall(head)
    if len(matches) != 1:
        return None
    mark = matches[0]
    if mark.upper() == "JHF" and "принтер" not in head.casefold():
        return None
    return mark


class ZenonParser(GenericParser):
    version = "zenon-v2"

    def read_book(self, book, archive, config, checkpoint):
        grid = sheet_grid(
            self,
            book,
            archive,
            checkpoint,
            "Sheet1",
            5,
            ("Артикул", "Номенклатура", "Цена, розница(руб)"),
        )
        day, branch = zenon_header(grid)
        rows, seen, sections = [], {}, {}
        for n in range(6, grid.height + 1):
            if n % 256 == 0:
                checkpoint(n, grid.height)
            cols = grid.line(n)
            code, name, raw = (cols.get(letter) for letter in "ABC")
            if not flat(code):
                if flat(raw) not in {"", "ссылка >>"}:
                    raise SourceFormatError(
                        f"Зенон A{n}. Отсутствует код товара при заполненной цене"
                    )
                if flat(name) and not flat(name).casefold().startswith("прайс-лист носит"):
                    depth = int(grid.cell(n, "B", direct=True).alignment.indent or 0)
                    sections = {k: v for k, v in sections.items() if k < depth}
                    sections[depth] = flat(name)
                continue
            if not isinstance(code, str) or not ZENON_SKU.fullmatch(code.strip()):
                raise SourceFormatError(
                    f"Зенон A{n}. Проверьте текстовый код, дефис и ведущие нули"
                )
            if not isinstance(name, str) or not flat(name):
                raise SourceFormatError(f"Зенон B{n}. Отсутствует наименование товара")
            number, status = amount(raw, f"Зенон C{n}")
            terms = dict(
                price_date=day.isoformat(),
                price_date_source="A4",
                retail_only=True,
                price_labels={"listed_price": "Розничная цена"},
                unconfirmed_price_unit=True,
                branch=branch["name"],
            )
            if status == "on_request":
                terms["price_status_label"] = "Цена по запросу"
            if status == "zero":
                terms["reported_zero"] = True
            # Внутренний SKU ищется в своей серии и не служит доказательством MPN.
            data = dict(
                name=name,
                sku=code.strip(),
                brand=zenon_brand(name),
                retail_price=raw if status == "on_request" else number,
            )
            append(
                rows,
                seen,
                grid,
                n,
                data,
                "retail_price",
                list(sections.values()) or [branch["name"]],
                status,
                terms,
                price_cell=f"C{n}",
            )
        return document(
            self.version,
            day,
            checkpoint,
            rows,
            service_rows=grid.height - 5 - len(rows),
            price_date_source="A4",
            branch=branch,
        )
