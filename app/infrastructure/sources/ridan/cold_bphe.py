# app/infrastructure/sources/ridan/cold_bphe.py
"""Исполнения, соединения и справочные соответствия BPHE."""

import re
from decimal import Decimal

from openpyxl.utils import get_column_letter

from .cold_base import Record, fact
from .cold_sheet import Sheet

_PORTS = ("H1", "H2", "Q1", "Q2", "Q3", "Q6", "Q5", "Q4")
_TECH = (
    (1, "Максимальное рабочее давление", "бар"),
    (2, "Давление испытания", "бар"),
    (3, "Минимальное число пластин", "шт"),
    (4, "Максимальное число пластин", "шт"),
    (5, "Типы каналов", None),
    (6, "Объём одного канала Q1–Q2", "л"),
    (8, "Объём одного канала Q3–Q4", "л"),
    (10, "Размер А (n — число пластин)", "мм"),
    (11, "Площадь пластины", "м²"),
    (13, "Масса (зависимость от n)", "кг"),
)


def _technical(s: Sheet, header: int) -> list[Record]:
    rules = []
    prefixes = []
    for n in range(1, header):
        if s.at("B", n).startswith("Для кодов"):
            prefixes = re.findall(r"\d{3}[BH]", s.at("B", n))
        for start in (2, 16):
            col = get_column_letter(start)
            family = s.at(col, n)
            if not family.startswith("RD-") or not s.at(get_column_letter(start + 3), n):
                continue
            fields = []
            for offset, label, unit in _TECH:
                k = get_column_letter(start + offset)
                value = s.at(k, n)
                if offset == 13:
                    title = next(
                        (s.at(k, r) for r in range(n - 1, 0, -1) if "МРД" in s.at(k, r)), None
                    )
                    if title:
                        label = f"{title.split(',')[0]} (n — число пластин)"
                if value:
                    fields.append(fact(label, value, s.source(k, n), unit))
            rules.append(
                dict(prefixes=prefixes, family=family, parameters=fields, cell=s.source(col, n))
            )
    return rules


def _model_params(s: Sheet, n: int, header: int, rules: list[Record], raw: Record) -> list[Record]:
    code = s.at("B", n)
    model = s.at("C", n)
    family, plates, rating, version = model.rsplit("-", 3)
    source = s.source("C", n)
    params = [fact("Количество пластин", plates, source, "шт"), fact("Исполнение", version, source)]
    if version[0] in "HL":
        params.append(fact("Тип канала", version[0], source))
    candidates = [
        r
        for r in rules
        if (not r["prefixes"] or code.startswith(tuple(r["prefixes"])))
        and family[:6] in r["family"]
    ]
    if len(candidates) == 1:
        rule = candidates[0]
        raw["technical"] = rule
        for param in rule["parameters"]:
            if param["name"] in ("Максимальное рабочее давление", "Давление испытания"):
                if " " in param["value"]:
                    raw.setdefault("review", []).append(f"Несколько давлений в {param['source']}")
                    continue
                if param["name"].startswith("Максимальное") and Decimal(
                    rating.replace(",", ".")
                ) * 10 != Decimal(param["value"]):
                    raw.setdefault("review", []).append(
                        f"Индекс {rating} в модели и {param['value']} бар в группе"
                    )
                    continue
            params.append(param)
    else:
        raw["review"] = [f"Нет однозначной группы характеристик для {code}"]
    for col in "GHIJKLMN":
        if value := s.at(col, n):
            side = s.at(col, header + 1, True)
            port = s.at(col, header + 2)
            params.append(fact(f"{side}, патрубок {port}", value, s.source(col, n)))
    return params


def _cross(s: Sheet, links: list[Record]) -> Record:
    """Слева текущие коды семейств вида 210B…R1. Справа старые 021H/021B/111B.
    Границы нарисованы независимо для каждого семейства. В книге есть также пустые пары.
    """
    comment = f"{s.at('B', 3)}. {s.at('B', 4)}"
    if "СТАРЫЙ" not in comment.upper() or "НОВЫЙ" not in comment.upper():
        raise ValueError(f"{s.title}: нет пояснения к справочнику")
    blocks = []
    for start in range(2, 27, 4):
        title, left, right = map(get_column_letter, (start, start + 1, start + 2))
        family = s.at(title, 6)
        if not family.startswith("RD-"):
            raise ValueError(f"Изменилась шапка {s.source(title, 6)}")
        current = ""
        first = 0
        count = 0
        for n in range(6, s.values.max_row + 1):
            value = s.at(left, n)
            old = s.at(right, n)
            if not (old or value):
                current = ""
                continue
            if value:
                current = value
                first = n
            elif (
                s.values[f"{left}{n}"].border.top.style
                or s.values[f"{left}{n - 1}"].border.bottom.style
            ):
                current = s.at(left, n, True)
            if not current:
                raise ValueError(f"Не установлена область замены {s.source(left, n)}")
            links.append(
                dict(
                    kind="old_code",
                    from_code=old or None,
                    to_code=current,
                    group=family,
                    row=n,
                    sheet=s.title,
                    cell=f"{left}{first}:{right}{n}",
                    comment=comment,
                )
            )
            count += 1
        blocks.append(dict(family=family, count=count, columns=[left, right]))
    return dict(role="Справочник замен старых кодов", blocks=blocks, comment=comment)


def _kit(s: Sheet, n: int, currency: str) -> Record:
    title = s.at("C", n)
    text = s.at("F", n)
    source = s.source("F", n)
    params = [fact("Применимость", s.title, source), fact("Комплектация", text, source)]
    for name, pattern in (
        ("Материал корпуса", r"Материал корпуса - ([^.]+)"),
        ("Материал уплотнения", r"Материал уплотнения - ([^.]+)"),
        ("Условный проход", r"DN(\d+)"),
        ("Номинальное давление", r"PN(\d+)"),
        ("Рабочая среда", r"Применяемые среды: (.+)"),
    ):
        if m := re.search(pattern, text):
            params.append(fact(name, m[1], source))
    return s.record(
        n,
        "B",
        "OP",
        model=None,
        original=title,
        name=f"{title}, {s.at('B', n)}",
        params=params,
        group=f"{s.title} / Аксессуары",
        raw=dict(description=text, currency=currency),
    )


def bphe(s: Sheet, rows: list[Record], links: list[Record]) -> Record:
    if s.title == "Содержание":
        return {"role": "Оглавление"}
    if s.title.startswith("Типы и присоединительные"):
        return {"role": "Справочник размеров и присоединений"}
    if s.title.startswith("Кросс-референс"):
        return _cross(s, links)
    header = next((n for n in s.rows() if s.at("B", n) == "Код" and s.at("C", n) == "Тип"), None)
    if not header:
        raise ValueError(f"Нет шапки BPHE на {s.title}")
    s.header("E", header, "без НДС")
    s.header("F", header, "с НДС")
    for col, label in zip("GHIJKLMN", _PORTS, strict=True):
        s.header(col, header + 2, label)
    rules = _technical(s, header)
    currency = next((s.at("E", n) for n in s.rows() if "Евро ЦБ" in s.at("E", n)), "")
    vat = s.at("F", header)
    accessory = False
    use = ""
    plate = ""
    for n in range(header + 3, s.values.max_row + 1):
        col = s.at("B", n)
        if col == "Код":
            s.header("O", n, "без НДС")
            s.header("P", n, "с НДС")
            accessory = True
        elif "дистрибьютор" in col.lower():
            use = col
        elif "пластина" in col.lower():
            plate = col
        elif re.fullmatch(r"[0-9][A-ZА-Я0-9-]+", col):
            if accessory:
                rows.append(_kit(s, n, currency))
                continue
            model = s.at("C", n)
            stock = s.at("O", n)
            raw = dict(
                header=s.source("F", header),
                vat=vat,
                currency=currency,
                port_legend=s.at("G", header),
                stock=stock or None,
                program=s.at("P", n),
            )
            params = _model_params(s, n, header, rules, raw)
            row = s.record(
                n,
                "B",
                "EF",
                name=f"Паяный пластинчатый теплообменник Ридан {model}, {col}",
                model=model,
                original=model,
                group=" / ".join(x for x in (s.title, use, plate) if x),
                params=params,
                raw=raw,
                stock_program=s.at("P", n),
                availability={"ü": "На складе", "⛟": "В транзите"}.get(stock, stock) or None,
            )
            if (rate := re.search(r"(\d+)\s*%", vat)) and row["net"] and row["gross"]:
                expected = Decimal(row["net"]) * (1 + Decimal(rate[1]) / 100)
                if abs(expected - Decimal(row["gross"])) > Decimal("0.02"):
                    raw["warning"] = f"Суммы противоречат шапке {s.source('F', header)} «{vat}»"
                    if not row["hidden"]:
                        row["status"] = "conflict"
            rows.append(row)
    return dict(header=s.source("B", header), vat=vat, currency=currency, technical=rules)
