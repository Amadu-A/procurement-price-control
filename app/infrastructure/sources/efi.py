# app/infrastructure/sources/efi.py
"""Четыре независимых прайса ЭФИ. Артикулы переходного периода остаются в наблюдении."""

import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from openpyxl import load_workbook

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint, normalized
from app.infrastructure.sources.efi_facts import (
    CONN,
    DN,
    DRIVE_COLS,
    KIT_COLS,
    KVS,
    PART_COLS,
    REG_COLS,
    VALVE_COLS,
    attributes,
    columns,
    parse_text,
    put,
)
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.matrix_book import Grid, cents, finish, grids, money
from app.infrastructure.sources.santech.rules import prices

VERSION = "efi-matrix-v1"
SHEETS = {
    "efi_balancing": {"Балансировочные клапаны муфт.": ("balancing", "F", "I")},
    "efi_standard": {"Запорная арматура": ("standard", "B", "F")},
    "efi_personal": {"TDSheet": ("personal", "D", "AC")},
    "efi_special": {
        "Термостатика (радиаторы..)": ("thermostat", "B", "G"),
        "Балансировочные клапаны фланц.": ("flange", "F", "G"),
        "2-ход. рег. клапаны с эп": ("kit", "J", "K"),
        "3-ход. рег. клапаны с эп": ("kit", "J", "K"),
        "РПД": ("regulator", "H", "I"),
        "Составные регуляторы": ("parts", "H", "I"),
        "Электроприводы": ("drive", "D", "J"),
        "Пожарная продукция": ("fire", "B", "F"),
    },
}


@dataclass
class Line:
    code: str
    name: str
    amount: str | None
    facts: dict = field(default_factory=dict)
    terms: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)
    identity: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    currency: str = "RUB"
    tax: str = "excluded"
    unit: str | None = None
    net: str | None = None
    gross: str | None = None
    rate: str | None = None


def formula(grid, row, col, expected, computed, cached):
    literal = grid.text(row, col, direct=True).upper().replace(" ", "")
    if literal != expected:
        raise SourceFormatError(f"{grid.title}:{col}{row}: изменилась ценовая формула")
    cache = cached.get(f"{col}{row}")
    if cache is not None and abs(money(cache) - computed) > Decimal("0.00001"):
        raise SourceFormatError(f"{grid.title}:{col}{row}: кеш расходится с формулой")
    return cents(computed)


def discount_value(grid, col):
    if "скидк" not in " ".join(str(v) for v in grid.line(1).values()).lower():
        raise SourceFormatError("Не найдено поле скидки в шапке")
    d = money(grid.val(1, col))
    if d > 1:
        raise SourceFormatError("Недопустимая величина скидки")
    return d


def commercial(grid, n, kind, item, cached):
    if kind == "standard":
        discount = discount_value(grid, "I")
        price = money(grid.val(n, "F"))
        final = formula(
            grid, n, "G", f"=ROUND(F{n}*(1-$I$1),2)", Decimal(cents(price * (1 - discount))), cached
        )
        item.net = item.amount = final
        item.terms.update(
            list_net=cents(price), discount_fraction=str(discount), discounted_net=final
        )
    elif kind == "balancing" and item.amount is not None:
        discount = discount_value(grid, "L")
        net = money(grid.val(n, "I"))
        formula_text = grid.text(n, "J", direct=True).upper().replace(" ", "")
        match = re.fullmatch(rf"=I{n}\*(1\.\d+)", formula_text)
        if not match:
            raise SourceFormatError(f"{grid.title}: не распознана формула НДС в строке {n}")
        factor = Decimal(match[1])
        gross = net * factor
        before = formula(grid, n, "J", formula_text, gross, cached)
        after = formula(
            grid, n, "K", f"=ROUND(J{n}*(1-$L$1),2)", Decimal(cents(gross * (1 - discount))), cached
        )
        item.net, item.gross = cents(net * (1 - discount)), after
        item.rate = str((factor - 1) * 100)
        item.amount = item.net
        item.terms.update(
            list_net=cents(net),
            list_gross=before,
            discounted_gross=after,
            discount_fraction=str(discount),
        )


def personal(grid, n, item):
    description = grid.text(n, "D")
    m = re.search(r"\(([^()]+)\)\s*$", description)
    if not m:
        raise SourceFormatError("В персональном прайсе отсутствует полный артикул в скобках")
    item.code, item.name = m[1], description[: m.start()].strip()
    qty = money(grid.val(n, "P"))
    if not qty:
        raise SourceFormatError("Пустое количество персонального прайса")
    total = money(grid.val(n, "AC"))
    item.tax, item.unit, item.gross = "included", grid.text(n, "S"), cents(total / qty)
    item.amount = item.gross
    item.terms.update(
        personal_recipient="ВЗЛЕТ-МСК",
        requires_recipient_match=True,
        currency_assumption="RUB по контексту серии, валюта в шапке не указана",
        unit_before_discount=cents(money(grid.val(n, "U"))),
        line_discount=cents(money(grid.val(n, "Y"))),
        line_total=cents(total),
        original_quantity=str(qty),
        price_labels={
            "listed_price": "Цена ВЗЛЕТ-МСК после скидки",
            "price_with_vat": "Цена ВЗЛЕТ-МСК с НДС",
        },
    )
    put(item.facts, CONN, "Фланцевый" if "фланцев" in description.lower() else None)


def engineering(grid: Grid, n, kind, group, item):
    def t(col):
        return grid.text(n, col)

    facts = item.facts
    if kind in ("balancing", "flange"):
        if not grid.val(n, "C") or not re.fullmatch(r"\d+", t("C")):
            item.name = group
            put(facts, "Описание", t("B"))
            for label, pattern, unit in (
                ("Память измерений", r"до (\d+) измерений", None),
                ("Время работы", r"до (\d+) часов", "ч"),
                ("Питание", r"Питание от (.+?) Время", None),
                ("Операционная система", r"Приложение для (\S+)", None),
            ):
                if m := re.search(pattern, t("B"), re.I):
                    put(facts, label, m[1], unit)
        else:
            columns(grid, n, VALVE_COLS, facts)
            item.name = f"{group.split(',')[0]}, DN{t('C')}, {t('E')}"
        if kind == "balancing" and grid.val(n, "G", direct=True):
            item.extra["future_article"] = dict(code=t("G"), name=t("H"), from_year=2027)
        if kind == "flange" and "duyar" in group.lower():
            notes = [
                grid.text(r, "A") for r in range(1, grid.height + 1) if "1 USD" in grid.text(r, "A")
            ]
            if not notes:
                raise SourceFormatError("Не подтверждена валюта условных единиц")
            item.currency = "USD"
            item.terms["payment_note"] = notes[0]
    elif kind == "standard":
        item.name, item.unit = t("C"), t("D")
        put(facts, "Вес брутто", t("E"))
        if "латунн" in group.lower():
            put(facts, "Материал", "латунь")
    elif kind == "thermostat":
        if re.fullmatch(r"\d+", t("C")):
            columns(grid, n, {"C": DN, "E": KVS, "F": "Модификация"}, facts)
            item.name = f"{group.split(',')[0]}, DN{t('C')}, {t('F')}"
        else:
            item.name = t("C")
    elif kind == "kit":
        columns(grid, n, KIT_COLS, facts)
        put(facts, "Количество ходов", "2" if grid.title.startswith("2-") else "3")
        if grid.title.startswith("3-") and "двухходовой" in group.lower():
            item.notes.append(
                "В листе трёхходовых клапанов заголовок группы указывает двухходовой клапан"
            )
            facts.pop("Количество ходов")
        item.identity["kit"] = "Клапан с электроприводом"
        item.name = f"{group}, DN{t('D')}, {t('G')} В, {t('H')}"
    elif kind == "regulator":
        columns(grid, n, REG_COLS, facts)
        item.name = f"{group.split(',')[0]}, DN{t('D')}, {t('F')} МПа"
    elif kind == "parts":
        if "трубка" in t("A").lower():
            item.name = t("A")
            put(
                facts,
                "Размер трубки",
                re.search(r"[∅Ø]\s*([^,]+)", item.name)[1]
                if re.search(r"[∅Ø]\s*([^,]+)", item.name)
                else None,
            )
            put(facts, "Комплектность", t("D"))
        else:
            cols = PART_COLS
            if "блок" in t("C").lower():
                cols = {**PART_COLS, "E": "Совместимые DN", "F": "Диапазон настройки"}
                if "ДКР22" in group and "ДРК22" in t("B"):
                    item.notes.append("В заголовке ДКР22, в товарной строке ДРК22")
            columns(grid, n, cols, facts)
            item.name = f"{group.split(',')[0]} {t('B')}, {t('E')}, {t('F')}"
    elif kind == "drive":
        columns(grid, n, DRIVE_COLS, facts)
        item.name = f"Электропривод {item.code}"
        for col, label in (
            ("A", "Производители совместимых клапанов"),
            ("B", "Совместимые клапаны"),
            ("C", "Совместимые DN"),
        ):
            put(
                facts,
                label,
                ", ".join(
                    dict.fromkeys(
                        grid.text(r, col)
                        for r in range(n, grid.span(n, "D").bottom + 1)
                        if grid.text(r, col)
                    )
                ),
            )
    elif kind == "fire":
        item.name, item.unit, item.tax = t("C"), t("D"), "unknown"
        item.extra["unlabelled_column_E"] = t("E")
        if item.code.casefold() == "nn":
            item.extra["original_article"] = item.code
            item.code = ""
    elif kind == "personal":
        personal(grid, n, item)
    if kind != "drive":
        parse_text(
            " ".join((group, item.name, t("E") if kind in ("balancing", "flange") else "")), facts
        )
    if "Duyar" in group or re.fullmatch(r"T-3020-\d+", item.code):
        item.identity.update(brand="Duyar", series="T-3020")
    elif " ЭФИ" in item.name:
        item.identity["brand"] = "ЭФИ"
    if kind == "drive":
        item.identity["model"] = item.code
    for k, label in (("size", DN), ("series", "Серия"), ("variant", "Модификация")):
        if label in facts and k not in item.identity:
            item.identity[k] = facts[label][0]
    if kind == "kit":
        item.identity["execution"] = "; ".join(
            facts[k][0]
            for k in ("Модель привода", "Напряжение питания", "Сигнал управления", "Конструкция")
            if k in facts
        )
    if kind == "standard" and ("вод" in group.lower() or "на пар" in group.lower()):
        put(facts, "Рабочая среда", "пар" if "на пар" in group.lower() else "вода")
    if kind == "standard" and "шаровые" in group.lower():
        put(facts, "Тип прохода", "Полный" if "полный проход" in group.lower() else "Стандартный")
        if match := re.search(r'"([^"]+)"', group):
            put(facts, "Серия", match[1])
    put(
        facts,
        "Тип изделия",
        item.name.split(",")[0] if kind in ("drive", "parts", "personal") else group.split(",")[0],
    )
    put(facts, "Бренд", item.identity.get("brand"))


def read_sheet(grid, layout, cached):
    kind, code_col, price_col = layout
    group = grid.title
    section = ""
    seen_header = kind == "fire"
    for n in range(1, grid.height + 1):
        code = grid.text(n, code_col, direct=True)
        value = grid.val(n, price_col, direct=True)
        title = grid.text(n, "A", direct=True)
        if value is not None and (
            "цен" in str(value).lower() or kind == "personal" and "всего" in str(value).lower()
        ):
            seen_header = True
        if (
            title
            and title.lower() not in ("изображение", "полное название")
            and not code
            and not title.startswith("*")
        ):
            if match := re.match(r"^\d+\.\s*(.+)", title):
                section = match[1]
            elif title != grid.title and not title.lower().startswith("производитель клапана"):
                group = title
        if (
            kind == "parts"
            and grid.text(n, "B", direct=True).startswith("Регулирующий блок")
            and not code
        ):
            group = grid.text(n, "B")
        if (
            not code
            or value is None
            or "цен" in str(value).lower()
            or code in ("Артикул", "Артикул.", "Код", "Тип привода", "Товары (работы, услуги)")
        ):
            continue
        amount, status = prices(value)
        if not seen_header or status not in ("numeric", "on_request"):
            raise SourceFormatError(f"{grid.title}:{n}: не распознана товарная строка")
        item = Line(code, code, cents(money(amount)) if amount is not None else None)
        engineering(grid, n, kind, group, item)
        commercial(grid, n, kind, item, cached)
        raw = dict(
            name=item.name,
            article=item.code or None,
            mpn=item.code or None,
            unit=item.unit or ("компл." if kind == "kit" else "шт."),
            currency=item.currency,
            vat_mode=item.tax,
            vat_rate=item.rate,
            listed_price=item.amount if status == "numeric" else "По запросу",
            **item.identity,
        )
        if item.net is not None:
            raw["price_without_vat"] = item.net
        if item.gross is not None:
            raw["price_with_vat"] = item.gross
        result = product_row(raw, {}, grid.title, n)
        result["source_key"] = item.code or fingerprint([normalized(item.name), normalized(group)])
        result["values"]["category_path"] = list(
            dict.fromkeys(x for x in (section or grid.title, group) if x)
        )
        result["raw"].update(
            param=attributes(item.facts),
            source_terms=item.terms,
            **item.extra,
            source_cells=grid.line(n),
            price_cell=grid.anchor(n, price_col),
            group=group,
        )
        if item.notes:
            result["raw"]["diagnostics"] = item.notes
        yield result


class EfiParser(GenericParser):
    def read_book(self, book, archive, config, checkpoint):
        layout = SHEETS[config["parser"]]
        visible = {s.title.strip() for s in book if s.sheet_state == "visible"} - {"Оглавление"}
        if visible != layout.keys():
            raise SourceFormatError("Набор товарных листов не соответствует серии ЭФИ")
        rows = []
        cachebook = load_workbook(
            archive.filename, read_only=True, data_only=True, keep_links=False
        )
        try:
            for grid in grids(book, archive, self.settings, checkpoint):
                if grid.title not in layout:
                    continue
                cache = {}
                if config["parser"] in ("efi_standard", "efi_balancing"):
                    for line in cachebook[grid.title].iter_rows(
                        max_row=grid.height, max_col=grid.width
                    ):
                        for cell in line:
                            if cell.value is not None:
                                cache[cell.coordinate] = cell.value
                rows.extend(read_sheet(grid, layout[grid.title], cache))
        finally:
            cachebook.close()
        return finish(
            rows,
            VERSION,
            checkpoint,
            {"by_sheet": dict(Counter(r["sheet"] for r in rows))},
            [
                {"sheet": r["sheet"], "row": r["row"], "message": msg}
                for r in rows
                for msg in r["raw"].get("diagnostics", [])
            ],
        )
