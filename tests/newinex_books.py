# tests/newinex_books.py
"""Небольшой синтетический прайс с разными шапками и переходами групп NEWINEX."""

from io import BytesIO

from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet


def _head(book: Workbook, sheet: str, heading: str, *fields: str) -> Worksheet:
    page = book.create_sheet(sheet)
    row = 2 if sheet.endswith("дроссели") or not heading else 3
    if heading:
        page.cell(row - 1, 1, heading)
    for i, caption in enumerate(("Заказной код", *fields), 1):
        page.cell(row, i, caption)
        page.merge_cells(start_row=row, end_row=row + 1, start_column=i, end_column=i)
    page.append([])
    return page


def _starters(book: Workbook) -> None:
    for suffix in ("-M", "-A", "", "-K"):
        size = ["Размер мм", "Вес кг."]
        if suffix == "-M":
            size = ["Габаритные размеры (АхВхНхН1)", "Монтажные размеры (WxH)", "Вес,кг"]
        elif suffix == "-A":
            size = ["Размер", "Вес"]
        page = _head(
            book,
            f"УПП SRM-B-XX{suffix}",
            f"УПП SRM-B{suffix} со встроенным  байпасом",
            "Мощность двигателя, кВт",
            *size,
            "Прайс",
            "ОЕМ",
        )
        if suffix == "-M":
            page.append(["SRM-B-15-M", 15, "185×210×348×325", "140×305", 5.5, 8080, 6200])
            page.append(["SRM-B-115-M", 110, "201×208×509×435", "167×473", 6, 8100, 6030])
        elif suffix:
            page.append([f"SRM-B-5,5{suffix}", 5.5, "  206х88х115 алюминий", 2, 1400, 950])
            page.append([f"SRM-B-7,5{suffix}", 7.5, "210,5х390х215", 2, 1580, 1240])
        else:
            page.append(["SRM-B-0,75", 0.75, " 175х95х92 Пластик", 1, 12343, 9257.25])
            page.append(["SRM-B-18,5", 18, "200х123х111 Пластик", 2, 7100, 5123])
            page.append(["SRM-B-37", 37, "280х125х170", 3, 9000, 6877])
            page["F5"].number_format = "0"


def _converter(book: Workbook, suffix: str) -> None:
    page = book.create_sheet("ПЧ DST-XX-" + suffix)
    sealed = suffix == "KS-IP65"
    page["A2"] = None if sealed else "Преобразователи частоты  DST-" + suffix
    page.append(
        [
            "код заказной ",
            "Номинальный входной ток",
            "Номинальный выходной ток",
            "Мощность двигателя",
            "размер",
            None,
            None,
            "вес кг",
            "РРЦ" if sealed else "Прайс",
            "OEM" if sealed else "ОЕМ",
        ]
    )
    page.append([None, "（A）", "（A）", "（kW）", "H (mm)", "W(mm)", "D"])
    for ref in ("E3:G3", "H3:H4", "I3:I4", "J3:J4", "A5:J5"):
        page.merge_cells(ref)
    page["A5"] = "1 ФАЗА 220В" if suffix == "KM" else "3 ФАЗЫ 380В"
    if suffix == "KM":
        page.append(["DST-0,75-KM-1", 8.2, 4, 0.75, 141, 81, 115, 1.1, 4500, 4050])
        page.append(["3 ФАЗЫ 380В"])
        page.merge_cells("A7:J7")
        page.append(["DST-18-KM", 38.5, "37/45", "18,5/22", 310, 208, 225, None, 7100, 6510])
        return
    power = "1.5" if sealed else "1,5"
    page.append(
        [
            f"DST-{power}-{suffix}",
            "5.0/5.8",
            "3.8/5.1",
            "1.5/2.2",
            272,
            110,
            150,
            2,
            24107.5926,
            18080.69445,
        ]
    )
    for r in (3, 4):
        page.append([f"DST-{r}-{suffix}", 7, 5, r, None, None, None, None, 6350, 4600])
    for col in "EFGH":
        page.merge_cells(f"{col}6:{col}8")


def _accessories(book: Workbook) -> None:
    page = _head(book, "Панели управления", "", "РРЦ", "OEM")
    page.append(["CP-DST-ХХ-К", 875, 776])
    page.append(["CP-SRM-B-XX-K", 1555, 1200])
    prices = ["Размер мм", "Вес кг.", "Прайс", "ОЕМ"]
    page = _head(
        book,
        "ЭМС фильтры",
        "ЭМС-фильтр",
        "Статус",
        "Сила тока, А",
        "Мощность двигателя, Вт",
        *prices,
    )
    page.append(["Входные ЕМС фильтры"])
    page.merge_cells("A5:H5")
    page.append(["  NFI-0005-0,4S  5 A ", "на складе", 5, "0.75-2.2", "141*90*55", 1, 625, 510])
    for code in (420, 450):
        page.append(
            [f"NFI-{code:04}-0,4S {code}A", "под заказ", 420, 220, "391*253*111", 12, 7310, 6450]
        )
    page = _head(
        book,
        "Резисторы",
        "Тормозной резистр RXLG ( аллюминий )",
        "Статус",
        "Мощность двигателя, Вт",
        *prices,
    )
    page.append(["RXLG-60", "под заказ", 60, "110*37*19", 0.1, 610, 485])
    page.append(["RXLG-200-320R-H- 200 Вт 320 Ом", "на складе", 200, "213*41*24", 1, 825, 546])
    for ohm in (75, 90):
        page.append(
            [f"RXLG-500-{ohm}R-H-J 500 Вт {ohm} Ом", "на складе", 500, "338*63*29", 1.2, 1460, 1170]
        )
    page.append(["RXLG-1200-35R-H-М 1200 Вт 35 Ом", "под заказ", 1200, None, None, 5800, 5000])
    for title, header, code, inductance in (
        ("Входные дроссели", "Входной ( сетевой ) дроссель", "ACL-0020-0M70-0,4SL", 0.7),
        ("Выходные дроссели", "Выходной ( моторный ) дроссель", "OCL-0020-0M35-0,4SL", 0.35),
    ):
        page = _head(
            book, title, header, "Сила тока, А", "Мощность ПЧ, Вт", "Индуктивность, мГн", *prices
        )
        page.append([code, 20, 7.5, inductance, "150*140*120", 3, 7100, 6110])
    for amperes, value in ((80, 87), (90, 78)):
        page.append(
            [
                f"OCL-{amperes:04}-{value:03}U-0,4SL",
                amperes,
                45,
                value / 1000,
                "180*130*120",
                4,
                9300,
                7700,
            ]
        )


def workbook() -> Workbook:
    book = Workbook()
    book.remove(book.active)
    _starters(book)
    for suffix in ("K", "KS", "KS-IP65", "KM"):
        _converter(book, suffix)
    _accessories(book)
    page = book.create_sheet("Таблица по подбору резисторов")
    page.append(["Таблица подбора тормозных резисторов для преобразователей частоты"])
    page.append(["RXLG-60", "60 Вт", "999 Ом"])
    return book


def dump(book: Workbook) -> bytes:
    out = BytesIO()
    book.save(out)
    return out.getvalue()
