# app/infrastructure/sources/shimge.py
"""Прайс ТСК. Признаки SHIMGE читаются из описания после полного индекса модели."""

import re
from collections import Counter

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import key
from app.infrastructure.sources.generic import GenericParser, product_row
from app.infrastructure.sources.grandfar_facts import positive
from app.infrastructure.sources.matrix_book import cents, decimal, finish, grids
from app.infrastructure.sources.pump_facts import NUM, electric, equipment

HYDRAULICS = re.compile(
    rf"([QHН])\s*(ном|макс|max|мах)\.?\s*=?\s*({NUM})\s*(м[³3](?:/ч(?:ас)?)?|м)\b", re.I
)
FLAGS = (
    ("канализацион", "Тип насоса", "Канализационный"),
    ("центробежн", "Тип насоса", "Центробежный"),
    ("циркуляцион", "Тип насоса", "Циркуляционный"),
    ("дожимной", "Тип насоса", "Дожимной"),
    ("многоступенчат", "Конструкция", "Многоступенчатый"),
    ("одноступенчат", "Конструкция", "Одноступенчатый"),
    ("погружн", "Способ установки", "Погружной"),
    ("вертикальн", "Ориентация", "Вертикальный"),
    ("горизонтальн", "Ориентация", "Горизонтальный"),
    ("нержавеющей стал", "Материал", "Нержавеющая сталь"),
    ("мокрым ротором", "Тип ротора", "Мокрый"),
    ("резьбовым соедин", "Тип соединения", "Резьбовое"),
    ("фланцев", "Тип соединения", "Фланцевое"),
    ("поплавков", "С поплавком", "Да"),
    ("режущим диском", "Режущий диск", "Да"),
    ("частотным преобразовател", "Частотный преобразователь", "Да"),
    ("трехступенчат", "Число ступеней регулирования", "3"),
    ("ин-лайн", "Исполнение", "Ин-лайн"),
    ("консольно-моноблочн", "Конструкция", "Консольно-моноблочный"),
    ("односторонним всасыванием", "Исполнение", "Одностороннее всасывание"),
)


def hydraulics(f, text, warnings):
    for tag, mode, val, unit in HYDRAULICS.findall(text):
        nominal = mode.lower() == "ном"
        flow = tag.upper() == "Q"
        if flow:
            if unit == "м":
                warnings.append("Неверная размерность расхода")
                continue
            if "/" not in unit:
                warnings.append("Неполная единица расхода, принято м³/ч по контексту Q")
            label = "Номинальная производительность" if nominal else "Максимальный расход"
        else:
            if unit != "м":
                warnings.append(f"Некорректная единица напора {val} {unit}, значение пропущено")
                continue
            label = "Номинальный напор" if nominal else "Максимальный напор"
        f.add(label, positive(val), "м³/ч" if flow else "м")
    for pattern, label in (
        (r"монтажная длина\s*=?\s*", "Монтажная длина"),
        (r"высота всасывания\s*=?\s*", "Высота всасывания"),
        (r"кабелем\s*", "Длина кабеля"),
    ):
        if m := re.search(pattern + rf"({NUM})\s*(мм|м)\b", text, re.I):
            f.add(label, positive(m[1]), m[2].lower())
    if dn := re.search(r"\bDN\s*=?\s*(\d+)", text, re.I):
        f.connection("DN" + dn[1], "мм")
    if pair := re.search(rf"вход/выход\s*({NUM})\s*\*\s*({NUM})\s*дюйм", text, re.I):
        for i, k in enumerate(("входного", "выходного"), 1):
            f.add(f"Диаметр {k} отверстия (дюйм)", positive(pair[i]))
        f.add("Размеры входа/выхода", positive(pair[1]) + "×" + positive(pair[2]), "дюйм")
    elif part := re.search(r"(вход/выход|выход|вход)\s+(\d+)", text, re.I):
        for word, k in (("вход", "входного"), ("выход", "выходного")):
            if word in part[1].lower():
                f.add(f"Диаметр {k} отверстия", positive(part[2]), "мм")


def describe(model, series, text, warnings):
    f = equipment("SHIMGE", model, series)
    electric(f, text)
    hydraulics(f, text, warnings)
    for fragment, label, value in FLAGS:
        if fragment in key(text):
            f.add(label, value)
    execution = []
    if medium := re.search(r"\b(вода или этиленгликоль|вода|этиленгликоль)\b", text, re.I):
        execution.append(medium[1].capitalize())
        f.add("Рабочая среда", execution[-1])
    if temp := re.search(r"([+-]?\d+)\s*(?:…|\.{3})\s*([+-]?\d+)\s*°[CС]", text, re.I):
        execution.append(temp[1] + "…" + temp[2])
        f.add("Температура рабочей среды", execution[-1], "°C")
    if execution:
        f.identity["execution"] = " ".join(execution)
    if ie := re.search(r"\bIE\d\b", text, re.I):
        f.add("Класс энергоэффективности", ie[0].upper())
    if steel := re.search(r"AISI\s*\d+", text, re.I):
        f.add("Марка стали", steel[0])
    if re.search(r"[QHН]ном\s*=\s*м", text, re.I):
        warnings.append("Пустые номинальные параметры")
    return f


def read_item(grid, n, group, issues):
    a = grid.text(n, "A") or None
    name = grid.text(n, "B")
    price = decimal(grid.val(n, "C"), f"{grid.title}!C{n}")
    unit = grid.text(n, "D")
    model = re.split(r"[.,]\s+|\s+(?=[А-Я])", name, maxsplit=1)[0].strip()
    series = re.match(r"^\d*([A-Za-z]+(?:\(T\))?)", model)
    if not group or not price or not unit or not series:
        raise SourceFormatError(f"{grid.title}:{n}: неполная строка SHIMGE")
    warnings = []
    text = name[len(model) :]
    facts = describe(model, series[1], text, warnings)
    raw = dict(
        article=a,
        brand="SHIMGE",
        model=model,
        series=series[1],
        mpn=model,
        name=name,
        unit=unit,
        price_unit=unit,
        price_quantity="1",
        currency="RUB",
        vat_mode="unknown",
        listed_price=cents(price),
    )
    item = product_row(raw, {}, grid.title, n, chosen="listed_price")
    item["source_key"] = "|".join((a or "", model, *sorted(facts.identity.values())))
    item["values"].update(category_path=[group], **facts.identity)
    item["raw"].update(
        sheet=grid.title,
        row=n,
        columns=grid.line(n),
        warnings=warnings,
        param=facts.params,
        needs_enrichment="интеллектуальн" in key(text),
        source_terms=dict(
            price_labels={"listed_price": "Цена по прайсу"}, commercial_terms_confirmed=False
        ),
    )
    for warning in warnings:
        issues.append(dict(sheet=grid.title, row=n, message=warning))
    return item


class ShimgeParser(GenericParser):
    version = "shimge-xlsx-v1"

    def read_book(self, book, archive, config, checkpoint):
        rows, issues = [], []
        for grid in grids(book, archive, self.settings, checkpoint):
            if not grid.title:
                continue
            start = next(
                (
                    i
                    for i in range(1, grid.height)
                    if key(grid.text(i, "A")) == "артикул"
                    and key(grid.text(i, "B")) == "товар"
                    and "rub" in key(grid.text(i, "C"))
                    and key(grid.text(i + 1, "C")) == "цена"
                    and "ед" in key(grid.text(i + 1, "D"))
                ),
                None,
            )
            if not start:
                raise SourceFormatError(f"{grid.title}: нет заголовков прайса SHIMGE в рублях")
            group = None
            for n in range(start + 2, grid.height + 1):
                if not grid.text(n, "B", direct=True) and not grid.text(n, "C", direct=True):
                    group = grid.text(n, "A") or group
                    continue
                try:
                    rows.append(read_item(grid, n, group, issues))
                except ValueError as exc:
                    raise SourceFormatError(f"{grid.title}:{n}: {exc}") from exc
        codes = Counter(r["values"]["article"] for r in rows)
        missing = codes.pop(None, 0)
        collisions = {k: v for k, v in codes.items() if v > 1}
        for item in rows:
            if item["values"]["article"] in collisions:
                item["raw"]["warnings"].append("Артикул используется разными моделями")
                issues.append(
                    dict(
                        sheet=item["sheet"],
                        row=item["row"],
                        message="Артикул используется разными моделями",
                    )
                )
        return finish(
            rows,
            self.version,
            checkpoint,
            dict(
                selective_enrichment=True,
                missing_codes=missing,
                distinct_codes=len(codes),
                reused_codes=collisions,
                groups=dict(Counter(r["values"]["category_path"][0] for r in rows)),
            ),
            issues,
        )
