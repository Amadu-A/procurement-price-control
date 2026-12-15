# app/infrastructure/sources/teplosila.py
"""Развёртывание цен только по указанным пересечениям серий Теплосилы и приводов."""

import re

from openpyxl.utils import get_column_letter

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import decimal_text
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.generic import GenericParser
from app.infrastructure.sources.matrix_book import cents, decimal, grids, money
from app.infrastructure.sources.teplosila_devices import (
    BRAND,
    DN,
    FLOW,
    ITEM,
    PN,
    SERIES,
    STAMP,
    actuators,
    instruments,
    linear,
    model,
    simple,
)

TYPES = {
    "RDT": "Регулятор перепада давления",
    "RDT-P": "Регулятор давления после себя",
    "RDT-S": "Регулятор давления до себя",
    "RDT-B": "Регулятор перепуска",
    "RDT-PH": "Высокотемпературный регулятор после себя",
    "RDT-H": "Высокотемпературный регулятор перепада давления",
}
VALVES = {
    "TRV": "Регулирующий двухходовой клапан",
    "TRV-T": "Высокотемпературный двухходовой клапан",
    "TRV-3": "Трёхходовой регулирующий клапан",
    "TRV-C": "Комбинированный клапан с автоматическим ограничением расхода",
}
MATRIX = {"TRV(T) PN16", "TRV(T) PN25", "TRV-3", "TRV-C"}
REGULATORS = {"RDT PN16", "RDT PN25"}
SHEETS = (
    MATRIX
    | REGULATORS
    | {
        "TSL_приводы",
        "TCV",
        "TBV2",
        "TBV-3",
        "TTR_датчики",
        "Адаптеры",
        "Грязевики",
        "ESB PN16",
        "ESB PN25",
    }
)


def flows(raw):
    nums = [decimal_text(decimal(x, "Kvs")) for x in raw.split("/")]
    if "0" in nums or len(set(nums)) != len(nums):
        raise SourceFormatError(f"Неоднозначный перечень Kvs {raw}")
    return nums


def settings(text):
    pairs = []
    for part in re.split(r"(?=\d\.\d\s*/)", text):
        if not part.strip():
            continue
        code, sep, limits = part.partition("/")
        if not sep or not re.fullmatch(r"\d\.\d", code.strip()):
            raise SourceFormatError("Не распознан код диапазона RDT")
        if "(" in limits:
            limits = limits.partition("(")[2]
            if "МПа" not in limits:
                raise SourceFormatError("Не подтверждена единица диапазона RDT")
        nums = re.findall(r"\d+(?:[.,]\d+)?", limits)
        if len(nums) != 2 or decimal(nums[0], "нижняя граница") >= decimal(
            nums[1], "верхняя граница"
        ):
            raise SourceFormatError("Проверьте диапазоны RDT")
        pairs.append((code.strip(), *nums))
    if not pairs:
        raise SourceFormatError("Не заполнены диапазоны RDT")
    return pairs


def regulators(g, out, header):
    scopes = {c: settings(g.text(header - 1, c)) for c in "DE"}
    pn = g.title[-2:]
    for n in range(header + 1, g.height + 1):
        stamp = g.text(n, "B", direct=True)
        if not stamp:
            continue
        base = re.sub(r"\s+", "", stamp)
        match = re.fullmatch(r"(RDT(?:-[A-Z]+)?)-X1-(\d+)-X3(-25)?", base)
        if not match or match[1] not in TYPES or bool(match[3]) != (pn == "25"):
            raise SourceFormatError(f"Не определено исполнение {stamp}")
        series, dn = match[1], match[2]
        for c, ranges in scopes.items():
            price = money(g.val(n, c, direct=True))
            for code, lo, hi in ranges:
                for flow in flows(g.text(n, "C")):
                    label = base.replace("X1", code).replace("X3", flow.replace(".", ","))
                    facts = {
                        ITEM: "Регулятор",
                        "Вид": TYPES[series],
                        STAMP: stamp,
                        SERIES: series,
                        DN: dn,
                        PN: pn,
                        FLOW: (flow, "м³/ч"),
                        "Код настройки": code,
                        "Минимальное давление настройки": (lo, "МПа"),
                        "Максимальное давление настройки": (hi, "МПа"),
                    }
                    out.add(
                        g.title,
                        n,
                        c + str(n),
                        g.line(n),
                        name=f"{TYPES[series]} {label} PN{pn}",
                        brand=BRAND,
                        mpn=label,
                        identity=[series, pn, dn, flow, code],
                        facts=facts,
                        path=["Регуляторы давления", g.title, series],
                        price=price,
                        variants=True,
                        extra=dict(
                            marking=stamp,
                            setting=g.text(header - 1, c),
                            header=g.text(header - 2, "B"),
                            note=g.text(n, "A", direct=True),
                        ),
                    )
                    out.stats["rdt"] += 1


def matrix(g, out, header, models):
    pn = g.title[-2:] if "PN" in g.title else None
    drives = {}
    for i in range(5, g.width + 1):
        col = get_column_letter(i)
        label = model(g.text(header - 2, col))
        if not label and not g.text(header, col):
            continue
        linear(label)
        code = g.text(header - 1, col)
        if not code:
            raise SourceFormatError("Не найден код привода")
        cost = money(g.val(header, col))
        drives[col] = (label, code, cost)
        if label not in models:
            out.headers.append(
                dict(
                    sheet=g.title, cell=col + str(header), model=label, code=code, price=cents(cost)
                )
            )
    if not drives:
        raise SourceFormatError("Не найдены столбцы приводов")
    for n in range(header + 1, g.height + 1):
        stamp = g.text(n, "B", direct=True)
        if not stamp:
            continue
        match = re.fullmatch(r"(TRV(?:-[T3C])?)-(\d+)-X[234](-25)?", stamp)
        if not match or bool(match[3]) != (pn == "25"):
            raise SourceFormatError(f"Проверьте маркировку {stamp}")
        series, dn = match[1], match[2]
        base = money(g.val(n, "D", direct=True))
        for c in ["D", *drives]:
            value = g.val(n, c, direct=True)
            if value is None:
                continue
            price = money(value)
            if not price and c != "D":
                continue
            physical = g.line(n)
            selected = {}
            attrs = {
                ITEM: "Клапан",
                "Вид": VALVES[series],
                STAMP: stamp,
                DN: dn,
                PN: pn,
                SERIES: series,
                "Количество ходов": "3"
                if series == "TRV-3"
                else "2"
                if series != "TRV-C"
                else None,
                "Наличие привода": "Без привода" if c == "D" else "С приводом",
            }
            if c != "D":
                label, code, cost = drives[c]
                if cents(price) != cents(base + cost):
                    raise SourceFormatError(f"Расхождение комплектной цены {g.title} {c}{n}")
                attrs.update(linear(label))
                attrs["Код привода"] = code
                selected = dict(
                    model=label, code=code, actuator_price=cents(cost), body_price=cents(base)
                )
                out.stats["assembly_cells"] += 1
            for flow in flows(g.text(n, "C")):
                body = f"{series}-{dn}, Kvs {flow.replace('.', ',')}" + (f", PN{pn}" if pn else "")
                details = f"с {label} ({code})" if selected else "без привода"
                out.add(
                    g.title,
                    n,
                    c + str(n),
                    physical,
                    name=f"{VALVES[series]} {body}, {details}",
                    brand=BRAND,
                    identity=[series, dn, pn, flow, selected.get("model"), selected.get("code")],
                    facts={**attrs, FLOW: (flow, "м³/ч")},
                    path=["Регулирующие клапаны", g.title, series],
                    price=price,
                    variants=True,
                    extra=dict(marking=stamp, assembly=selected),
                )
                out.stats["assembled" if selected else "bare"] += 1


class TeplosilaParser(GenericParser):
    version = "teplosila-v1"

    def read_book(self, book, archive, config, checkpoint):
        tables = {
            g.title: g for g in grids(book, archive, self.settings, checkpoint, include_hidden=True)
        }
        if set(tables) != SHEETS:
            raise SourceFormatError("Не распознаны листы Теплосилы")
        day = unique_date(
            v
            for g in tables.values()
            for r in range(1, min(17, g.height + 1))
            for v in g.line(r).values()
            if "г." in str(v) or "202" in str(v)
        )
        out = Positions(self.version, day, checkpoint)
        out.headers = []
        models = actuators(tables["TSL_приводы"], out)
        for group, g in tables.items():
            if not any(
                "розничная цена рф с ндс" in " ".join(str(x).lower().split())
                for n in range(1, min(23, g.height + 1))
                for x in g.line(n).values()
            ):
                raise SourceFormatError(f"{group}: проверьте вид цены и налоги")
            if group in MATRIX | REGULATORS:
                header = next(
                    (
                        r
                        for r in range(1, g.height + 1)
                        if "Kvs" in g.text(r, "C") and "Маркировка" in g.text(r, "B")
                    ),
                    None,
                )
                if not header:
                    raise SourceFormatError("Не найден заголовок Kvs")
                if group in MATRIX:
                    matrix(g, out, header, models)
                else:
                    regulators(g, out, header)
            elif group == "TTR_датчики":
                instruments(g, out)
            elif group != "TSL_приводы":
                simple(g, out)
            if not out.by_sheet[group]["lines"]:
                raise SourceFormatError(f"Пустой раздел {group}")
        return out.result(
            tsl_models=len(models),
            headers_only=out.headers,
            standalone_cells=len(out.cells) - out.stats["assembly_cells"],
        )
