# app/infrastructure/sources/veda.py
"""Видимые таблицы VEDA и сверка со справочником. Условные единицы не конвертируются."""

import re
from collections import defaultdict

from openpyxl.utils import column_index_from_string, get_column_letter

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.drive_facts import dimensions, normalize
from app.infrastructure.sources.equipment import Positions
from app.infrastructure.sources.matrix_book import flat
from app.infrastructure.sources.xls_matrix import BinaryParser

METER = {
    "Входное напряжение": "В",
    "Выходная мощность": "кВт",
    "Номинальный выходной ток": "А",
    "Ток перегрузки": "А",
    "Тепловые потери": "Вт",
    "Масса": "кг",
}


def common(g):
    facts = {}
    for i in range(5, 13):
        for text in (g.text(i, "A"), g.text(i, "C")):
            lower = text.lower()
            if "панель оператора" in lower:
                facts["Панель оператора"] = text
            if "синхронный двигатель" in lower:
                facts["Поддерживаемые двигатели"] = text
            if "векторное управление" in lower:
                facts["Векторное управление"] = "да"
            if "моторного кабеля" in lower and (m := re.search(r"до (\d+)\s*м", lower)):
                facts["Максимальная длина моторного кабеля"] = (m[1], "м")
            if "рабочая температура" in lower:
                facts["Рабочая температура"] = text.removeprefix("рабочая температура ")
            if "rs485" in lower:
                facts["Протоколы связи"] = text
            if "тормозной ключ" in lower and "встроен" in lower:
                facts["Тормозной ключ"] = "встроенный"
            if "перегрузка:" in lower:
                facts["Условия перегрузки"] = text.split(":", 1)[1].strip()
            if "пид регулятора" in lower:
                facts["Количество ПИД-регуляторов"] = text.split()[0]
            if "ан.вход" in lower:
                for name, count in zip(
                    (
                        "аналоговых входов",
                        "цифровых входов",
                        "аналоговых выходов",
                        "цифровых выходов",
                        "релейных выходов",
                    ),
                    re.findall(r"\d+", lower),
                    strict=True,
                ):
                    facts["Количество " + name] = count
    return facts


def physical(facts, name, value, extra):
    if name.startswith("ВхШхГ"):
        size = dimensions(value)
        if "*" in flat(value):
            extra["package_dimensions_mm"] = size.rstrip("×")
        elif re.fullmatch(r"[\d,.]+(?:×[\d,.]+){2}", size):
            facts["Размеры"] = (size, "мм")
    elif name.startswith("Типоразмер"):
        facts["Типоразмер"] = value
    elif name.startswith("Торм.ключ"):
        facts["Тормозной ключ"] = value
    elif name == "Дроссель":
        facts[name] = value
    elif field := next((x for x in METER if name.startswith(x)), None):
        if isinstance(value, (int, float)) and value > 0:
            facts[field] = (normalize(f"{value:.12g}"), METER[field])
        else:
            extra.setdefault("unverified", {})[field] = value


def add(g, n, out, seen, code, model, name, group, price_col, facts, extra, warranty):
    price = g.val(n, price_col, direct=True)
    if not code or not isinstance(price, (int, float)) or price <= 0:
        raise SourceFormatError(f"{g.title} {n}: проверьте код и сумму в у.е.")
    primary = code not in seen
    if seen.setdefault(code, (model, price)) != (model, price):
        raise SourceFormatError(f"Видимые таблицы содержат конфликт кода {code}")
    facts["Модель"] = model
    terms = dict(
        source_currency="у.е.",
        unconfirmed_price=True,
        source_amount=str(price),
        price_labels={"price_without_vat": "Базовая цена в у.е. без НДС"},
        warranty=warranty,
    )
    row = out.add(
        g.title,
        n,
        f"{price_col}{n}",
        g.line(n),
        name=name,
        brand="VEDA",
        article=code,
        mpn=model,
        identity=[code],
        facts=facts,
        path=[g.title, group],
        price=price,
        tariff="price_without_vat",
        vat="excluded",
        currency=None,
        terms=terms,
        extra=extra,
        primary=primary,
    )
    row["values"]["model"] = model


def drives(g, out, seen):
    shared = common(g)
    group = g.text(2, "A")
    headers = {}
    for n in range(1, g.height + 1):
        a, b = g.text(n, "A", direct=True), g.text(n, "B", direct=True)
        if a.startswith("VF-101 Basic Drive"):
            group = a
        if a == "Код заказа":
            headers = g.line(n)
            if "без НДС" not in headers["C"] or "у.е" not in headers["C"]:
                raise SourceFormatError("Изменились условия цены VEDA")
            out.by_sheet[g.title]["headers"] += 1
        if not b.startswith("VF-") or not a:
            continue
        if not headers or not re.fullmatch(r"[A-Z]{3}\d+", a):
            raise SourceFormatError(f"Проверьте код VEDA {g.title} {n}")
        facts = {**shared, "Серия": g.title.split()[0], "Тип изделия": "Преобразователь частоты"}
        if "IP54" in group:
            facts["Степень защиты"] = "IP54"
        elif "IP20" in g.text(6, "A") and "-E20-" in b:
            facts["Степень защиты"] = "IP20"
        if "STO" in group:
            facts["Функция STO"] = "встроенная"
        if "ЭМС-фильтром" in group:
            facts["Встроенный ЭМС-фильтр"] = "C2"
        if "металлический корпус" in group:
            facts["Материал корпуса"] = "металл"
        if "шкаф" in group:
            facts["Исполнение корпуса"] = "напольный шкаф" if "напольное" in group else "шкаф"
        extra = {"section": group, "headers": headers, "anchors": {}}
        warranty = []
        for col, label in headers.items():
            label = flat(label)
            value = g.val(n, col)
            if match := re.search(r"Гарантия (\d+)", label):
                if value:
                    amount = g.val(n, get_column_letter(column_index_from_string(col) + 1))
                    warranty.append(
                        dict(
                            months=int(match[1]),
                            code=value,
                            amount=amount
                            if isinstance(amount, (int, float)) and amount > 0
                            else None,
                        )
                    )
                    if g.title in {"VF-11", "VF-51"}:
                        out.stats[
                            "warranty_prices" if warranty[-1]["amount"] else "warranty_missing"
                        ] += 1
                continue
            if label.startswith("Ток перегрузки"):
                facts["Перегрузочная способность"] = label.split()[-1]
            if value is not None:
                extra["anchors"][col] = g.anchor(n, col)
                physical(facts, label, value, extra)
        # При очевидной инверсии не используем сомнительные значения для подбора.
        if (
            "Масса" in facts
            and "Тепловые потери" in facts
            and float(facts["Масса"][0]) > float(facts["Тепловые потери"][0])
        ):
            for k in ("Масса", "Тепловые потери"):
                extra.setdefault("unverified", {})[k] = facts.pop(k)[0]
        add(
            g,
            n,
            out,
            seen,
            a,
            b,
            f"Преобразователь частоты VEDA {b}",
            group,
            "C",
            facts,
            extra,
            warranty,
        )


def option(text, group):
    kind = next(
        (
            v
            for pattern, v in [
                ("Кабель", "Кабель связи"),
                ("HMI", "HMI-панель"),
                ("держатель панели", "Держатель панели"),
                ("пульт", "Пульт оператора"),
                ("Энкодер", "Энкодерная опция"),
                ("Резольвер", "Резольверная опция"),
                ("расширения", "Плата расширения"),
                ("Панель для", "Панель тормозного модуля"),
            ]
            if re.search(pattern, text, re.I)
        ),
        "Интерфейсная плата",
    )
    facts = {
        "Тип изделия": kind,
        "Совместимое оборудование": ", ".join(
            re.findall(r"VF-\d+C?", text) or re.findall(r"VF-\d+", group)
        ),
    }
    if m := re.search(r"ProfiBus|ProfiNet|CANopen|EtherCat|Modbus TCP/IP|Ethernet IP", text, re.I):
        facts["Протоколы связи"] = m[0]
    for pattern, name, unit in (
        (r"(\d+)В", "Напряжение", "В"),
        (r"(\d+)см", "Длина кабеля", "см"),
        (r"диагональ ([\d,]+)", "Диагональ дисплея", "дюйм"),
        (r"(\d+) порта", "Количество портов", None),
        (r"(\d+) аналогов\w* выход", "Количество аналоговых выходов", None),
        (r"(\d+) цифров\w* вход", "Количество цифровых входов", None),
        (r"(\d+) цифров\w* выход", "Количество цифровых выходов", None),
        (r"(\d+) релейн\w* выход", "Количество релейных выходов", None),
    ):
        if m := re.search(pattern, text):
            facts[name] = (normalize(m[1]), unit)
    if m := re.search(r"разрешение (\d+х\d+)", text):
        facts["Разрешение дисплея"] = dimensions(m[1])
    return facts


def accessories(g, out, seen):
    header = {}
    for n in range(1, g.height + 1):
        line = g.line(n)
        if "Код заказа" in line.values():
            header = {flat(v): k for k, v in line.items()}
            group = g.text(n - 2, "A")
        elif header and (code := g.text(n, header["Код заказа"])).startswith("P"):
            desc = g.text(n, header["Описание"])
            model = g.text(n, header["Типовой код"]) if "Типовой код" in header else ""
            facts = option(desc, group)
            extra = {}
            for label, col in header.items():
                if g.val(n, col) is not None:
                    physical(facts, label, g.val(n, col), extra)
            add(
                g,
                n,
                out,
                seen,
                code,
                model if model and model.lower() != "нет" else None,
                f"VEDA {desc}",
                group,
                header["Цена, у.е. без НДС"],
                facts,
                extra,
                [],
            )


def reference(g, out, seen):
    """Файл с листом хранится целиком. Ссылки на строки позволяют проверить и спорные группы."""
    if not g.hidden or "без НДС и скидок" not in g.text(1, "C"):
        raise SourceFormatError("Изменилось назначение справочника VEDA")
    by_code = defaultdict(list)
    for n in range(2, g.height + 1):
        code = g.text(n, "A")
        amount = g.val(n, "C")
        key = (
            "error"
            if not isinstance(amount, (float, int))
            else "positive"
            if amount > 0
            else "zero"
        )
        out.stats["reference_" + key] += 1
        by_code[code].append(dict(row=n, model=g.text(n, "B"), amount=amount))
    conflicts = {}
    for code, items in by_code.items():
        if len(items) > 1:
            out.stats["reference_repeat_groups"] += 1
        if len({(i["model"], i["amount"]) for i in items}) > 1 or any(
            not isinstance(i["amount"], (float, int)) or i["amount"] <= 0 for i in items
        ):
            conflicts[code] = items
    for row in out.rows:
        code = row["values"]["article"]
        row["raw"]["reference"] = by_code.get(code, [])
    matched = set(by_code) & set(seen)
    different_models = sorted(
        code
        for code in matched
        if seen[code][0] and not any(item["model"] == seen[code][0] for item in by_code[code])
    )
    different = sorted(
        code for code in matched if not any(r["amount"] == seen[code][1] for r in by_code[code])
    )
    return dict(
        sheet=g.title,
        rows=g.height - 1,
        codes=len(by_code),
        matched=len(matched),
        different_prices=different,
        different_models=different_models,
        visible_only=sorted(set(seen) - matched),
        hidden_only=len(set(by_code) - matched),
        hidden_only_rows=sum(len(v) for k, v in by_code.items() if k not in seen),
        conflicts=conflicts,
    )


class VedaParser(BinaryParser):
    version = "veda-v1"

    def read_sheets(self, sheets, checkpoint):
        out = Positions(self.version, None, checkpoint)
        seen = {}
        grids = {g.title: g for g in sheets}
        for name in ("VF-11", "VF-51", "VF-101 норм.перегрузка", "Опции для VF-51 и VF-101", "всп"):
            if name not in grids:
                raise SourceFormatError(f"Нет листа VEDA {name}")
            g = grids[name]
            if name.startswith("VF"):
                drives(g, out, seen)
            elif name.startswith("Опции"):
                accessories(g, out, seen)
        report = reference(grids["всп"], out, seen)
        return out.result(file_format="xls", reference=report)
