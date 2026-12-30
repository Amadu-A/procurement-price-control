# app/infrastructure/sources/newinex.py
"""Версионный прайс NEWINEX. OEM остаётся справочным условием продавца."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.infrastructure.sources.equipment import Positions
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import Grid, cents, decimal, grids
from app.infrastructure.sources.newinex_facts import Line

SUPPLY = re.compile(r"([13]) ФАЗ[АЫ] (\d+)\s*В", re.I)
STARTER = ("мощность двигателя, квт", "размер", "вес")
CONVERTER = ("входной ток", "выходной ток", "мощность двигателя", "размер", "", "", "вес")
CHOKE = ("сила тока, а", "мощность пч", "индуктивность, мгн", "размер", "вес")
RETAIL_SHEETS = {"ПЧ DST-XX-KS-IP65", "Панели управления"}
SCHEMAS = {
    "УПП SRM-B-XX-M": ("мощность двигателя, квт", "габаритные размеры", "монтажные размеры", "вес"),
    "УПП SRM-B-XX-A": STARTER,
    "УПП SRM-B-XX": STARTER,
    "УПП SRM-B-XX-K": STARTER,
    "ПЧ DST-XX-K": CONVERTER,
    "ПЧ DST-XX-KS": CONVERTER,
    "ПЧ DST-XX-KS-IP65": CONVERTER,
    "ПЧ DST-XX-KM": CONVERTER,
    "Панели управления": (),
    "ЭМС фильтры": ("статус", "сила тока, а", "мощность двигателя", "размер", "вес"),
    "Резисторы": ("статус", "мощность двигателя, вт", "размер", "вес"),
    "Входные дроссели": CHOKE,
    "Выходные дроссели": CHOKE,
}


def _period(filename: str) -> tuple[str | None, int | None]:
    if match := re.search(r"(?<!\d)\d{8}(?!\d)", filename):
        try:
            day = datetime.strptime(match[0], "%d%m%Y").date()
        except ValueError as exc:
            raise SourceFormatError("Некорректная дата в имени файла NEWINEX") from exc
        return day.isoformat(), day.year
    year = re.search(r"(?<!\d)(20\d\d)(?!\d)", filename)
    return None, int(year[1]) if year else None


@dataclass(frozen=True)
class Header:
    heading: int
    title: str
    top: int | None
    base: str
    kind: str
    oem: str | None


def _title(g: Grid, heading: int) -> tuple[str, int | None]:
    top = next((i for i in range(heading - 1, 0, -1) if g.text(i, "A", direct=True)), None)
    title = g.text(top, "A") if top else ""
    if not title and g.title == "Панели управления":
        return g.title, None
    if not title and g.title == "ПЧ DST-XX-KS-IP65":
        return "Преобразователи частоты DST-KS-IP65", None
    if not title or (
        g.title.startswith(("УПП ", "ПЧ "))
        and g.title.split()[1].replace("-XX", "") not in title.split()
    ):
        raise SourceFormatError(f"{g.title} — проверьте заголовок серии")
    if g.title == "ЭМС фильтры":
        if not re.fullmatch(r"[ЭЕ]МС[- ]фильтр", title, re.I):
            raise SourceFormatError(f"{g.title} — проверьте тип фильтра")
        return "Входной ЭМС-фильтр", top
    title = title.replace("( ", "(").replace(" )", ")")
    return title.replace("резистр ", "резистор ").replace("аллюминий", "алюминий"), top


def _header(g: Grid) -> Header:
    columns = SCHEMAS[g.title]
    headings = [
        n
        for n in range(1, g.height + 1)
        if g.text(n, "A", direct=True).lower() in {"заказной код", "код заказной"}
    ]
    if len(headings) != 1:
        raise SourceFormatError(f"{g.title} — ожидалась одна шапка с заказным кодом")
    heading = headings[0]
    for col, keyword in zip("BCDEFGH", columns, strict=False):
        if keyword not in g.text(heading, col).lower():
            raise SourceFormatError(f"{g.title} {col}{heading} — ожидалось «{keyword}»")
    if g.title.startswith("ПЧ "):
        for col, keyword in zip("BCDEFG", ("a", "a", "kw", "h", "w", "d"), strict=True):
            part = g.text(heading + 1, col).strip("（()） ").lower()
            if not part.startswith(keyword):
                raise SourceFormatError(f"{g.title} {col}{heading + 1} — проверьте единицы и оси")
    base, oem = "BCDEFGHIJ"[len(columns) : len(columns) + 2]
    kind = g.text(heading, base)
    if kind != ("РРЦ" if g.title in RETAIL_SHEETS else "Прайс"):
        raise SourceFormatError(f"{g.title} {base}{heading} — не распознана основная цена")
    if g.text(heading, oem).upper() not in {"OEM", "ОЕМ"}:
        if any(
            g.text(i, oem, direct=True) and f"{oem}{i}" not in g.hyperlinks
            for i in range(heading, g.height + 1)
        ):
            raise SourceFormatError(f"{g.title} {oem}{heading} — не распознана колонка OEM")
        oem = None
    title, top = _title(g, heading)
    return Header(heading, title, top, base, kind, oem)


def _amount(g: Grid, n: int, col: str | None, label: str) -> Decimal | None:
    if not col or g.text(n, col) in {"", "-", "—"}:
        return None
    try:
        return decimal(g.val(n, col), col) or None
    except ValueError as exc:
        raise SourceFormatError(f"{g.title} {col}{n} — повреждена цена {label}") from exc


def _record(
    out: Positions, line: Line, h: Header, currency: str | None, day: str | None, year: int | None
) -> None:
    g, n = line.g, line.n
    price = _amount(g, n, h.base, h.kind)
    special = _amount(g, n, h.oem, "OEM")
    if not price:
        line.issues.append("Основная цена не указана")
    if special:
        out.stats["oem_prices"] += 1
        if price and special > price:
            line.issues.append("OEM превышает базовую цену")
    else:
        line.issues.append("Цена OEM не указана")
    terms = dict(
        newinex=True,
        mpn_origin="model",
        file_date=day,
        file_date_source="filename" if day else None,
        source_period=year,
        price_kind=h.kind,
        row=n,
        sheet=g.title,
        price_cell=g.anchor(n, h.base),
        price_labels={"listed_price": h.kind, "retail_price": "РРЦ"},
        oem_cell=g.anchor(n, h.oem) if h.oem else None,
        oem_source_value=str(special) if special else None,
        oem_price=cents(special) if special else None,
        oem_currency=currency,
        oem_confirmed=False,
        warnings=line.issues,
        **line.conditions,
    )
    if h.kind == "РРЦ":
        terms["retail_only"] = True
    if currency:
        terms["currency_source"] = "profile"
    else:
        terms["currency_unconfirmed"] = True
    if special and price:
        percent = (1 - special / price) * 100
        terms["oem_discount_percent"] = str(percent.quantize(Decimal("0.000001")).normalize())
    anchors = {c: g.anchor(n, c) for c in "ABCDEFGHIJ" if g.val(n, c) is not None}
    extra = dict(
        newinex=True,
        source_period=year,
        header_row=h.heading,
        headers=g.line(h.heading),
        common_header=g.val(h.top, "A") if h.top else g.title,
        common_header_ref=f"A{h.top}" if h.top else g.title,
        anchors=anchors,
        merged_values={ref: g.val(n, c) for c, ref in anchors.items() if ref != f"{c}{n}"},
        series_links=g.hyperlinks,
        param_sources={"Бренд": "NEWINEX", **line.sources},
        **line.raw,
    )
    if g.title.startswith("ПЧ "):
        extra["units_header"] = g.line(h.heading + 1)
    name = ", ".join([h.title + " " + line.code, *line.parts])
    row = out.add(
        g.title,
        n,
        terms["price_cell"],
        g.line(n),
        name=name,
        brand="NEWINEX",
        mpn=line.facts["Модель"],
        article=line.code,
        identity=[line.code],
        path=[line.facts["Тип изделия"], g.title],
        facts=line.facts,
        price=price,
        tariff="retail_price" if h.kind == "РРЦ" else "listed_price",
        currency=currency,
        vat="unknown",
        terms=terms,
        extra=extra,
        issue=" / ".join(line.issues),
    )
    row["values"]["model"] = line.facts["Модель"]
    raw = row["raw"]
    # У общего резерва listed_price сохраняем исходную подпись тарифа.
    raw["source_terms"]["price_labels"]["listed_price"] = h.kind
    row["source_details"] = dict(
        profile="newinex_xlsx", name=name, newinex=raw["source_terms"], params=raw["param"]
    )


def scan(g: Grid, out: Positions, currency: str | None, day: str | None, year: int | None) -> None:
    h = _header(g)
    supply = filter_header = None
    groups = set()
    populated = set()
    is_converter = g.title.startswith("ПЧ ")
    for n in range(h.heading + (2 if is_converter else 1), g.height + 1):
        code = g.text(n, "A", direct=True)
        if not code:
            if g.text(n, h.base, direct=True) or (h.oem and g.text(n, h.oem, direct=True)):
                raise SourceFormatError(f"{g.title} A{n} — цена NEWINEX без модели")
            continue
        if is_converter and (mode := SUPPLY.fullmatch(code)):
            if mode.groups() in groups:
                raise SourceFormatError(f"{g.title} A{n} — повтор группы питания")
            groups.add(mode.groups())
            supply = n, mode
            continue
        if g.title == "ЭМС фильтры" and code in {"Входные ЕМС фильтры", "Входные ЭМС фильтры"}:
            if filter_header:
                raise SourceFormatError(f"{g.title} A{n} — повтор группы фильтров")
            filter_header = n
            continue
        line = Line(g, n, h.heading, code)
        line.put("Модель", code, "A")
        if g.title.startswith("УПП "):
            line.starter(h.title, h.top)
        elif is_converter:
            line.converter(h.title, h.top, supply)
            populated.add(supply[1].groups())
        else:
            line.accessory(h.top, filter_header)
        _record(out, line, h, currency, day, year)
    if is_converter:
        expected = {("3", "380")}
        if g.title == "ПЧ DST-XX-KM":
            expected.add(("1", "220"))
        if groups != expected or populated != groups:
            raise SourceFormatError(f"{g.title} — проверьте полноту групп питания")


class NewinexParser(GenericParser):
    version = "newinex-v2"

    def read_book(self, book, archive, config, checkpoint) -> SourcePriceList:
        day, year = _period(config.get("original_filename") or "")
        currency = (config.get("commercial") or {}).get("currency")
        out = Positions(self.version, None, checkpoint)
        if year:
            out.stats["year_in_filename"] = year
        for g in grids(book, archive, self.settings, checkpoint):
            if g.title == "Таблица по подбору резисторов":
                continue
            if g.title not in SCHEMAS or g.title in out.by_sheet:
                raise SourceFormatError(f"Неожиданный лист NEWINEX {g.title}")
            if len(g.hyperlinks) * g.height > self.settings.upload_max_cells:
                raise SourceFormatError(f"{g.title} — превышен объём ссылок на серии и инструкции")
            scan(g, out, currency, day, year)
        if missing := SCHEMAS.keys() - out.by_sheet.keys():
            raise SourceFormatError(
                "Отсутствуют товары NEWINEX на листах " + ", ".join(sorted(missing))
            )
        return out.result(newinex_file_date=day, newinex_file_year=year)
