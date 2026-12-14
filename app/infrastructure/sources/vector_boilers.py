# app/infrastructure/sources/vector_boilers.py
"""Прайс ВЕКТОР. Одно исполнение котла на каждую заполненную ячейку Word."""

import re
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.characteristics import decimal_text
from app.infrastructure.sources.doc_prices import extract_text
from app.infrastructure.sources.generic import product_row
from app.infrastructure.sources.price_formats import compound_document, compound_format
from app.settings import Settings

VERSION = "vector-boilers-doc-v1"
MAKER = "ООО «ВЕКТОР»"
CATEGORY = "Водогрейные котлы КВ"
_NUMBER = r"\d{1,12}(?:[.,]\d{1,6})?"
_MODEL = re.compile(rf"КВ\s*[-–‑]\s*({_NUMBER})", re.I)
_VARIANTS = {
    "уголь": ("coal", "угольный", "Уголь"),
    "уголь/дрова": ("coal_wood", "уголь / дрова", "Уголь / дрова"),
    "смех.топкой(тшпм)": ("tshpm", "с механической топкой ТШПм", None),
    "смех.топкой(шнек/автоматика)": ("auger_automation", "шнек / автоматика", None),
    "газ/мазут": ("gas_oil", "газ / мазут", "Газ / мазут"),
}
# Проверенная иллюстрация оригинального DOC. При смене рисунка марка не наследуется.
_KOCHEGAR_ART = "5a3b37cda59e9c0439eb95f3733b7381302f5514e019c601eff231ebc097a5da"
_UNCERTAIN = "Состав цены не определён. Итоговая стоимость требует подтверждения поставщика."


def document_mark(stream: bytes) -> str | None:
    pos = 0
    while (start := stream.find(b"\xff\xd8\xff", pos)) >= 0:
        end = stream.find(b"\xff\xd9", start + 3)
        if end < 0:
            break
        pos = end + 2
        if sha256(memoryview(stream)[start:pos]).hexdigest() == _KOCHEGAR_ART:
            return "Кочегар"
    return None


def commercial_notes(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    base, extra, services = [], [], []
    section = None
    for line in lines:
        if line.casefold().startswith("комплект поставки"):
            section = base
        elif line.casefold().startswith("дополнительная комплектация"):
            section = extra
        elif section is not None and line.startswith("-"):
            for entry in line.lstrip("- ").split(";"):
                item = entry.strip(" .")
                if item.casefold() == "клапана предохранительный и обратный":
                    section.extend(("предохранительный клапан", "обратный клапан"))
                elif item:
                    section.append(item)
        elif section is not None and line:
            services.append(line)
    return base, extra, services


def table_layout(table):
    title = table[0]
    if len(title) < 3 or title[0].casefold() != "модель котла":
        raise SourceFormatError("Не распознана таблица котлов ВЕКТОР")
    if not re.fullmatch(r"мощность\s*,?\s*мвт", title[1], re.I):
        raise SourceFormatError("Не подтверждена единица тепловой мощности МВт")
    price_heading = " ".join(cell for cell in title[2:] if cell)
    money = re.fullmatch(r"цена\s+с\s+ндс\s*,?\s*(тыс\.?\s+)?руб\.?", price_heading, re.I)
    if not money:
        raise SourceFormatError("Не распознаны валюта, масштаб или НДС в заголовке цен")
    labels = [""] * 5
    i = 1
    while i < len(table) and not table[i][0]:
        cells = table[i]
        if len(cells) != 7 or cells[1]:
            raise SourceFormatError("Повреждён многоуровневый заголовок DOC")
        labels = [" ".join(filter(None, pair)) for pair in zip(labels, cells[2:], strict=True)]
        i += 1
    keys = [re.sub(r"\s+", "", cell.casefold()) for cell in labels]
    if set(keys) != _VARIANTS.keys() or i == len(table):
        raise SourceFormatError("Не распознаны пять исполнений или строки товарной таблицы")
    columns = [(label, *_VARIANTS[key]) for label, key in zip(labels, keys, strict=True)]
    return columns, table[i:], price_heading, Decimal(1000 if money[1] else 1)


def amounts(cell: str, multiplier: Decimal, variant: str):
    parts = [part.strip() for part in cell.split("/")]
    if len(parts) != 1 and not (variant == "auger_automation" and len(parts) == 2):
        raise SourceFormatError(f"Неизвестный состав цены «{cell}»")
    if any(not re.fullmatch(_NUMBER, p) for p in parts):
        raise SourceFormatError(f"Некорректная цена «{cell}»")
    prices = [Decimal(p.replace(",", ".")) * multiplier for p in parts]
    if any(p <= 0 for p in prices):
        raise SourceFormatError(f"Цена должна быть положительной: «{cell}»")
    return [decimal_text(p) for p in prices]


def parse_text(
    text: str, mark: str | None, settings: Settings, checkpoint: Callable, *, vat_rate=None
) -> SourcePriceList:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    titles = [line for line in lines if re.search(r"прайс\s+на\s+водогрейные\s+котлы", line, re.I)]
    if len(titles) != 1 or not (year := re.search(r"\b(20\d{2})\s*г\b", titles[0], re.I)):
        raise SourceFormatError("В DOC не определён период прайса водогрейных котлов")
    table = []
    prose = []
    for line in lines:
        if line.startswith("|"):
            if not line.endswith("|"):
                raise SourceFormatError("Незакрытая строка товарной таблицы DOC")
            table.append([c.strip() for c in line[1:-1].split("|")])
        else:
            prose.append(line)
    if not table:
        raise SourceFormatError("В DOC отсутствует товарная таблица")
    columns, data, heading, multiplier = table_layout(table)
    if len(data) * 7 > settings.upload_max_cells:
        raise SourceFormatError("Превышен лимит ячеек DOC")
    base, extra, services = commercial_notes(prose)
    if not base:
        raise SourceFormatError("Не определена базовая комплектация котлов")
    period = int(year[1])
    rows, issues, keys, models, variants = [], [], set(), set(), Counter()
    empty = priced = 0
    for n, cells in enumerate(data, 1):
        if len(cells) != 7 or not (model := _MODEL.fullmatch(cells[0])):
            raise SourceFormatError(f"Строка {n}: не распознаны модель или семь колонок")
        if not re.fullmatch(_NUMBER, cells[1]) or (mw := Decimal(cells[1].replace(",", "."))) <= 0:
            raise SourceFormatError(f"Строка {n}: некорректная тепловая мощность")
        kw = decimal_text(mw * 1000)
        model_code = decimal_text(Decimal(model[1].replace(",", ".")))
        models.add(model_code)
        for col, (cell, (column, variant, label, fuel)) in enumerate(
            zip(cells[2:], columns, strict=True), 3
        ):
            if not cell:
                empty += 1
                continue
            key = f"vector:kv-{model_code}:{kw}kw:{variant}"
            if key in keys:
                raise SourceFormatError(f"Строка {n}: исполнение {key} встречается дважды")
            keys.add(key)
            prices = amounts(cell, multiplier, variant)
            single = prices[0] if len(prices) == 1 else None
            name = f"Котёл водогрейный ВЕКТОР {cells[0]}, {kw} кВт, {label}"
            kit = "; ".join(base)
            row = product_row(
                dict(
                    name=name,
                    manufacturer=MAKER,
                    model=f"КВ-{model_code}",
                    series="КВ",
                    execution=label,
                    technical_characteristics=f"{kw} кВт",
                    kit=kit,
                    unit="шт",
                    price_unit="шт",
                    price_quantity="1",
                    currency="RUB",
                    vat_mode="included",
                    vat_rate=vat_rate,
                    price_with_vat=single,
                    listed_price=single,
                ),
                {},
                CATEGORY,
                (n - 1) * len(columns) + col,
            )
            facts = {
                "Производитель": MAKER,
                "Тип изделия": "Водогрейный котёл",
                "Серия": "КВ",
                "Модель": cells[0],
                "Исполнение": label,
                "Вид топлива": fuel,
                "Тепловая мощность": kw,
                "Единица измерения": "шт",
                "Комплектация": kit,
                "Дополнительная комплектация": "; ".join(extra),
                "Обозначение на логотипе прайса": mark,
            }
            if variant in ("tshpm", "auger_automation"):
                facts["Тип топочного устройства"] = "Механическая топка"
            if variant == "tshpm":
                facts["Модель механической топки"] = "ТШПм"
            if variant == "auger_automation":
                facts["Шнековая подача топлива"] = "Да"
                facts["Автоматика"] = "Указана в обозначении исполнения"
            params = [
                dict(name=k, value=v, unit="кВт" if k == "Тепловая мощность" else None)
                for k, v in facts.items()
                if v
            ]
            terms = dict(
                price_period=period,
                price_header=heading,
                source_money_unit="тыс. руб." if multiplier == 1000 else "руб.",
                column=column,
                matrix_row=n,
                column_number=col,
                model=cells[0],
                raw_price=cell,
                base_equipment=base,
                optional_equipment=extra,
                services=services,
                document_mark=mark,
            )
            if single is None:
                terms.update(components_rub=prices, diagnostic=_UNCERTAIN)
                issues.append(dict(sheet=CATEGORY, row=n, field=column, message=_UNCERTAIN))
            else:
                priced += 1
            if vat_rate is not None:
                terms["vat_rate_source"] = "Настройки серии поставщика"
            row["source_key"] = key
            row["values"]["category_path"] = [CATEGORY]
            row["raw"].update(
                param=params, source_terms=terms, source_model=cells[0], power_mw=cells[1]
            )
            rows.append(row)
            variants[variant] += 1
            if len(rows) > settings.upload_max_rows:
                raise SourceFormatError("Превышен лимит товарных строк DOC")
        if n % 32 == 0:
            checkpoint(n, len(data))
    if not rows:
        raise SourceFormatError("В DOC нет ни одного исполнения с указанной ценой")
    checkpoint(len(data), len(data))
    counts = dict(
        file_format="doc",
        tables=1,
        base_models=len(models),
        matrix_rows=len(data),
        variants=dict(variants),
        empty_cells=empty,
        product_rows=len(rows),
        unique_items=len(keys),
        priced_rows=priced,
        compound_prices=len(issues),
        warnings=len(issues),
        errors=0,
        repeat_rows=0,
        categories=1,
        categorized_rows=len(rows),
        price_period=period,
        parameters=sum(len(r["raw"]["param"]) for r in rows),
    )
    group = dict(kind="category", sheet=CATEGORY, row=1, level=1, path=[CATEGORY], codes=[None])
    return SourcePriceList(None, rows, [group], counts, issues, VERSION)


def parse_vector(
    path: Path, source: dict, checkpoint: Callable, settings: Settings
) -> SourcePriceList:
    if path.stat().st_size > settings.upload_max_bytes:
        raise SourceFormatError("Прайс DOC превышает допустимый размер")
    with compound_document(path) as document:
        if compound_format(document) != "doc":
            raise SourceFormatError("Для профиля ВЕКТОР требуется оригинальный Word DOC")
        stream = document.get_named_stream("WordDocument")
        if not stream:
            raise SourceFormatError("В DOC отсутствует содержимое WordDocument")
        mark = document_mark(stream)
    text = extract_text(
        path,
        timeout=settings.price_doc_timeout_seconds,
        max_bytes=settings.price_doc_max_text_bytes,
    )
    commercial = source.get("config", {}).get("commercial") or {}
    return parse_text(text, mark, settings, checkpoint, vat_rate=commercial.get("vat_rate"))
