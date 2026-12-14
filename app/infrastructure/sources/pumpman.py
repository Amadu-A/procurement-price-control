# app/infrastructure/sources/pumpman.py
"""Три таблицы персонального прайса PUMPMAN с рублёвыми ценами за единицу."""

import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.characteristics import decimal_text, key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.grandfar_facts import positive
from app.infrastructure.sources.matrix_book import Grid, cents, decimal, flat, grids
from app.infrastructure.sources.pump_facts import NUM, dated, electric, equipment, speeds

LABELS = {
    "наименование": "name",
    "артикул": "code",
    "описание": "description",
    "мощность,вт": "power",
    "напормакс,м": "head",
    "расходмакс,л/мин": "flow",
    "производительностьмакс,л/мин": "flow",
    "длинакабеля,м": "cable",
    "гарантия,год": "guarantee",
    "ценаопт,usd": "usd",
    "ценарозница,usd": "retail_usd",
    "ценарозница,руб.": "retail",
    "ценаопт(вашацена),руб.": "purchase",
    "кратностьтр.уп.,шт.": "pack",
    "вес1шт.,кг": "weight",
    "объем,м3": "volume",
    "сумма,руб.,вт.ч.ндс": "total",
}


def layout(grid):
    for n in range(1, min(128, grid.height) + 1):
        fields = {}
        for col, val in grid.line(n).items():
            label = key(flat(val)).replace(" ", "").replace("³", "3")
            if field := LABELS.get(label):
                if field in fields:
                    raise SourceFormatError(f"{grid.title}: повтор заголовка {val}")
                fields[field] = col
        if {"code", "name"} <= fields.keys():
            if not {"retail", "purchase", "description", "total"} <= fields.keys() or (
                "usd" in fields
            ) != ("retail_usd" in fields):
                raise SourceFormatError(f"{grid.title}: неполные заголовки таблицы PUMPMAN")
            return n, fields
    raise SourceFormatError(f"{grid.title}: не распознана таблица PUMPMAN")


def parameter(grid, cache, limit, pattern, main=None):
    for (n, c), cell in grid.cells.items():
        if n >= limit or not re.fullmatch(pattern, flat(cell.value), re.I):
            continue
        col = get_column_letter(c + 1)
        source = grid.val(n, col)
        if source is None:
            continue
        if str(source).startswith("="):
            if main is None:
                raise SourceFormatError("Не задана база параметра")
            raw = cache.val(n, col)
            if raw is None:
                if str(source).replace("$", "").replace("'", "") != f"={main[0]}!{main[1]}":
                    raise SourceFormatError("Нет значения параметра Excel")
                raw = main[2]
        else:
            raw = source
        return grid.title, f"{col}{n}", decimal(raw, grid.title)
    return None


def discount(value):
    ratio = value / 100 if value > 1 else value
    if not 0 <= ratio < 1:
        raise SourceFormatError("Скидка за пределами допустимых значений")
    return ratio


@dataclass
class Sheet:
    grid: Grid
    cache: Grid
    cols: dict
    rate: tuple | None
    rebate: tuple
    vat: Decimal | None
    notes: list[str]

    def read(self, n, field):
        return self.grid.text(n, self.cols[field]) if field in self.cols else ""

    def prices(self, n, counts, warnings):
        """Кэш конечных цен первичен. Вычислять можно только известные ссылки данной строки."""
        ratio = discount(self.rebate[2])
        rate = self.rate[2] if self.rate else None
        terms = dict(
            discount_percent=decimal_text(100 * ratio),
            discount_basis="retail",
            vat_rate_source="source_config" if self.vat is not None else "unknown",
            price_labels={
                "price_with_vat": "Закупочная цена с НДС",
                "price_without_vat": "Закупочная цена без НДС",
            },
            vat_by_field={"retail_price": "unknown"},
        )
        if rate:
            terms["exchange_rate"] = decimal_text(rate)

        def amount(field, expected=None, reference=None):
            if field not in self.cols:
                return None
            col = self.cols[field]
            cell = self.grid.cell(n, col, direct=True)
            if cell is None:
                return None
            cached = self.cache.val(n, col, direct=True)
            if cell.data_type == "f" and cached is None:
                expression = cell.value.upper().replace(" ", "").replace("$", "")
                if expected is None or expression != reference:
                    raise SourceFormatError(f"{self.grid.title}!{col}{n}: нет результата формулы")
                counts["computed"] += 1
                return expected
            result = decimal(cached, f"{col}{n}")
            if not result:
                raise SourceFormatError(f"{self.grid.title}!{col}{n}: нулевая цена")
            if expected is not None and abs(result - expected) > Decimal("0.000001"):
                warnings[col] = "Цена отличается от расчёта по параметрам листа"
            return result

        def discounted(field):
            ref = self.cols[field] + str(n)
            d = self.rebate[1]
            return f"={ref}*(1-{d})" if self.rebate[2] < 1 else f"={ref}*(100-{d})/100"

        usd = amount("retail_usd")
        if usd:
            if not rate:
                raise SourceFormatError(f"{self.grid.title}: отсутствует курс")
            cost = amount("usd", usd * (1 - ratio), discounted("retail_usd"))
            if not cost:
                raise SourceFormatError("Не указана оптовая цена USD")
            retail = amount("retail", usd * rate, f"={self.cols['retail_usd']}{n}*{self.rate[1]}")
            gross = amount("purchase", cost * rate, f"={self.cols['usd']}{n}*{self.rate[1]}")
            terms.update(retail_usd=decimal_text(usd), wholesale_usd=decimal_text(cost))
            counts["usd_rows"] += 1
            if warnings and retail:
                terms["effective_rate"] = decimal_text(retail / usd)
        else:
            retail = amount("retail")
            gross = amount(
                "purchase", retail * (1 - ratio) if retail else None, discounted("retail")
            )
            counts["rub_only"] += 1
        if not gross or not retail:
            raise SourceFormatError(f"{self.grid.title}:{n}: отсутствуют рублёвые цены")
        if warnings:
            counts["divergent"] += 1
            terms.update(
                sheet_discount_percent=terms["discount_percent"],
                discount_percent=decimal_text(
                    (100 * (1 - gross / retail)).quantize(Decimal("0.0001"))
                ),
            )
        prices = dict(price_with_vat=cents(gross), retail_price=cents(retail))
        if self.vat is not None:
            prices.update(
                vat_rate=decimal_text(self.vat),
                price_without_vat=cents(Decimal(cents(gross)) / (1 + self.vat / 100)),
            )
        return prices, terms

    def facts(self, n, name, code, description, terms, counts, warnings):
        pump = "power" in self.cols
        brand = None
        if "акваконтроль" in key(self.grid.title + " " + name):
            brand = "Акваконтроль"
        elif pump or "pumpman" in key(name):
            brand = "PUMPMAN"
        series = re.match(r"^\d*([A-Za-zА-Яа-я]+)", code) if pump else None
        # Упоминание насосной станции в назначении фильтра не определяет тип самого изделия.
        kind = None
        if pump:
            kind = "Насосная станция" if "насосная станция" in key(name) else "Насос"
        f = equipment(brand, code, series[1] if series else None, kind)
        if pump:
            for field, label, unit in (
                ("power", "Мощность", "Вт"),
                ("head", "Максимальный напор", "м"),
                ("flow", "Максимальный расход", "л/мин"),
            ):
                val = self.read(n, field)
                if val and val != "-":
                    if "/" in val:
                        speeds(f, label, val, unit)
                    else:
                        f.read(label, val, unit)
            cable = self.read(n, "cable")
            if cable and cable not in ("-", "б/к"):
                f.add("Длина кабеля", positive(cable), "м")
            elif cable == "б/к" and re.search(r"кабел\w*\s*\d|\d\s*м\s*каб", name, re.I):
                warnings["cable"] = "В описании указан кабель, в колонке б/к"
            if flow := re.search(rf"Qmax[- =]*({NUM})\s*м[³3]/ч", name, re.I):
                actual = self.read(n, "flow")
                if re.fullmatch(NUM, actual) and abs(
                    Decimal(positive(actual)) * Decimal("0.06") - Decimal(positive(flow[1]))
                ) > Decimal("0.1"):
                    warnings["flow"] = "Расход в названии и столбце различается"
            if warranty := self.read(n, "guarantee"):
                simple = re.fullmatch(r"(\d+)(?:\s*(?:год[а]?|лет))?", warranty)
                f.add("Гарантия", simple[1] if simple else warranty, "лет" if simple else None)
            for tag in (
                "циркуляционный",
                "скважинный",
                "дренажный",
                "фекальный",
                "вибрационный",
                "поверхностный",
            ):
                if tag in key(name):
                    f.add("Тип насоса", tag.capitalize())
                    break
            if "циркуляцион" in key(name) and (length := re.search(r"\b(\d{3})\s*мм\b", name)):
                f.add("Монтажная длина", length[1], "мм")
            if dn := re.search(r"\bDN\s*(\d+)", name, re.I):
                f.connection("DN" + dn[1], "мм")
            electric(f, description, power=False)
            for label, pat, unit in (
                ("Класс защиты", r"\bIP\s*(\d\d)", "IP"),
                ("Класс изоляции", r"класс изоляции\s+([A-H])\b", None),
                ("Высота всасывания", rf"глубина всасывания\s*[-:]*\s*({NUM})\s*м", "м"),
                (
                    "Материал рабочего колеса",
                    r"(?:рабочего колеса|рабочее колесо|плавающих рабочих колес)\s*[-:]*\s*(технополимер|полипропилен|латунь|нержавеющая сталь)",
                    None,
                ),
                (
                    "Материал корпуса",
                    r"корпус(?: насоса| и адаптер)?\s*[-:]*\s*(чугун/алюминий|алюминий/чугун|чугун|алюминий|латунь|нержавеющая сталь)(?![/а-я])",
                    None,
                ),
                ("Подключение", r'подключение\s*[:=]?\s*([\d/]+)\s*["″]', "дюйм"),
                (
                    "Максимальное давление",
                    rf"макс[а-я.]* (?:рабочее )?давление\s*[-:]*\s*({NUM})\s*бар",
                    "бар",
                ),
                (
                    "Максимальная температура",
                    rf"макс[а-я.]* (?:температура (?:жидкости|воды)|t)\s*[:+]*\s*({NUM})\s*(?:°|℃|[СC]\b)",
                    "°C",
                ),
            ):
                if match := re.search(pat, description, re.I):
                    f.add(label, match[1], unit)
        elif key(name).startswith("трос"):
            f.add("Тип изделия", "Трос")
            if length := re.search(r"(\d+)\s*мм\s*\(?(\d+)\s*м\b", code, re.I):
                f.add("Диаметр", length[1], "мм")
                f.add("Длина", length[2], "м")
                terms["package_conversion"] = dict(unit="шт.", quantity=length[2], content_unit="м")
        elif key(name).startswith("гидроаккумулятор"):
            f.add("Тип изделия", "Гидроаккумулятор")
            if liters := re.search(r"(\d+)[ -]*литр", name, re.I):
                f.add("Объем гидроаккумулятора", liters[1], "л")
        elif key(name).startswith("комплект оголовка"):
            f.add("Тип изделия", "Комплект оголовка")
        else:
            for label in (
                "Фильтр",
                "Мембрана",
                "Фланец",
                "Реле давления",
                "Реле защиты от сухого хода",
                "Муфта соединительная",
                "Комплект для монтажа",
                "Крышка на скважину",
                "Оголовок",
                "Контроллер давления",
                "Частотный преобразователь",
                "Зажим",
                "Кабель",
            ):
                if key(label) in key(name):
                    f.add("Тип изделия", label)
                    break
        if tank := re.search(rf"(?:г/а|бак)\s*({NUM})\s*л", name + " " + description, re.I):
            f.add("Объем гидроаккумулятора", tank[1], "л")
        if weight := self.read(n, "weight"):
            if re.fullmatch(NUM, weight) and Decimal(weight.replace(",", ".")) > 0:
                f.add("Вес", positive(weight), "кг")
        counts["multi_speed"] += bool(f.modes)
        return f, brand, series[1] if series else None

    def row(self, n, name, code, group, counts, issues):
        warnings = {}
        prices, terms = self.prices(n, counts, warnings)
        description = self.read(n, "description")
        f, brand, series = self.facts(n, name, code, description, terms, counts, warnings)
        pack = self.read(n, "pack")
        if pack.isdigit() and int(pack):
            prices["pack_quantity"] = pack
            if any("кратно транспортной" in key(note) for note in self.notes):
                prices["order_increment"] = pack
            else:
                terms["pack_informational"] = True
        elif re.fullmatch(r"1\s*насос\s*=\s*2\s*коробки", pack, re.I):
            terms["transport_boxes"] = 2
            counts["two_boxes"] += 1
        elif pack and pack != "-":
            warnings["pack"] = "Не распознано условие упаковки"
        if self.read(n, "volume") == "#REF!" or "#REF!" in self.cache.line(n).values():
            counts["volume_errors"] += 1
            warnings["volume"] = "Ошибка Excel в расчёте логистики"
        raw = dict(
            name=name,
            article=code,
            brand=brand,
            series=series,
            model=code,
            unit="шт",
            price_unit="шт",
            price_quantity="1",
            currency="RUB",
            vat_mode="included",
            **prices,
        )
        item = product_row(raw, {}, self.grid.title, n, chosen="price_with_vat")
        item["source_key"] = code
        item["values"].update(
            category_path=[self.grid.title] + ([group] if group else []),
            discount_included=True,
            **f.identity,
        )
        item["pricing"].update(
            item_discount_percent=terms["discount_percent"],
            vat_by_field={"retail_price": {"vat_mode": "unknown"}},
        )
        hidden = n in self.grid.hidden_rows
        counts["hidden_rows"] += hidden
        item["raw"].update(
            sheet=self.grid.title,
            row=n,
            source_cells=self.grid.line(n),
            cached=self.cache.line(n),
            needs_enrichment="power" not in self.cols and "package_conversion" not in terms,
            description=description,
            guarantee=self.read(n, "guarantee"),
            hidden=hidden,
            notes=self.notes,
            source_terms=terms,
            param=f.params,
            modes=f.modes,
            warnings=warnings,
            pack_text=pack,
        )
        for k, msg in warnings.items():
            issues.append(dict(sheet=self.grid.title, row=n, message=f"{code} ({k}): {msg}"))
        return item


class PumpmanParser(GenericParser):
    version = "pumpman-xlsx-v2"

    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        cache = load_workbook(archive.filename, read_only=True, data_only=True, keep_links=False)
        try:
            return self.read_sheets(book, cache, archive, config, checkpoint)
        finally:
            cache.close()

    def read_sheets(self, book, cache, archive, config, checkpoint):
        vat = (config.get("commercial") or {}).get("vat_rate")
        if vat is not None:
            vat = decimal(vat, "НДС")
        rows, issues = [], []
        counts = Counter()
        coverage = {}
        all_sheets = grids(book, archive, self.settings, checkpoint)
        cached = grids(cache, archive, self.settings, checkpoint)
        pairs = list(zip(all_sheets, cached, strict=True))
        main = next(
            (
                (g, c)
                for g, c in pairs
                if any("курс, $" in key(flat(v.value)) for v in g.cells.values())
            ),
            None,
        )
        if not main:
            raise SourceFormatError("Нет главного листа с курсом PUMPMAN")
        rate = parameter(*main, 128, r"Курс,\s*\$.*")
        base = parameter(*main, 128, "Скидка")
        if not rate or not base:
            raise SourceFormatError("Нет общих условий PUMPMAN")
        for grid, values in pairs:
            if grid == main[0] or key(grid.title) == "скидки":
                continue
            n, cols = layout(grid)
            local = parameter(grid, values, n, r"1\s*у\.е\.\s*=", rate)
            rebate = parameter(grid, values, n, r"Оптовая скидка\*?", base)
            if not rebate:
                raise SourceFormatError(f"{grid.title}: не найдена скидка")
            notes = [flat(c.value) for c in grid.cells.values() if flat(c.value).startswith("*")]
            sheet = Sheet(grid, values, cols, local, rebate, vat, notes)
            start = len(rows)
            group = None
            for i in range(n + 1, grid.height + 1):
                name = grid.text(i, cols["name"], direct=True)
                code = flat(grid.val(i, cols["code"], direct=True))
                if not code and name and not name.startswith("*"):
                    group = name
                    continue
                if not code or not name:
                    continue
                try:
                    rows.append(
                        sheet.row(
                            i, name, str(grid.val(i, cols["code"])).strip(), group, counts, issues
                        )
                    )
                except ValueError as exc:
                    raise SourceFormatError(f"{grid.title}:{i} {exc}") from exc
            coverage[grid.title] = dict(
                count=len(rows) - start,
                discount=decimal_text(discount(rebate[2]) * 100),
                rate=decimal_text(local[2]) if local else None,
            )
        extra = dict(
            counts,
            sheets=len(book.worksheets),
            selective_enrichment=True,
            product_sheets=coverage,
            company=main[0].text(1, "B"),
            main_rate=decimal_text(rate[2]),
            main_discount=decimal_text(discount(base[2]) * 100),
        )
        return dated(rows, self.version, checkpoint, extra, issues, config)
