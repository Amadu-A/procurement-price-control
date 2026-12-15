# app/infrastructure/sources/teplosila_devices.py
"""Прямоходные и поворотные приводы, приборы автоматики и простые ряды Теплосилы."""

import re
from collections import defaultdict
from functools import lru_cache

from app.application.source_ports import SourceFormatError

BRAND = "ТЕПЛОСИЛА"
FLOW = "Пропускная способность Kvs"
DN = "Условный проход"
PN = "Номинальное давление"
MODEL = "Модель привода"
STAMP = "Исходная маркировка"
VOLT = "Напряжение питания"
MODE = "Тип управления"
SERIES = "Серия"
ITEM = "Тип изделия"


def model(value):
    return value.upper().translate(str.maketrans("АСТМ", "ACTM")).replace(" ", "")


@lru_cache(maxsize=256)
def linear(label):
    m = re.fullmatch(r"TSL-(\d+)-(\d+)-([123][A-Z]*)-(\d+)-(IP\d\d)", label)
    if not m:
        raise SourceFormatError(f"Изменилась схема привода {label}")
    force, stroke, mode, voltage, ip = m.groups()
    facts = {
        MODEL: label,
        "Тип привода": "Прямоходный электрический",
        "Усилие привода": (force, "Н"),
        "Ход штока": (stroke, "мм"),
        VOLT: (voltage, "В"),
        "Степень защиты привода": ip,
        "Исполнение привода": mode,
    }
    if mode in {"1", "1R", "2M"}:
        facts[MODE] = "Трёхпозиционное"
    if mode in {"2A", "2AR", "2AS"}:
        facts[MODE] = "Аналоговое"
    if mode in {"1T", "1TR", "2T"}:
        facts["Назначение"] = "Терморегулирование"
    if mode in {"1R", "1TR", "2AR"}:
        facts["Функция безопасности"] = "Есть"
    return facts


def actuators(grid, out):
    groups = defaultdict(list)
    for n in range(1, grid.height + 1):
        name = model(grid.text(n, "B", direct=True))
        if not name.startswith("TSL-"):
            continue
        groups[name].append(
            (n, grid.text(n, "C"), [grid.text(n, c) for c in "FGH" if grid.text(n, c)])
        )
    for label, lines in groups.items():
        if len({grid.val(n, "D") for n, _, _ in lines}) != 1:
            raise SourceFormatError(f"Разные цены одной модели {label}")
        codes = ", ".join(dict.fromkeys(v for _, v, _ in lines))
        areas = ", ".join(dict.fromkeys(s for _, _, lst in lines for s in lst))
        for index, (n, code, scope) in enumerate(lines):
            out.add(
                grid.title,
                n,
                f"D{n}",
                grid.line(n),
                name="Электропривод " + label,
                brand=BRAND,
                identity=label,
                facts={
                    ITEM: "Электропривод",
                    SERIES: "TSL",
                    **linear(label),
                    "Коды применения": codes,
                    "Применяемость": areas,
                },
                path=["Электроприводы", "TSL"],
                price=grid.val(n, "D"),
                mpn=label,
                primary=index == 0,
                extra=dict(application_code=code, application=scope, applications=lines),
            )
    return set(groups)


def sensor(stamp, description):
    def details(s):
        return re.search(r"IP(\d+)-Pt(\d+)-[ВB]-[xх](\d)", s, re.I)

    a, b = details(stamp), details(description)
    suffix = re.search(r"\((\d+)\)$", stamp)
    if not (a and suffix):
        raise SourceFormatError(f"Проверьте обозначение датчика {stamp}")
    group = stamp.split("-")[0]
    facts = {
        ITEM: "Датчик",
        "Назначение": "Измерение температуры",
        SERIES: group,
        "Тип датчика": "Погружной"
        if "погружной" in description
        else "Накладной"
        if "накладной" in description
        else "Наружного воздуха",
        "Степень защиты": "IP" + a[1],
        "Класс допуска": "B",
        "Дополнительный код": suffix[1],
    }
    if sz := re.search(r"-(\d+)/(\d+)-", stamp):
        facts.update({"Длина датчика": (sz[1], "мм"), "Диаметр датчика": (sz[2], "мм")})
    if link := re.search(r"-([GM])\s*\(", stamp):
        facts["Исполнение присоединения"] = link[1]
    if t := re.search(r"от\s*([+-]?\d+)\s*до\s*([+-]?\d+)", description):
        facts["Минимальная температура"] = (t[1], "°C")
        facts["Максимальная температура"] = (t[2], "°C")
    if b and b.groups() != a.groups():
        return facts, f"Различаются обозначение {a[0]} и описание {b[0]}"
    facts["Тип чувствительного элемента"] = "Pt" + a[2]
    facts["Код подключения"] = "x" + a[3]
    facts["Схема подключения"] = a[3] + "-проводная"
    return facts, None


def instruments(grid, out):
    group = "Контроллеры TTR"
    for n in range(1, grid.height + 1):
        label, desc, price = grid.text(n, "B"), grid.text(n, "C"), grid.val(n, "D", direct=True)
        if label.startswith(("Датчики (", "Средства индикации")):
            group = label
            continue
        if not isinstance(price, (int, float)):
            continue
        brand = BRAND
        problem = None
        mpn = label
        if label.startswith("TTR-"):
            facts = {
                ITEM: "Контроллер",
                SERIES: "TTR",
                "Модель": label,
                "Количество контуров": desc.split()[0],
                MODE: "Трёхпозиционное и аналоговое"
                if "и аналоговое" in desc
                else "Трёхпозиционное",
                "Тип датчика": "Цифровой" if "цифровые" in desc else "Аналоговый",
            }
            if "клеммными" in desc:
                facts["Внешние клеммные колодки"] = "Есть"
        elif "индикации" in group:
            brand = None
            mpn = label.split()[-1]
            facts = {ITEM: "Панель оператора", "Модель": mpn}
            if "RS-485" in label:
                facts.update({ITEM: "Преобразователь интерфейса", "Интерфейс": "RS-485, Ethernet"})
        elif "поинт" in group.lower():
            brand = "ПОИНТ"
            facts = {
                ITEM: "Датчик",
                SERIES: label.split("-")[0],
                "Тип датчика": "Аналоговый" if "аналоговый" in desc else "Цифровой",
                "Назначение": "Температура воздуха"
                if "воздуха" in desc
                else "Температура теплоносителя",
            }
            if m := re.search(r"L=(\d+)", desc):
                facts["Длина датчика"] = (m[1], "мм")
            if "накладной" in desc:
                facts["Исполнение"] = "Накладной"
        elif "ТЕПЛОСИЛА ВК" in group:
            facts, problem = sensor(label, desc)
            if problem:
                mpn = None
        else:
            raise SourceFormatError(f"Неизвестный прибор {label}")
        out.add(
            grid.title,
            n,
            f"D{n}",
            grid.line(n),
            name=label if not desc else f"{facts[ITEM]} {label}",
            brand=brand,
            manufacturer="ТЕПЛОСИЛА ВК" if "ТЕПЛОСИЛА ВК" in group else brand,
            identity=[brand, label],
            facts=facts,
            path=["Автоматика", group],
            price=price,
            mpn=mpn,
            issue=problem,
            extra=dict(marking=label, description=desc),
        )
        out.stats[group] += 1


def simple(grid, out):
    group = grid.title
    adapter = group == "Адаптеры"
    threaded = adapter or group == "Грязевики"
    special_text = next(
        (grid.text(r, "B") for r in range(1, grid.height + 1) if "согласован" in grid.text(r, "B")),
        "",
    )
    for n in range(1, grid.height + 1):
        cell = "C" if threaded else "B"
        price = grid.val(n, cell, direct=True)
        if not isinstance(price, (float, int)):
            continue
        label = grid.text(n, "B" if threaded else "A")
        stamp = label.translate(str.maketrans("ТС", "TC"))
        terms, conditions, mpn = {}, {}, label
        if adapter:
            mpn = None
            facts = {ITEM: "Адаптер", "Исполнение": label}
            if "спецзаказ" in grid.text(n, "D").lower():
                if not (m := re.search(r"от\s+(\d+)\s*шт", special_text)):
                    raise SourceFormatError("Проверьте минимальную партию")
                conditions["minimum_order_quantity"] = m[1]
                terms.update(special_order=True, lead_by_agreement=True, order_note=special_text)
                out.stats["special_orders"] += 1
        elif threaded and (m := re.search(r"DN0*(\d+)\s*PN\s*(\d+)", label)):
            facts = {ITEM: "Грязевик", SERIES: "ТГВА", DN: m[1], PN: m[2]}
        elif m := re.fullmatch(r"TCV-(\d+)-(\d+)сч-1-S(?:\s*\(корпус (.+)\))?", stamp):
            facts = {
                ITEM: "Клапан",
                "Вид": "Обратный",
                SERIES: "TCV",
                DN: m[1],
                PN: m[2],
                "Материал корпуса": "Серый чугун",
                "Происхождение корпуса": m[3],
            }
            mpn = None if m[3] else stamp
            if "по запросу" in grid.text(n, "C").lower():
                terms["delivery_on_request"] = True
                conditions["delivery_terms"] = "По запросу"
                out.stats["on_request"] += 1
        elif m := re.fullmatch(r"(TBV(?:-3)?)-(\d+)-([\d,\.]+)/(TSL-(\d+)-(1A?)-(\d+))", stamp):
            facts = {
                ITEM: "Кран",
                "Вид": "Шаровой регулирующий",
                SERIES: m[1],
                DN: m[2],
                FLOW: (m[3], "м³/ч"),
                "Количество ходов": "3" if m[1] == "TBV-3" else "2",
                MODEL: m[4],
                "Тип привода": "Поворотный электрический",
                "Крутящий момент": (int(m[5]), "Н·м"),
                MODE: "Аналоговое" if m[6] == "1A" else "Трёхпозиционное",
                VOLT: (m[7], "В"),
            }
        elif m := re.fullmatch(r"ESB-(\d+)-(\d+)-(\d+)-X1-X2", stamp):
            facts = {
                ITEM: "Система аварийной защиты",
                SERIES: "ESB",
                "Ду обратного трубопровода": m[1],
                "Ду подающего трубопровода": m[2],
                PN: m[3],
                STAMP: label,
                "Возможные диапазоны настройки": grid.text(n_header(grid), "B"),
            }
            mpn = None
        else:
            raise SourceFormatError(f"Не распознано исполнение {label}")
        out.add(
            group,
            n,
            cell + str(n),
            grid.line(n),
            name=label,
            brand=BRAND,
            identity=stamp,
            facts=facts,
            path=[facts[ITEM], group],
            price=price,
            mpn=mpn,
            terms=terms,
            conditions=conditions,
            extra=dict(marking=label),
        )


def n_header(grid):
    return next(
        i - 1
        for i in range(2, grid.height + 1)
        if grid.text(i, "A").startswith("Маркировка системы")
    )
