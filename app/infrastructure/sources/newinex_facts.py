# app/infrastructure/sources/newinex_facts.py
"""Значения в исходных единицах для названия и факты для словаря NEWINEX."""

import re
from dataclasses import dataclass, field

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.drive_facts import dimensions, modes, normalize
from app.infrastructure.sources.matrix_book import Grid

POWER = "Мощность двигателя"
CURRENT = "Номинальный ток"
_FILTER = re.compile(r"(NFI-\d+-[\w.,-]+) (\d+(?:[.,]\d+)?) ?[АA]", re.I)
_RESISTOR = re.compile(r"(RXLG-[\w,-]+) (\d+) ?Вт (\d+) ?Ом", re.I)
_NFI_CERTIFICATE = (
    "https://www.newinex.ru/catalog/dopolnitelnoe-oborudovanie/ems-filtry/"
    "ems-filtr-nfi-0450-0-4s-450a.html"
)


def _display(value: str) -> str:
    return value.replace(".", ",").replace("×", "х")


@dataclass
class Line:
    """Источники фактов указывают на левый верхний угол реального объединения."""

    g: Grid
    n: int
    heading: int
    code: str
    facts: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    conditions: dict = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    def put(
        self, name: str, value: str, col: str, unit: str | None = None, *, row: int | None = None
    ) -> None:
        if not value:
            return
        self.facts[name] = (value, unit) if unit else value
        self.sources[name] = self.g.anchor(row or self.n, col)

    def measure(self, name: str, col: str, unit: str, *, show: bool = True) -> str:
        value = normalize(self.g.val(self.n, col))
        if value in ("", "-", "—"):
            return ""
        if not re.fullmatch(r"\d+(?:\.\d+)?", value):
            raise SourceFormatError(f"{self.g.title} {col}{self.n} — проверьте {name}")
        self.put(name, value, col, unit)
        if show:
            self.parts.append(f"{_display(value)} {unit}")
        return value

    def size(self, col: str, *, starter: bool = False, mount: bool = False) -> None:
        text = self.g.text(self.n, col)
        if not text:
            return
        material = re.search(r" (пластик|алюминий)$", text, re.I) if starter else None
        values = dimensions(text[: material.start()] if material else text).split("×")
        if len(values) not in ((2,) if mount else (3, 4)) or not all(
            re.fullmatch(r"\d+(?:[.,]\d+)?", item) for item in values
        ):
            raise SourceFormatError(f"{self.g.title} {col}{self.n} — проверьте размеры")
        size = "×".join(map(normalize, values))
        name = "Монтажные размеры" if mount else "Размеры"
        # Монтажные размеры в действующем словаре — буквальное поле без единицы.
        self.put(name, size, col, None if mount else "мм")
        suffix = "" if starter else " мм"
        if material:
            self.put("Материал корпуса", material[1], col)
            suffix = " " + material[1]
        self.parts.append(("монтаж " if mount else "") + _display(size) + suffix)

    def starter(self, title: str, top: int) -> None:
        self.put("Тип изделия", "Устройство плавного пуска", "A", row=top)
        self.put("Серия", title.split()[1], "A", row=top)
        if "встроенным байпасом" in title.lower():
            self.put("Встроенный байпас", "да", "A", row=top)
        power = self.measure(POWER, "B", "кВт")
        model = re.match(r"SRM-B-([\d.,]+)", self.code)
        if power and model and normalize(model[1]) != power:
            self.issues.append(
                f"{self.code} — мощность двигателя по B{self.n} {_display(power)} кВт "
                "отличается от числа в обозначении"
            )
        self.size("C", starter=True)
        mount = "монтаж" in self.g.text(self.heading, "D").lower()
        if mount:
            self.size("D", starter=True, mount=True)
        weight = "E" if mount else "D"
        self.measure("Масса", weight, "кг")
        self.raw["assumed_units"] = {
            self.g.anchor(self.n, col): unit
            for col, unit in {"C": "мм", **({"D": "мм"} if mount else {}), weight: "кг"}.items()
            if unit not in self.g.text(self.heading, col).lower()
        }
        if self.raw["assumed_units"]:
            self.raw["assumed_units_source"] = "newinex_xlsx"

    def converter(self, title: str, top: int | None, supply: tuple[int, re.Match] | None) -> None:
        if supply is None:
            raise SourceFormatError(f"{self.g.title} A{self.n} — не определена группа питания")
        ref, voltage = supply
        series = title.split()[-1]
        self.facts.update({"Тип изделия": "Преобразователь частоты", "Серия": series})
        self.sources.update(
            dict.fromkeys(("Тип изделия", "Серия"), f"A{top}" if top else self.g.title)
        )
        if series.endswith("-IP65"):
            self.put("Степень защиты", "IP65", "A")
        self.raw.update(supply_header=voltage[0], supply_cell=f"A{ref}")
        self.put("Количество фаз", voltage[1], "A", "шт", row=ref)
        self.put("Входное напряжение", voltage[2], "A", "В", row=ref)
        self.parts.append(f"{voltage[1]} {'фаза' if voltage[1] == '1' else 'фазы'} {voltage[2]} В")
        fields = {}
        for col, name, prefix, unit in (
            ("B", "Номинальный входной ток", "вх. ток ", "А"),
            ("C", "Номинальный выходной ток", "вых. ток ", "А"),
            ("D", POWER, "", "кВт"),
        ):
            value = self.g.text(self.n, col)
            if value in ("", "-", "—"):
                continue
            if not re.fullmatch(r"\d+(?:[.,]\d+)?(?:\s*/\s*\d+(?:[.,]\d+)?)?", value):
                raise SourceFormatError(f"{self.g.title} {col}{self.n} — проверьте режимы")
            fields[name] = value, unit
            fact_name = name + (" по режимам" if "/" in value else "")
            self.sources[fact_name] = self.g.anchor(self.n, col)
            self.parts.append(
                prefix + "/".join(_display(normalize(p)) for p in value.split("/")) + " " + unit
            )
        self.raw["modes"] = modes(self.facts, fields)
        dims = [
            self.measure(name, col, "мм", show=False)
            for col, name in zip("EFG", ("Высота", "Ширина", "Глубина"), strict=True)
        ]
        if all(dims):
            self.parts.append("х".join(map(_display, dims)) + " мм")
        else:
            self.parts.extend(
                f"{axis} {_display(dim)} мм"
                for axis, dim in zip(("высота", "ширина", "глубина"), dims, strict=True)
                if dim
            )
        self.measure("Масса", "H", "кг")

    def _filter_current(self) -> None:
        current = normalize(self.g.val(self.n, "C"))
        model = _FILTER.fullmatch(self.code)
        if not model:
            self.issues.append("Ток по обозначению фильтра не подтверждён")
            return
        self.put("Модель", model[1], "A")
        declared = normalize(model[2])
        if declared == current:
            self.put(CURRENT, current, "C", "А")
            return
        # Единственное подтверждённое расхождение. Любая смена пары значений
        # отменяет исключение, даже если координаты остались прежними.
        confirmed = (model[1], declared, current) == ("NFI-0450-0,4S", "450", "420")
        conflict = dict(
            code_current=declared,
            column_current=current,
            confirmed=confirmed,
            code_cell=f"A{self.n}",
            column_cell=self.g.anchor(self.n, "C"),
            url=_NFI_CERTIFICATE if confirmed else None,
        )
        self.conditions["current_conflict"] = self.raw["current_conflict"] = conflict
        self.issues.append(
            f"В A{self.n} — {declared} А, в {conflict['column_cell']} — {current or 'нет данных'} А. "
            + (
                "Подтверждено 450 А по карточке поставщика"
                if confirmed
                else "Ток требует подтверждения"
            )
        )
        if confirmed:
            self.put(CURRENT, declared, "A", "А")

    def _resistor(self, top: int) -> None:
        self.put("Тип изделия", "Тормозной резистор", "A", row=top)
        if re.search(r"алл?юминий", self.g.text(top, "A"), re.I):
            self.put("Материал корпуса", "алюминий", "A", row=top)
        power = normalize(self.g.val(self.n, "C"))
        match = _RESISTOR.fullmatch(self.code)
        if match:
            self.put("Модель", match[1], "A")
            self.put("Сопротивление", normalize(match[3]), "A", "Ом")
            if power and normalize(match[2]) != power:
                self.issues.append("Мощность в коде резистора расходится с колонкой C")
            else:
                self.put("Мощность резистора", normalize(match[2]), "A", "Вт")
        else:
            self.measure("Мощность резистора", "C", "Вт")

    def accessory(self, top: int | None, filter_header: int | None) -> None:
        if self.g.title == "Панели управления":
            self.facts["Тип изделия"] = "Панель управления"
            self.sources["Тип изделия"] = self.g.title
            return
        if self.g.title in ("ЭМС фильтры", "Резисторы"):
            self.conditions["stock_status"] = self.g.text(self.n, "B") or None
        if self.g.title == "Резисторы":
            self._resistor(top)
            self.size("D")
            self.measure("Масса", "E", "кг")
            return
        if self.g.title == "ЭМС фильтры":
            if not filter_header:
                raise SourceFormatError("Не определена группа входных ЭМС-фильтров")
            self.raw["filter_header"] = self.g.val(filter_header, "A")
            self.put("Тип изделия", "Входной ЭМС-фильтр", "A", row=top)
            self.put("Назначение", "входной", "A", row=filter_header)
            self._filter_current()
            power, target = "D", POWER
        else:
            kind = "Входной" if self.g.title.startswith("Вход") else "Выходной"
            self.put("Тип изделия", kind + " дроссель", "A", row=top)
            self.put("Назначение", kind.lower(), "A", row=top)
            self.measure(CURRENT, "B", "А")
            self.measure("Индуктивность", "D", "мГн")
            power, target = "C", "Мощность преобразователя частоты"
        if self.g.text(self.n, power):
            unverified = dict(
                value=self.g.val(self.n, power),
                label=self.g.text(self.heading, power),
                cell=self.g.anchor(self.n, power),
                target=target,
            )
            self.conditions["unverified_power"] = self.raw["unverified_power"] = unverified
            self.issues.append("Мощность — единица требует подтверждения")
        self.size("E")
        self.measure("Масса", "F", "кг")
