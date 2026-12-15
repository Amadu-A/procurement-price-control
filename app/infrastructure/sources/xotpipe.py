# app/infrastructure/sources/xotpipe.py
"""Развёртывание цен из иерархии заголовков XOTPIPE за один проход по строкам."""

import re
from collections import Counter
from dataclasses import dataclass

from openpyxl.utils import get_column_letter

from app.application.source_ports import SourceFormatError
from app.domain.catalog import fingerprint
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.xls_matrix import BinaryParser

KINDS = {
    "Прямики": "Цилиндр теплоизоляционный",
    "Цилиндры": "Цилиндр теплоизоляционный",
    "Отводы": "Отвод 90°",
    "Тройники": "Тройник",
    "Переходы": "Переход",
    "Торцевые заглушки-пробки": "Торцевая заглушка-пробка",
    "Торцевые заглушки переходные": "Торцевая заглушка переходная",
}
COVERS = {
    "Alu": "Фольгированное",
    "Alu1": "Негорючее кашированное",
    "Outside": "Усиленное защитное",
    "ME": "Оцинкованная оболочка",
}
LEAD = {
    "A": "Наиболее короткий срок",
    "B": "Стандартный срок",
    "C": "Уточнить срок и минимальную партию. Бесплатная доставка не распространяется",
}


@dataclass(frozen=True)
class Column:
    letter: str
    group: str | None
    mode: str | None
    lane: int
    marking: str
    kind: str
    density: str
    cover: str
    label: str

    def facts(self, thickness, diameter):
        facts = {
            "Тип изделия": self.kind,
            "Серия": self.marking,
            "Тип покрытия": self.cover,
            "Толщина теплоизоляции": (thickness, "мм"),
            "Диаметр изолируемой трубы": (diameter, "мм"),
            "Плотность": (self.density, "кг/м³"),
        }
        if "90°" in self.kind:
            facts["Угол отвода"] = ("90", "град")
        if "метрового" in self.label:
            facts["Длина"] = ("1", "м")
        if "Combi" in self.marking:
            facts["Исполнение"] = "Combi"
        return facts


def layout(g):
    lanes = Counter()
    for i in range(4, g.width + 1):
        col = get_column_letter(i)
        if not (density := re.fullmatch(r"(\d+) кг/м[3³]", g.text(7, col))):
            continue
        kind = next((v for k, v in KINDS.items() if g.text(4, col).startswith(k)), None)
        series = g.text(6, col)
        label = g.text(8, col)
        if not kind or not series.startswith("XOTPIPE ") or "Цена" not in label or "₽" not in label:
            raise SourceFormatError(f"Изменились заголовки {g.title} {col}")
        marking = series.removeprefix("XOTPIPE ").replace("С-", "C-")
        cover = COVERS.get(marking.split()[-1], "Без покрытия")
        if cover == "Без покрытия" and g.title != "Без покрытия":
            raise SourceFormatError("Не определено покрытие цилиндра")
        prev = get_column_letter(i - 1)
        mode = prev if g.text(7, prev) == "Поставка" else None
        group = get_column_letter(i - 2) if mode else prev
        if g.text(7, group) != "Группа":
            group = None
        signature = (kind, marking, density[1])
        lanes[signature] += 1
        yield Column(col, group, mode, lanes[signature], marking, kind, density[1], cover, label)


def size(value):
    if not (match := re.fullmatch(r"(\d+) мм", value)):
        raise SourceFormatError("Не распознаны размеры XOTPIPE")
    return match[1]


def expand(out, g, columns, n, limit, layout_report):
    thickness, diameter = (size(g.text(n, c)) for c in "BC")
    seen = {}
    for col in columns:
        letter = col.letter
        cell = f"{letter}{n}"
        value = g.val(n, letter)
        if value in ("—", "-", "от 90 мм"):
            field = "limits" if value == "от 90 мм" else "excluded"
            layout_report[field].setdefault(letter, []).append(n)
            out.stats["restrictions" if value == "от 90 мм" else "dashes"] += 1
            continue
        if value != "по запросу" and not isinstance(value, (int, float)):
            raise SourceFormatError(f"{g.title} {cell}: неизвестная цена")
        mode = g.text(n, col.mode) if col.mode else None
        group = g.text(n, col.group) if col.group else None
        if (col.mode and mode not in ("целиком", "посегментно")) or (
            col.group and group not in LEAD
        ):
            raise SourceFormatError(f"{g.title} {cell}: неизвестная группа или способ поставки")
        technical = (col.kind, col.marking, col.density, thickness, diameter)
        # На малых диаметрах обе колонки иногда означают одну и ту же поставку.
        signature = (technical, mode, group, value)
        primary = signature not in seen
        lane = seen.setdefault(signature, col.lane)
        terms = dict(
            manufacturing_group=group,
            production=LEAD.get(group),
            delivery_mode=mode,
            self_pickup=True,
            price_basis=col.label,
        )
        delivery = (
            "Самовывоз" + (f", {mode}" if mode else "") + (f", группа {group}" if group else "")
        )
        per_metre = "метрового" in col.label
        if per_metre:
            terms["piece_length_m"] = "1"
        if mode:
            terms["price_labels"] = {"price_with_vat": f"Цена с НДС, {mode}, группа {group}"}
        row = out.add(
            g.title,
            n,
            cell,
            {k: g.val(n, k) for k in ("B", "C", col.group, col.mode, letter) if k},
            name=f"{col.kind} XOTPIPE {col.marking}, толщина {thickness} мм, Ø{diameter} мм",
            brand="XOTPIPE",
            identity=[technical, lane],
            facts=col.facts(thickness, diameter),
            path=["Теплоизоляция", col.kind, col.marking],
            price=value,
            unit="м" if per_metre else "шт",
            tariff="price_with_vat",
            conditions={"delivery_terms": delivery},
            terms=terms,
            primary=primary,
            variants=True,
            extra=dict(
                header=g.text(6, letter),
                density=g.text(7, letter),
                section=g.text(4, letter),
                source_group_path=[g.title, g.text(4, letter), g.text(6, letter)],
                supply_column=col.lane,
                price_header=col.label,
            ),
        )
        # Сигнатура комплектации исключает срок, способ поставки и цену. Это не MPN.
        row["values"]["configuration_key"] = "xotpipe:" + fingerprint(technical)
        out.stats["on_request" if value == "по запросу" else "numeric"] += 1
        if not primary:
            out.stats["identical_terms"] += 1
        if len(out.rows) > limit:
            raise SourceFormatError("Превышен лимит развёрнутых позиций XOTPIPE")


class XotpipeParser(BinaryParser):
    version = "xotpipe-v1"

    def read_sheets(self, sheets, checkpoint):
        title = next(sheets)
        if title.title != "Завод Хотпайп" or "с НДС" not in title.text(17, "B"):
            raise SourceFormatError("Проверьте титульный лист и условия XOTPIPE")
        out = Positions(self.version, unique_date([title.text(3, "G")]), checkpoint)
        layouts = {}
        for g in sheets:
            columns = list(layout(g))
            if not columns or "Толщина" not in g.text(8, "B") or "Диаметр" not in g.text(8, "C"):
                raise SourceFormatError(f"Не распознана матрица {g.title}")
            layouts[g.title] = dict(
                columns=[c.letter for c in columns], legend=g.text(1, "D"), excluded={}, limits={}
            )
            for n in range(9, g.height + 1):
                if not g.text(n, "B") and not g.text(n, "C"):
                    continue
                expand(out, g, columns, n, self.settings.upload_max_rows, layouts[g.title])
        if len(out.by_sheet) != 5:
            raise SourceFormatError("Ожидалось пять товарных матриц XOTPIPE")
        return out.result(
            file_format="xls",
            matrices=layouts,
            restriction="от 90 мм",
            price_terms=title.text(17, "B"),
        )
