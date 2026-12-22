# app/domain/adl_models.py
"""Заводские обозначения из одной строки АДЛ. Не участвует в ключах и привязке акций."""

import re
from typing import NamedTuple


class Designation(NamedTuple):
    rule: str
    parts: tuple[str, ...] = ()

    @property
    def model(self) -> str | None:
        separator = " " if self.rule in {"motor", "steam_pump"} else " / "
        return separator.join(self.parts) or None


# Группы захвата — только исходные фрагменты. В частности, десятичная запятая
# и дробь внутри маркировки не являются границами текста.
_VALVES = {
    "level": r"(\d+-\d+/\d+[A-ZА-Я]+-\d+-[\w-]+),?\s*L\s*=\s*\d+\s*мм.*",
    "bv": r"(?:Шаровой кран )?(BV\d+(?:\.\d+){3}(?:\.[А-ЯA-Z]/[А-ЯA-Z])?)\.?(?:, .+)?",
    "bv_port": r"Шаровой кран 3-ходовой (BV\d+ ?[LTТ]-\d+) [LTТ]-порт",
    "valve": r"(?:обратный клапан|игольчатый вентиль|фильтр сетчатый) ([A-ZА-Я]+\d+\w*-\d+)",
    "pekos": r"Шаровой кран Pekos .+? ([РP][ОO]\d+-\w+-\d+-\d+), DN.*",
    "steel": r"(КШТХ?[. ]\d+\.\d+\.\d+ [а-я]/[а-я](?:\+R)?(?: NEW)?)(?: ?\(.*| (?:Lстр|с |в сборе).*)?",
    "gate": r"Шиберный затвор ГРАНОКС ?®? ([^, ]+),\s*DN.*",
    "swing": r"(ЗОП-\d+ х \d+) Затвор .*",
    "kr_drive": r"(KR\d+-\d+)\.? с электроприводом ([\w.]+), \d+ В",
    "balance": r"(?:(?:Динамический|Шаровый) клапан-партнер )?(КБА(?: \d+/\d+)?)(?: (?:с|без) .+)?",
    "orifice": r"Гранбаланс Дроссельная шайба (ДМ \d+)",
    "regulator": r"ГРАНРЕГ®? (КАТ[\d/]+-[\w/.,-]+)(?: Редукционный клапан .*)?",
    "control": r"(?:ГРАНРЕГ )?(КМ\d+[ФР] *- *\d+ *- *[\d.,]+ / [\w., -]+?)(?:, [\d.-]+ bar| Клапан .*)?",
    "float": r"(V ?YC\s*\d+(?:-DRM-\d+|[\d/хx.-]*))(?:\s*(?:цилиндр|плоск|сферич)\..*)?",
    "steam": r"(?:СТИМАКС|ГРАНСТИМ)® ([\w. ]+)",
    "steam_pump": r"(СТИМПАМП|СТИМФЛОУ)®(?: (\(\d+-х насосная\)))?",
    "safety": r"«?ПРЕГРАН[®»]? (КПП [\d-]+)",
    "reducers": r"([ХXQ]-[\d-]+S?) со штурвалом ([РPW]-\d+)",
    "servo": r"(PS[\w/-]+), \d+В, -?\d+°C",
    "ball": r"(?:Бостон|Чикаго|Тип) ([\d.]+|BV[\d-]+)",
    "air": r"(Гранэйр тип [А-Я])",
    "vent": r"Воздухоотводчик поплавковый (Flovent - \d+/\d+)" + '"',
    "separator": r"«(Гранконнект(?: С)?)»",
    "tank": r"«?Гранлевел»? тип ([А-Я]+ [\d ,/-]+)",
    "vessel": r"(Flexcon R[M]? \d+|Airfix R[P]?(?:-D)? \d+|Prescor (?:\(TUV\)|(?:S )?\d+))",
    "disc": r"(ЗП[А-ЯC]+-\d+х[\d.,]+ - [\w()/.-]+)",
}

_ELECTRIC = {
    "drive": r"(?:Преобразователь частоты GRANDRIVE )?(PFD ?\d+-[\w-]+-? ?\d+)(?:, .*)?",
    "starter": r"Устройство плавного пуска Grandrive (SSA-[\d-]+) \d[хx]\d+В.*",
    "breaker": r"((?:VFX|FDU)[\w-]+) с тормозным блоком",
    "special": r"(TSA-\d+) \(специсполнение для КНС\)",
    "board": r"(?:Инте[рp]фейс|Плата реле) .+, (\d+-\d+-\d+)",
    "panel": r"Панель выносная (BCP) для .*",
    "resistor": r"Тормозной резистор (IR\w+ \d+ \d+) Ом",
    "relay": r"(?:Монитор нагрузки|Трансформатор тока) (\w+\d+)",
    "limit_switch": r"Концевой выключатель, ([\w-]+), .*",
}

_PUMPS = {
    "motor": (
        r"(?:ГРАНПАМП )?(?:Насос (?:циркуляционный )?)?"
        r"((?:ЦНВ|ЦСН|ВМНч?|КС\w*|ПСН|ДСН|МНС|[МM]HC|AMTD?|LHN[DMМ]?|DPV(?:CF)?|IP|NC|3M\d|MATRIX)"
        r" [\w.,() /-]+?)(?:,? (?:\d+(?:[.,] ?\d+)?\s*кВ[тT]?|[13][хx]380|[13][хx]220|PN\d+|"
        r"\(кв(?:\.|адратный)).*|,)?"
    ),
    "support": r"Вильчатая опора ([ТT][АОAO] \d+-\d+ PN\d+)",
}

_RULES = [
    (name, re.compile(pattern, re.I))
    for patterns in (_VALVES, _ELECTRIC, _PUMPS)
    for name, pattern in patterns.items()
]
_ATOM = re.compile(r"(?=.*\d)\w[\w()/+.-]*\w|КБ[АЛЧ]|VR-B|PAW|PWS", re.I)
_WITHOUT = {
    "fitting": r"(?:Отвод|Фланец|Тройник|Муфта|Адаптор|Переход|Крест|Заглушка)\b.*?/(?:\d+°)?\s*[A-Za-z].*",
    "condensate": r"Конденсатная емкость на пар \(.*\)",
    "accessory": r"(?:Плата (?:подключения|резервного|цифрового|безопасного)|Панель управления|Передняя панель IP\d+|Набор потенциометра) .*",
}


def designation(row: dict) -> Designation:
    """Используем исходную ячейку, без display, артикула, заголовка блока и соседей."""
    name = row["name"].strip()
    if row.get("skip"):
        return Designation("skipped")
    pairs = tuple(
        value
        for label, value in row.get("fields", {}).values()
        if label in ("Наименование товара Бостон", "Наименование товара Чикаго")
        and value not in ("-", "—")
    )
    if pairs:
        return Designation("brands", pairs)
    for rule, pattern in _RULES:
        if match := pattern.fullmatch(name):
            parts = tuple(v for v in match.groups() if v)
            if rule == "motor":
                # У одной гидравлической части есть разные фланцы PN6/PN10
                # и числа полюсов. Эти индексы встречаются и после мощности.
                parts += tuple(re.findall(r"\b(?:PN\d+|\d+[PР])\b", name[match.end(1) :]))
            return Designation(rule, parts)
    for rule, pattern in _WITHOUT.items():
        if re.fullmatch(pattern, name, re.I):
            return Designation(rule)
    if _ATOM.fullmatch(name) and not re.fullmatch(r"(?:DN|PN|IP)?\d+(?:мм|кВт|В)?", name, re.I):
        return Designation("code", (name,))
    return Designation("unrecognized")


def product_model(primary: dict, bases: list[dict]) -> str | None:
    """У того же артикула в другой принятой книге иногда указано и исполнение."""
    value = designation(primary).model
    if not value or not primary.get("sku") or len(bases) < 2:
        return value
    extensions = {
        other
        for row in bases
        if row.get("sku") == primary["sku"]
        and (other := designation(row).model)
        and other.startswith(value + "-")
    }
    return next(iter(extensions)) if len(extensions) == 1 else value
