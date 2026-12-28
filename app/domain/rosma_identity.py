# app/domain/rosma_identity.py
"""Заводской реестр РОСМА. Код, обозначение исполнения и признаки из названия независимы."""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Set
from decimal import Decimal

from app.domain.catalog import normalized
from app.domain.catalog_instruments import TT, instrument_facts
from app.domain.characteristics import decimal_text
from app.domain.specification_characteristic_matching import canonical, organization

_BRAND = re.compile(r"\b(?:росма|rosma)\b", re.I)
_FORMAT = r"(?:[0-9]{11}|УТ-[0-9]{8})"
_CODE = re.compile(_FORMAT, re.I)
_TOKEN = re.compile(rf"(?<![\w+./-]){_FORMAT}(?![\w+/-]|\.\w)", re.I)
_CONTEXT = re.compile(
    r"(?:\b(?:росма|rosma)[»\"']?|\bарт(?:икул)?\.?|\bmpn|\bкод изделия)\s*[:№#]?\s*$", re.I
)
_REFERENCE = re.compile(r"\b(для|под|к|аналог|совместим\w*|кроме|подходит|взамен)\b([^;·]*)")
_TT_SERIES = re.compile(r"(?<![\w./-])тт-в\b")
_KIND = re.compile(
    r"\b(термоманометр|термометр|мановакуумметр|вакуумметр|манометр|датчик|преобразовател"
    r"|реле|клапан|переходник|блок|кран|гильз|фланец|фланц|кожух|комплект|прокладк"
    r"|трубк|указател|кронштейн|заглушк|охладител|подшипник|насос|кабел|катушк|бобышк"
    r"|демпфер|соединител|рукав|фитинг|разделител|набор|ниппел|отвод|кольц|устройств"
    r"|штуцер|скоб|патрон|мембран|коннектор|механизм|стрелк|коробк)\w*"
)
_MODELS = re.compile(
    r"(?<![\w-])(бт-\d+\.\d+[а-яa-z]*|(?:тмв?|тв|цм|кмв?|кв|тмд|тмс)-\d+[а-яa-z]*)"
    r"(?:\.(\d{2}))?(?![\w-]|\.\w)"
)
_MARKING = re.compile(
    r"\b(?P<model>бт-\d+\.\d+|т(?:мв?|в)-\d{3}[рт][а-я]*(?:\.\d{2})?)"
    r"\((?P<scale>[^()]+)\)\s*(?P<thread>[gr]\d+(?:/\d+)?|m\d+x\d+(?:\.\d)?)"
    r"(?:\.(?P<length>\d{2,3})(?=\.\d+\.))?"
    r"(?:\.(?P<accuracy>\d\.\d{1,2})(?!\w|\.\d))?"
)
_ACCURACY = re.compile(
    r"\b(?:кл\.\s*(?:т\.\s*)?|класс точности\s*[:=]?\s*)(\d\.\d{1,2})(?!\w|\.\d)"
)
_COMPARABLE = {
    "Модель",
    "Диаметр корпуса",
    "Длина погружной части",
    "Резьба присоединения",
    "Тип присоединения",
    "Расположение штуцера",
    "Условный проход",
    "Класс точности",
    "Нижний предел измерения температуры",
    "Верхний предел измерения температуры",
    "Нижний предел измерения давления",
    "Верхний предел измерения давления",
    "Напряжение питания",
    "Исполнение",
    "Напряжение питания катушки",
}


def body_diameter(model: str) -> str | None:
    """Диаметр корпуса в мм по карте заказа только для подтверждённых серий."""
    if m := re.fullmatch(r"БТ-(\d)\d\.(?:211|220)", model):
        return {"3": "63", "4": "80", "5": "100"}.get(m[1])
    if m := re.fullmatch(r"Т(?:МВ?|В)-(\d)10[РТ][А-Я]*", model):
        return {"1": "40", "2": "50", "3": "63", "5": "100", "6": "150"}.get(m[1])
    return None


def rosma_code(value: str | None) -> str | None:
    """Распознаёт только полный код производителя, не достраивая число нулями."""
    if not value:
        return None
    token = canonical(value).upper()
    return token if _CODE.fullmatch(token) else None


def rosma_brand(value: str | None) -> bool:
    """Использует штатную нормализацию названий организаций и точное имя бренда."""
    return bool(value and _BRAND.search(value) and _BRAND.fullmatch(organization(value)))


def title_codes(name: str) -> set[str]:
    """Полные токены имени годятся для отбора кандидатов, но не доказывают совпадение."""
    return {m[0].upper() for m in _TOKEN.finditer(canonical(name))}


def _own_title(title: str) -> str:
    """Убирает ссылки на другой прибор, сохраняя назначение вроде «для отопления»."""

    def own(match: re.Match) -> str:
        target = match[2].lstrip(" :«")
        if match[1] in {"для", "под", "к"} and not (
            _KIND.search(target)
            or _BRAND.match(target)
            or _MODELS.match(target)
            or TT.match(target)
            or _TOKEN.match(target)
        ):
            return match[0]
        return " "

    return _REFERENCE.sub(own, title)


def resolve_rosma_article(
    name: str, brand: str | None, article: str | None, registry: Set[str]
) -> tuple[str | None, str | None]:
    """Восстанавливает артикул из контекста производителя только по действующему реестру."""
    if not registry or not name or not (rosma_brand(brand) or _BRAND.search(name)):
        return article, None
    title = canonical(name)
    matches = list(_TOKEN.finditer(title))
    if not matches:
        return article, None
    if brand and not rosma_brand(brand):
        return article, "rosma_brand_conflict"
    codes = {m[0].upper() for m in matches}
    if len(codes) != 1:
        return article, "rosma_multiple_codes"
    code = codes.pop()
    if article and rosma_code(article) != code:
        return article, "rosma_article_conflict"
    if not _TOKEN.search(_own_title(title)):
        return article, "rosma_reference"
    if article:
        return article, None
    if code not in registry:
        return None, "rosma_unknown_code"
    prefix = title[: matches[0].start()]
    if _REFERENCE.search(prefix.split("·")[-1]) or not _CONTEXT.search(prefix):
        return None, "rosma_reference"
    return code, None


def _properties(values: Mapping, facts: Iterable[dict]) -> dict[str, set[str]]:
    """Учитывает только собственные признаки и готовые к сравнению величины в единицах словаря."""
    title = _own_title(canonical(values.get("name", "")))
    fields = defaultdict(set)
    declared = instrument_facts(title)
    if kind := _KIND.search(title):
        # Неполное или неоднозначное обозначение серии не подтверждает ни одну модель.
        if (
            kind[1] == "термометр"
            and _TT_SERIES.search(title)
            and not any(f["name"] == "Модель" and TT.fullmatch(f["value"]) for f in declared)
        ):
            return {}
        fields["Тип изделия"].add(kind[1].replace("фланц", "фланец"))
    for model in _MODELS.finditer(title):
        fields["Модель"].add(model[1])
        if model[2]:
            fields["Код исполнения"].add(model[2])
    if model := values.get("model"):
        fields["Модель"].add(canonical(model))
    for accuracy in _ACCURACY.finditer(title):
        fields["Класс точности"].add(decimal_text(Decimal(accuracy[1])))
    if kind and (mark := _MARKING.search(title)):
        # Отделяем шкалу и резьбу от суффикса класса точности, не читая диапазон из шапки.
        declared.extend(
            instrument_facts(f"{kind[1]} {mark['model']} {mark['scale']} {mark['thread']}")
        )
        model = re.sub(r"\.\d{2}$", "", mark["model"]).upper()
        if diameter := body_diameter(model):
            fields["Диаметр корпуса"].add(diameter + " мм")
        if mount := re.fullmatch(r"Т(?:МВ?|В)-\d(?:10|11|20|21)([РТ])[А-Я]*", model):
            fields["Расположение штуцера"].add("осевое" if mount[1] == "Т" else "радиальное")
        if mark["length"] and mark["model"].startswith("бт-"):
            fields["Длина погружной части"].add(decimal_text(Decimal(mark["length"]) / 1000) + " м")
        if mark["accuracy"]:
            fields["Класс точности"].add(decimal_text(Decimal(mark["accuracy"])))
    for fact in (*declared, *facts):
        if not isinstance(fact, dict) or fact.get("name") not in _COMPARABLE:
            continue
        if fact.get("usage") == ["search"] or fact.get("unit_issue") or not fact.get("value"):
            continue
        field = fact["name"]
        value = canonical(str(fact["value"])).strip('"″')
        if field == "Класс точности" and re.fullmatch(r"\d+(?:\.\d+)?", value):
            value = decimal_text(Decimal(value))
        unit = normalized(fact.get("unit"))
        fields[field].add((value + " " + unit).strip())
    return fields


def rosma_conflict(
    left: Mapping,
    right: Mapping,
    code: str,
    left_facts: Iterable[dict] = (),
    right_facts: Iterable[dict] = (),
) -> str | None:
    """Уточняет запреты только для заводских артикулов РОСМА, не повышая силу кода из текста."""
    if not any(
        rosma_brand(row.get("brand"))
        and (rosma_code(row.get("article")) or rosma_code(row.get("mpn")))
        for row in (left, right)
    ):
        return None
    key = rosma_code(code)
    if not key:
        return "rosma_model_only"
    for row in (left, right):
        title = canonical(row.get("name", ""))
        own = _own_title(title)
        if own != title and (not _KIND.search(own) or title_codes(title) - title_codes(own)):
            return "rosma_reference"
        if not (
            rosma_brand(row.get("brand"))
            or rosma_brand(row.get("manufacturer"))
            or _BRAND.search(own)
        ):
            return "rosma_unconfirmed_brand"
        if row.get("brand") and not rosma_brand(row["brand"]):
            return "rosma_brand_conflict"
        if row.get("manufacturer") and not rosma_brand(row["manufacturer"]):
            return "rosma_manufacturer_conflict"
        if not any(rosma_code(row.get(k)) == key for k in ("article", "mpn")):
            return "rosma_unconfirmed_code"
        if any(rosma_code(row.get(k)) not in (None, key) for k in ("article", "mpn")):
            return "rosma_article_conflict"
        if title_codes(title) - {key}:
            return "rosma_article_conflict"
    a, b = _properties(left, left_facts), _properties(right, right_facts)
    for field in sorted(a.keys() & b.keys()):
        if a[field] != b[field] or len(a[field]) > 1:
            return f"rosma_conflict:{field}"
    if not (a.keys() & b.keys() & {"Тип изделия", "Модель"}):
        return "rosma_unconfirmed_kind"
    return None
