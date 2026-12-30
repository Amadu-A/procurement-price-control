# tests/kipa_books.py
"""Синтетические книги одной серии и полного комплекта КИПА."""

from io import BytesIO

from openpyxl import Workbook

TABS = {"CNK": "ЦНК", "MNV": "МНВ", "INK": "ИНК", "INL": "ИНЛ"}


def kipa_workbook(part: str | None = None, *, price: int = 100) -> Workbook:
    book = Workbook()
    book.remove(book.active)
    for code in (part,) if part else TABS:
        sheet = book.create_sheet(TABS[code])
        sheet["A2"] = "МНВ(Н)" if code == "MNV" else sheet.title
        sheet.merge_cells("A2:B2")
        sheet["C2"] = {
            "CNK": "ТРЕХСКОРОСТНЫЕ ЦИРКУЛЯЦИОННЫЕ НАСОСЫ С МОКРЫМ РОТОРОМ",
            "MNV": "ВЕРТИКАЛЬНЫЕ МНОГОСТУПЕНЧАТЫЕ ЦЕНТРОБЕЖНЫЕ НАСОСЫ",
        }.get(code, "ЛИНЕЙНЫЕ ЦИРКУЛЯЦИОННЫЕ НАСОСЫ")
        sheet.merge_cells("C2:H2" if code == "CNK" else "C2:I2")
        headers = [None, "Модель", "DN", "Напряжение питания", "Мощность"]
        units = [None, None, "мм", None]
        if code == "CNK":
            headers += ["Максимальная производ-ть", "Максимальный\nнапор"]
            units += ["Вт", "м³/ч", "м"]
            rows = [["ЦНК2-1", " DN25", "1х220В / 50Гц", "80/90/100", "2/3/4", "3/4/5"]]
        else:
            headers += ["Номинальная производ-ть", "Номинальный напор"]
            units += ["кВт", "м³/ч", "м"]
            if code == "MNV":
                headers.append("Материал проточной части")
                units.append(None)
                rows = [
                    ["МНВ2-10", "DN25", "380В / 50Гц", 0.37, 2, 5.5, "чугун"],
                    ["МНВН2-10", "DN25", "380В / 50Гц", 0.37, 2, 5.5, "нерж. сталь"],
                ]
            else:
                headers.append("Номинальная частота вращения")
                units.append("об/мин")
                model = "ИНК2-8/2" if code == "INK" else "ИНЛ2-5/2"
                rows = [[model, "DN40", "380В / 50Гц", 1.1, 10, 5, "2900 об/мин"]]
        sheet.append([*headers, "Цена"])
        sheet.append([])
        sheet.append([*units, "USD с НДС"])
        for column, unit in enumerate([*units[1:], "USD с НДС"], 2):
            sheet.merge_cells(
                start_row=3, start_column=column, end_row=4 if unit else 5, end_column=column
            )
        for row in rows:
            sheet.append([None, *row, price])
    return book


def kipa_book(part: str | None = None, *, price: int = 100) -> bytes:
    data = BytesIO()
    book = kipa_workbook(part, price=price)
    book.save(data)
    book.close()
    return data.getvalue()
