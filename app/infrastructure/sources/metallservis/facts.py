# app/infrastructure/sources/metallservis/facts.py
"""Свойства одного варианта московского прайса по локальной шапке и тексту ячеек."""

import re
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.characteristics import decimal_text

_NUMBER = r"\d+(?:[.,]\d+)?"
_PAIR = re.compile(rf"({_NUMBER})\s*[xх×]\s*({_NUMBER})", re.I)
_STEEL = re.compile(r"(?<!\w)(?:Ст\d+\w*|\d{2,3}[ХГСЮКНВТФПБД]\w*(?:-\w+)?)(?!\w)", re.I)
_STANDARD = re.compile(r"\b(ГОСТ|DIN)\s*(\d+(?:\.\d+)*(?:-\d+)?)", re.I)
_MM = {
    "диаметр": "Диаметр",
    "стенка": "Толщина стенки",
    "толщина": "Толщина",
    "длина": "Длина",
    "ширина": "Ширина",
    "размер": "Размер",
}


def _decimal(value: str) -> str:
    """Убирает различия формата физических величин, сохраняя марки и индексы как текст."""
    return decimal_text(Decimal(value.replace(",", ".")))


@dataclass
class _Cells:
    """Собирает факты с координатой источника на выбранной половине страницы."""

    row: dict
    token: str
    facts: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        """Исходная левая ячейка без добавления текста группы."""
        return self.row["primary"]

    @property
    def group(self) -> str:
        """Заголовок над локальной шапкой."""
        return self.row["group"].upper()

    @property
    def label(self) -> str:
        """Подпись второй колонки в данном блоке."""
        return self.row["header"][1].strip().lower()

    @property
    def second(self) -> str:
        """Размер может поступить из продолжения даже на следующей странице."""
        address = self.row["address"]
        return self.row.get("second_address") or ("B" if address[0] == "A" else "G") + address[1:]

    def add(
        self, name: str, value: str, unit: str | None = None, source: str | None = None
    ) -> None:
        """Отделяет исходную пару от её последующей нормализации словарём каталога."""
        if value:
            item = dict(name=name, value=value, unit=unit, source=source or self.row["address"])
            if item not in self.facts:
                self.facts.append(item)

    def measure(self, name: str, value: str, unit: str = "мм", source: str | None = None) -> None:
        """Не считает нулевую заглушку размером товара."""
        if re.fullmatch(_NUMBER, value) and _decimal(value) != "0":
            self.add(name, _decimal(value), unit, source)

    def variant(self, role: str | None = None) -> None:
        """Привязывает одно значение перечня к его роли или оставляет исходную подпись."""
        if not self.token:
            return
        name = role or _MM.get(self.label)
        if name and re.fullmatch(_NUMBER, self.token) and _decimal(self.token) != "0":
            self.measure(name, self.token, source=self.second)
        else:
            self.raw()

    def raw(self) -> None:
        """Для неоднозначной роли не создаёт физической единицы и строгого ограничения."""
        self.add(f"Параметр прайса ({self.label or 'без подписи'})", self.token, source=self.second)


def _shared(c: _Cells) -> None:
    """Читает стандарт и маркировку обработки с исходным адресом группы или строки."""
    for text, address in ((c.row["group"], c.row.get("group_address")), (c.text, c.row["address"])):
        for standard, code in _STANDARD.findall(text):
            c.add(standard.upper(), f"{standard.upper()} {code}", source=address)
        for match in re.finditer(
            r"\b([гх]/[кд]|н/обр|обр|УЗК|отож\w*|калиброванный|обточенный)\b", text, re.I
        ):
            name = (
                "Технология"
                if match[1].lower() in {"г/к", "х/к", "г/д", "х/д"}
                else "Вид обработки"
            )
            c.add(name, match[1], source=address)
        for match in re.finditer(r"\b(?:неконд\w*|уценка|брак|[12] сорт)\b", text, re.I):
            c.add("Состояние", match[0], source=address)
        for match in re.finditer(
            r"\b(?:Zn\s*\d+(?:[/-]\d+)?|ц\d+|оцинк\w*|без покрытия|цинк|никель)\b", text, re.I
        ):
            if match[0].lower().startswith("оцинк") and text[: match.start()].lower().endswith(
                "без "
            ):
                continue
            value = "оцинк" if match[0].lower().startswith("оцинк") else match[0]
            c.add("Покрытие", value, source=address)


def _section(c: _Cells, pair: re.Match, *, sides: bool) -> None:
    """Сохраняет порядок осей профиля, не присваивая размеру полки роль диаметра."""
    a, b = map(_decimal, pair.groups())
    c.add("Размер профиля", f"{a}×{b}", "мм")
    if sides:
        c.measure("Ширина", a)
        c.measure("Высота", b)


def _tube(c: _Cells) -> None:
    """Диаметр круглой трубы, условный проход ВГП и габариты профиля различаются."""
    if m := re.match(rf"ДУ\s*({_NUMBER})\b", c.text, re.I):
        c.measure("Номинальный диаметр", m[1])
    elif m := _PAIR.match(c.text):
        _section(c, m, sides=True)
    elif m := re.match(rf"({_NUMBER})\b", c.text):
        if "КВАДРАТ" in c.group:
            c.measure("Ширина", m[1])
            c.measure("Высота", m[1])
            c.add("Форма сечения", "квадрат", source=c.row.get("group_address"))
        elif not any(word in c.group for word in ("ПРЯМОУГ", "ОВАЛ")):
            c.measure("Наружный диаметр", m[1])
    if m := _STEEL.search(c.text):
        if not _PAIR.fullmatch(m[0]):
            c.add("Марка стали", m[0])
    c.variant()


def _stainless(c: _Cells) -> None:
    """Различает марку AISI, отечественное обозначение и отделку поверхности."""
    if m := re.search(r"\bAISI\s*(\d{3}(?:\s*(?:L|S|Ti))?)\b", c.text, re.I):
        c.add("Марка стали", "AISI " + m[1].replace(" ", ""))
    if m := re.search(r"\b(?:No\s*1|2B|BA|4N|DECO\d+|TEAR PLATE)(?:\+L?PE)?\b", c.text, re.I):
        c.add("Тип поверхности", m[0])
    if c.group.startswith("ТРУБЫ"):
        _tube(c)
        return
    if m := _STEEL.search(c.text):
        c.add("Марка стали", m[0])
    if "ОТВОД" in c.group:
        # Во второй ячейке с подписью «толщина» у отводов повторяется диаметр.
        if m := re.search(r"(\d+)°", c.text):
            c.add("Угол", m[1], "град")
        if m := re.search(rf"\b{_PAIR.pattern}\b", c.text, re.I):
            c.measure("Наружный диаметр", m[1])
            c.measure("Толщина стенки", m[2])
        c.raw()
    else:
        c.variant()


def _alloy(c: _Cells) -> None:
    """У цветного проката марка сплава не становится маркой стали."""
    if c.group == "МЕДНАЯ ТРУБКА":
        c.add("Состояние", c.text)
    elif c.text:
        c.add("Марка", c.text.split()[0])
        if m := re.search(r"\b(?:H\d{3}|T\d{1,4}|Т\d)\b", c.text):
            c.add("Состояние", m[0])
    if "УГОЛОК" in c.group:
        if m := _PAIR.search(c.text):
            _section(c, m, sides=False)
        if c.label == "полка":
            c.raw()
            return
    if "диаметр" in c.row["header"][0].lower() and "ТРУБА" in c.group:
        if m := re.match(rf"\S+\s+({_NUMBER})\b", c.text):
            c.measure("Наружный диаметр", m[1])
        c.variant("Толщина стенки")
        return
    c.variant()


def _rolled(c: _Cells) -> None:
    """Читает листовой, качественный и сортовой прокат и локальные шапки метизов."""
    first = c.row["header"][0].lower()
    if c.label == "хар-ка":
        if m := re.match(_NUMBER, c.text):
            c.add("Размер", _decimal(m[0]))
        c.add("Исполнение", c.token, source=c.second)
        return
    if c.group == "АРМАТУРА":
        if m := re.search(r"\bкл\.?\s*[АA]\d+(?:\s+[АA]\d+[СC]?(?:;\d+)*)?", c.text, re.I):
            c.add("Класс арматуры", m[0])
        if m := _STEEL.search(c.text):
            c.add("Марка стали", m[0])
    elif c.group.startswith("СЕТКА"):
        if m := _PAIR.match(c.text):
            c.measure("Размер ячейки", m[1])
            c.measure("Диаметр проволоки", m[2])
    elif c.group.startswith(("УГОЛОК", "ШВЕЛЛЕР")):
        if m := _PAIR.match(c.text):
            _section(c, m, sides=False)
    elif first == "диаметр":
        _fastener(c)
        return
    elif "ширина" in first:
        if m := re.match(rf"(?:([^\s]+)\s+)?({_NUMBER})\b", c.text):
            if m[1]:
                c.add("Марка стали" if "СТАЛЬ" in c.group or "ПОЛОСА" in c.group else "Марка", m[1])
            c.measure("Ширина", m[2])
    elif c.group == "ЭЛЕКТРОДЫ СВАРОЧНЫЕ":
        if not c.text.lower().startswith("уп."):
            c.add("Марка", c.text)
    elif first == "марка" and c.text and not _STANDARD.match(c.text):
        is_alloy = "НИХРОМ" in c.group or "СПЛ" in c.group
        c.add("Марка" if is_alloy else "Марка стали", c.text.split()[0])
    elif m := _STEEL.match(c.text):
        c.add("Марка стали", m[0])
    if "ПРОСЕЧНО" in c.group and c.text.upper().startswith("ПВЛ-"):
        c.add("Марка", c.text)
        c.raw()
    else:
        c.variant()


def _profile(c: _Cells) -> None:
    """Цвет и марка профнастила отделены от подтверждённой толщины."""
    if m := re.match(r"[А-ЯA-Z]+\d+\b", c.text, re.I):
        c.add("Профиль", m[0])
    if m := re.search(r"\b(?:RAL\s*\d{4}|W\d{3})\b", c.text, re.I):
        c.add("Цвет", m[0])
    if m := re.search(r"\b(\d+)\((\d+)\)-", c.text):
        c.add("Ширина по обозначению", m[0][:-1], "мм")
    c.variant()


def _fastener(c: _Cells) -> None:
    """Изолирует класс прочности и стандарт, чтобы их числа не стали диаметром."""
    text = _STANDARD.sub("", c.text)
    if m := re.search(rf"\bк\.?\s*п\.?\s*({_NUMBER})", text, re.I):
        c.add("Класс прочности", m[1].replace(",", "."))
        text = text[: m.start()]
    if c.label != "диаметр" and "диаметр" in c.row["header"][0].lower():
        if m := re.search(rf"(?<!\S)({_NUMBER})(?=\s|$)", text):
            if c.group == "ПЕРФОРИРОВАННЫЙ КРЕПЁЖ":
                if _decimal(m[1]) != "0":
                    c.add("Размер", _decimal(m[1]))
            else:
                c.measure("Диаметр", m[1])
    if c.group == "ЦЕПИ" and (m := re.search(rf"\bЦепь\s+({_NUMBER})\s+(.+)", c.text, re.I)):
        c.add("Размер", _decimal(m[1]))
        c.add("Исполнение", m[2])
    c.variant()


def _construction(c: _Cells) -> None:
    """Извлекает явно указанное исполнение арматуры и способ присоединения."""
    for pattern, value in (
        (r"\bстал(?:ь|ьн\w*)\b", "сталь"),
        (r"\bлат(?:ун\w*)?\b", "латунь"),
        (r"\bчугун\w*", "чугун"),
        (r"\bбиметаллическ\w*", "биметалл"),
        (r"\bалюминиев\w*", "алюминий"),
        (r"\bрезин\w*", "резина"),
        (r"\bпаронит\w*", "паронит"),
        (r"\bполиэтилен\w*", "полиэтилен"),
        (r"\bкаучук\w*", "каучук"),
        (r"\bсиликон\w*", "силикон"),
    ):
        if re.search(pattern, c.text, re.I):
            c.add("Материал", value)
            break
        if re.search(pattern, c.group, re.I):
            c.add("Материал", value, source=c.row.get("group_address"))
            break
    if m := re.search(
        r"\b(?:фланцев\w*|муфтов\w*|приварн\w*|под приварку|резьбов\w*|ВР|НР)\b", c.text, re.I
    ):
        c.add("Присоединение", m[0])
    for m in re.finditer(
        r"\b(?:воротниковый|плоский|равнопроходной|переходной|шовный|торцевая|клиновая|литая|газовы\w*|под электропривод|с редуктором|ручной с маховиком)\b",
        c.text,
        re.I,
    ):
        c.add("Исполнение", m[0])


def _engineering(c: _Cells) -> None:
    """Фланец, радиатор и рулон делят одну шапку с разным смыслом параметра."""
    _construction(c)
    if m := re.search(rf"\b[РP][уy]\s*({_NUMBER}(?:-{_NUMBER})?)\b", c.text, re.I):
        c.add("Номинальное давление", m[1].replace(",", "."))
    if m := re.search(rf"\bL\s*=\s*({_NUMBER})\s*мм\b", c.text, re.I):
        c.measure("Длина", m[1])
    if c.group == "РАДИАТОРЫ":
        if m := re.search(r"(\d+)\s*Вт\b", c.text, re.I):
            c.add("Мощность", m[1], "Вт")
        c.raw()
        return
    if "РУЛОН" in c.text.upper():
        if m := re.search(
            rf"({_NUMBER})\s*мм\s*[xх×]\s*({_NUMBER})\s*м\s*[xх×]\s*({_NUMBER})\s*м\b", c.text, re.I
        ):
            c.measure("Толщина", m[1])
            c.measure("Ширина", m[2], "м")
            c.measure("Длина", m[3], "м")
        c.raw()
        return
    if m := re.search(r"\bДу\s*(\d+)\s*выход", c.text, re.I):
        c.add("Количество выходов", m[1])
        c.variant("Номинальный диаметр")
    elif m := re.search(rf"\bДу\s*({_NUMBER})((?:[хx×]{_NUMBER})*)", c.text, re.I):
        c.measure("Номинальный диаметр", m[1])
        if m[2]:
            c.add("Размер", m[1] + m[2], "мм")
        if c.token and re.fullmatch(_NUMBER, c.token) and _decimal(c.token) != _decimal(m[1]):
            c.add("Проверка размера", f"Ду {m[1]}, в колонке диаметра {c.token}", source=c.second)
    elif re.search(r"\bДу\b", c.text, re.I):
        c.variant("Номинальный диаметр")
    elif re.search(r"\bДн\b", c.text, re.I):
        c.variant("Наружный диаметр")
    else:
        c.variant()


_PROFILES = {
    "engineering": _engineering,
    "kachestvst": _rolled,
    "cvetmet": _alloy,
    "krepezh": _fastener,
    "listovojprokat": _rolled,
    "metizy": _rolled,
    "nerzhaveika": _stainless,
    "profnastil": _profile,
    "sortovojprokat": _rolled,
    "truby": _tube,
}


def extract(series: str, row: dict, token: str) -> list[dict]:
    """Возвращает только факты выбранного варианта, независимые от цены и соседних товаров."""
    c = _Cells(row, token)
    _shared(c)
    if m := re.search(rf"(?<!\S)({_NUMBER})\s*м\b", c.text, re.I):
        if "РУЛОН" not in c.text.upper() and series in {
            "engineering",
            "metizy",
            "sortovojprokat",
            "truby",
        }:
            c.measure("Длина", m[1], "м")
    if profile := _PROFILES.get(series):
        profile(c)
    else:
        c.raw()
    return c.facts
