# app/infrastructure/sources/cnp/retail_marking.py
"""Значения позиций кода CNP. Используем только проверенные схемы текущего раздела."""

import re
from collections.abc import Callable
from decimal import Decimal

from app.application.source_ports import SourceFormatError

# Отпечатки только иллюстраций в расшифровках. Варианты разных редакций проверены
# по отдельности. Строки каталога, даты, цены и координаты в правила не входят.
LEGENDS = {
    "CDM": {"4fb96c514698415d74f97c829a9ec750"},
    "CDMF": {"b5c384dd3491902b6444c921c5b371c0", "3d07fd24937bad1f590e226794ddcfde"},
    "CDM(F)E": {"5f8ad8ebaa2d7fc1ea485db744aed03c"},
    "CHL": {"d1ab78feea505d610ad69c9fa7b8e3a3"},
    "CHLF": {"0d2e0d2fb91af9f8b030b5f70f3eb41a"},
    "CHLF(T)": {"8bd8552231836d93ea5d3aa7e04d2b5e"},
    "CDLK": {"b2412d3dbfe87ef8a9cf9c79986ada9d"},
    "CDLKF": {"b2412d3dbfe87ef8a9cf9c79986ada9d"},
    "TD": {"e340ef027d3d3955ffa512552b9eb8e1", "d6d629075940912d1787df84c005db5b"},
    "TDE": {"ac4fd1251311dbd311e3c0589b5640e8"},
    "NIS": {"4cd12ded4ff746648af4a2bed5cd526e", "f38c81723e1f294c26eead860f25a9e7"},
    "NISF": {"2a3ef740ecf1ba18b3816f438f728544", "808e0e379bfc10feae734926069fef54"},
    "NISO": {"a8a12f8cae4a1fbaf2641be98734a8f2", "f66de6851f983ae047ddf06695258f6e"},
    "NISO нерж.": {"233e02b5e3b952116b50cb5b201f7b87", "f66de6851f983ae047ddf06695258f6e"},
    "NM": {"387b79c2a957ebda79ada65051f38f01"},
    "MS": {"5d2d543e7d2c1225914978b3e2b3d07b"},
    "NES": {"fbb1486275d44511f446ac4d28c3afcb"},
    "NESO": {"86b91a2c6dfaaccf4e6b6c546eae62db"},
    "SMM": {"b62cca63075624102a9ef6af69b15975"},
    "SJ": {"494e2eb4b1a6fb5c72ac12732d9bc29e", "6ec804b9480cdd2f2661f3f3c9e11df8"},
    "SM": {"31ffbf7b8b383c7911760878cee61d0e"},
    "SP": {"71d3f491b425da17fd5bc071c1c13da7"},
    "WQ": {"09132e233b974879d9243f3381042fc7", "a472b9e6b772fa43ef4d5bf5dfa953e7"},
    "WQ-JY": {"ba68462863fea4a5277e0a6c6af6750d"},
    "WQX": {"06cc9b349a329ec9b0247ab8beada1c1"},
    "WQ-W": {"eb132a914490080b91509569be27199d"},
    "WQ-QG": {"edeb8993759fb9039dd1ce1b8c27cdfb"},
    "WQD": {"0b84f1ada41c3130170f23ea27618e45"},
    "WQ-H": {"aec3ec20b0195a69fbabf65f0089703b"},
    "SHP": {"1fb1242838046bbdabd2e10e1256986d"},
    "NPW": {"0be09c427b1794eca10da9ac127295c8"},
    "ZW": {"90d8540fb52baaca6e9b5db1d3d574d9"},
    "ZWL": {"10517492326ff18bc069aa4f5f6e1291"},
}

STEEL = "нержавеющая сталь SS304"
IRON = "чугун HT200"


def _supply(add: Callable, value: str, *, y_first: bool = False) -> None:
    power = Decimal(value.replace(",", "."))
    add("Частота питающей сети", "50", "Гц")
    add("Количество фаз", "3")
    if power <= 3:
        add("Напряжение питания", "3 × 220/380 В " + ("Y/Δ" if y_first else "Δ/Y"))
    elif power >= 4:
        add("Напряжение питания", "3 × 380 В")


def _multistage(add: Callable, family: str, code: str, power: str) -> None:
    if m := re.match(r"(?:CDMF?E?|CHLFT?|CHL|CDLKF?)(\d+(?:\.\d+)?)-(\d+)", code):
        add("Номинальный расход", m[1], "м³/ч")
        factor = 10 if family.startswith(("CHL", "CDLK")) else 1
        if int(m[2]) % factor == 0:
            add("Количество ступеней", str(int(m[2]) // factor), "шт")
    if family == "CDM":
        return
    if family == "CDM(F)E":
        if re.fullmatch(r"CDMF?E[0-9AB-]+FSW[PS][CR]", code):
            add("Частота питающей сети", "50", "Гц")
            add("Количество фаз", "3")
            add("Напряжение питания", "380", "В")
            add("Тип присоединения", "фланцевое")
            add("Материал проточной части", STEEL)
            add("Температура рабочей среды", "-15…+70" if code.endswith("C") else "-15…+120", "°C")
        return
    if family == "CDMF" and re.fullmatch(r"CDMF[0-9AB-]+FSWS[CR]", code):
        _supply(add, power)
        add("Тип присоединения", "фланцевое")
        add("Тип фланца", "круглый")
        add("Материал проточной части", STEEL)
    elif family.startswith("CHL") and (
        match := re.fullmatch(r"CHL(?:FT?)?[\d.-]+L([SD])W[SP]([CR])", code)
    ):
        add("Тип присоединения", "резьбовое")
        add("Частота питающей сети", "50", "Гц")
        if match[1] == "S":
            _supply(add, power)
        add("Температура рабочей среды", "-15…+70" if match[2] == "C" else "-15…+105", "°C")
        add("Материал проточной части", STEEL)
        add("Материал камеры", IRON if family == "CHLF(T)" else STEEL)
    elif family.startswith("CDLK") and (
        match := re.fullmatch(r"CDLKF?(\d+)-[\d/-]+SW[PS][CR]", code)
    ):
        _supply(add, power)
        add("Материал головки", "чугун HT200/QT500" if family == "CDLK" else STEEL)
        add("Материал проточной части", STEEL)
        if int(match[1]) <= 20:
            add("Тип присоединения", "резьбовое")
        elif 32 <= int(match[1]) <= 42:
            add("Тип присоединения", "фланцевое")


def _industrial(add: Callable, family: str, code: str, power: str) -> None:
    if family.startswith(("NIS", "NM", "NES", "SMM")):
        if m := re.match(r"[A-Z]+(\d+)-(\d+)-(\d+)", code):
            add("Диаметр входного отверстия", m[1], "мм")
            add("Диаметр выходного отверстия", m[2], "мм")
            add("Номинальный диаметр рабочего колеса", m[3], "мм")
        elif m := re.match(r"NM(\d+)-(\d+)", code):
            add("Диаметр выходного отверстия", m[1], "мм")
            add("Номинальный диаметр рабочего колеса", m[2], "мм")
        if match := re.search(r"SW([HSFL])(Z)?(?:\*SE)?$", code):
            _supply(add, power, y_first=not family.startswith(("NES", "SMM")))
            material = {"H": IRON, "S": STEEL, "F": STEEL, "L": "нержавеющая сталь SS316"}[match[1]]
            add("Материал рабочего колеса", material)
            if family in ("NISF", "NISO нерж."):
                add(
                    "Материал проточной части" if family.startswith("NISO") else "Материал корпуса",
                    material,
                )
            if match[2]:
                add(
                    "Комплектация основания",
                    "плита-основание" if family.startswith("NISO") else "рама-основание",
                )
            if code.endswith("*SE"):
                add("Материал торцевого уплотнения", "SiC/SiC/EPDM")
    if family in ("TD", "TDE") and (
        m := re.fullmatch(
            r"TDE?(\d+)-([\d.]+)[GQA]*1?(?:\(I\))?/(\d)SW([HS])[CT]([JB])(?:\*SE)?", code
        )
    ):
        _supply(add, power, y_first=True)
        add("Диаметр патрубков", m[1], "мм")
        add("Номинальный напор", m[2], "м")
        add("Количество полюсов", m[3], "шт")
        add("Материал рабочего колеса", IRON if m[4] == "H" else STEEL)
        add("Тип уплотнения", "одинарное торцевое" if m[5] == "J" else "картриджное")
    if family == "MS" and (m := re.fullmatch(r"MS(\d+)/[\d.]+[SD]([SL])C", code)):
        add("Номинальный расход", m[1], "л/мин")
        add("Материал рабочего колеса", STEEL if m[2] == "S" else "нержавеющая сталь SS316")


def _submersible(add: Callable, family: str, code: str) -> None:
    if family == "SJ" and (
        m := re.fullmatch(
            r"SJ(\d+)-(\d+)(?:-[0-9AB]+)*([SD])W([SL])([FP])(4|6|8|10)([SY])([VH])", code
        )
    ):
        add("Номинальный расход", m[1], "м³/ч")
        add("Количество ступеней", m[2], "шт")
        add("Количество фаз", "3" if m[3] == "S" else "1")
        add("Напряжение питания", "380" if m[3] == "S" else "220", "В")
        add("Частота питающей сети", "50", "Гц")
        add("Материал проточной части", STEEL if m[4] == "S" else "нержавеющая сталь SS316")
        add(
            "Материал электродвигателя",
            "нержавеющая сталь и медь" if m[5] == "F" else "нержавеющая сталь и чугун",
        )
        add("Диаметр двигателя", m[6], "дюйм")
        add("Тип охлаждения", "водяное" if m[7] == "S" else "масляное")
        add("Монтаж", "вертикальный" if m[8] == "V" else "горизонтальный")
    if family == "SM" and (m := re.fullmatch(r"SM\((A|B1?|C|F1|G)\)([\d.]+)-(\d+)[SD]", code)):
        add("Номинальный расход", m[2], "м³/ч")
        add("Количество ступеней", m[3], "шт")
        add("Материал патрубков", "латунь" if m[1] in ("A", "B", "C") else "чугун")
        diameter = {"A": "3", "B": "3.5", "B1": "3.5", "C": "4", "F1": "5", "G": "6"}
        add("Диаметр скважины", diameter[m[1]], "дюйм")
    if family == "SP" and (m := re.fullmatch(r"SP-(\d+)M([SQ])HRC(?:\((\d+)\)\*?)?", code)):
        add("Диаметр патрубков подвода/отвода воды", m[1], "дюйм")
        add("Материал рабочего колеса", STEEL if m[2] == "S" else "высокопрочный чугун")
        add("Материал корпуса", "серый чугун")
        add("Материал вала", "хромистая сталь")
        if m[3]:
            add("Частота вращения", m[3], "об/мин")
    if family.startswith("WQ") or family == "SHP":
        if m := re.match(r"(\d+)(?:WQ[DX]?|SHP)([\d.]+)-([\d.]+)-", code):
            add(
                "Диаметр выходного отверстия" if family != "SHP" else "Диаметр выпускного фланца",
                m[1],
                "мм",
            )
            add("Номинальный расход", m[2], "м³/ч")
            add("Номинальный напор", m[3], "м")
        if family == "WQD":
            add("Количество фаз", "1")
        if "+" in code:
            add("Артикул аксессуара", code.split("+", 1)[1])
    if family == "NPW" and (m := re.fullmatch(r"NPW([GB])(\d+)-(\d+)-[\d.]+-\d+([SD])", code)):
        add("Номинальный расход", m[2], "м³/ч")
        add("Номинальный напор", m[3], "м")
        add("Материал бака", "инженерный пластик" if m[1] == "G" else "нержавеющая сталь")
        add("Количество насосов", "1" if m[4] == "S" else "2", "шт")
    if family in ("ZW", "ZWL") and (m := re.match(r"(\d+)ZW(L?)(F?)([\d.]+)-([\d.]+)", code)):
        add("Диаметр входного отверстия", m[1], "мм")
        add("Материал проточной части", STEEL if m[3] else IRON)
        add("Номинальный расход", m[4], "м³/ч")
        add("Номинальный напор", m[5], "м")


def decode(add: Callable, family: str, code: str, power: str, meta: dict) -> None:
    if family not in LEGENDS:
        return
    if not meta.get("legend_checked"):
        raise SourceFormatError("CNP · Схема маркировки не проверена " + family)
    _multistage(add, family, code, power)
    _industrial(add, family, code, power)
    _submersible(add, family, code)
