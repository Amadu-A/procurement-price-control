# app/infrastructure/sources/volgopromstroi.py
"""Фильтры ФС-IX. Границы колонок из шапки действуют и на продолжении без верхней рамки."""

import re

import pdfplumber
from pdfminer.pdfexceptions import PDFException

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.matrix_book import flat
from app.infrastructure.sources.price_formats import file_format, inspect_document

MARK = re.compile(
    r"Фильтр сетчатый ФС-IX\s*\(ФСУ\) (\d+)-1,6-(0,2\(1,0\))-ст\s*фланцевый "
    r"\(((\d+)-16-11-1-В-ст) (ГОСТ 33259-2015)\), сетка ст (12Х18Н10Т)"
)
SERIES = "ФС-IX (ФСУ)"


def geometry(page):
    table = page.find_table()
    if not table or len(table.rows[0].cells) != 8:
        raise SourceFormatError("Нет шести колонок ФС-IX")
    boxes = table.rows[0].cells
    headings = [flat(x) for x in table.extract()[0][2:]]
    variants = []
    for label in headings:
        m = re.fullmatch(r"Цена за ед\.\s*без НДС ст (20|09Г2С|12Х18Н10Т)( с магнитом)?", label)
        if not m:
            raise SourceFormatError("Неизвестный материал или условие цены ФС-IX")
        variants.append((m[1], bool(m[2])))
    if len(set(variants)) != 6:
        raise SourceFormatError("Неоднозначные колонки ФС-IX")
    return boxes, headings, variants


def rows(page, boxes):
    words = page.extract_words()

    def inside(w, i):
        return boxes[i][0] <= (w["x0"] + w["x1"]) / 2 < boxes[i][2]

    anchors = [w for w in words if inside(w, 0) and w["text"].isdigit()]
    if not anchors:
        raise SourceFormatError("Не найдены строки фильтров")
    for anchor in anchors:
        line = [w for w in words if abs(w["top"] - anchor["top"]) < 11]
        title = " ".join(w["text"] for w in line if inside(w, 1))
        if not (mark := MARK.fullmatch(title)) or mark[1] != mark[4]:
            raise SourceFormatError(f"Проверьте Ду и обозначение фланца в строке {anchor['text']}")
        columns = []
        for i in range(2, 8):
            values = [w for w in line if inside(w, i)]
            if len(values) != 1 or not re.fullmatch(r"\d+,\d{2}", values[0]["text"]):
                raise SourceFormatError("Пропуск или сдвиг цены фильтра")
            columns.append(values[0])
        yield int(anchor["text"]), title, mark, columns


class VolgopromstroiParser:
    version = "volgopromstroi-fs-ix-v1"

    def __init__(self, settings):
        self.settings = settings

    def parse_configured(self, path, config, checkpoint):
        if path.stat().st_size > self.settings.upload_max_bytes or file_format(path) != "pdf":
            raise SourceFormatError("Ожидался PDF ФС-IX")
        inspect_document(path, "pdf", self.settings.price_pdf_max_pages)
        out = Positions(self.version, None, checkpoint)
        try:
            with pdfplumber.open(path) as doc:
                boxes, headings, variants = geometry(doc.pages[0])
                footer = doc.pages[-1].extract_text() or ""
                until = unique_date(s for s in footer.splitlines() if "действителен до" in s)
                for page in doc.pages:
                    checkpoint(page.page_number, len(doc.pages))
                    for n, title, mark, prices in rows(page, boxes):
                        dn = mark[1]
                        for i, (steel, magnet) in enumerate(variants, 3):
                            w = prices[i - 3]
                            material = {
                                "20": "сталь 20",
                                "09Г2С": "сталь 09Г2С",
                                "12Х18Н10Т": "нержавеющая сталь 12Х18Н10Т",
                            }[steel]
                            name = (
                                f"Фильтр сетчатый {SERIES} DN{dn} PN16, фланцевый, {material}"
                                + (", с магнитом" if magnet else "")
                            )
                            facts = {
                                "Тип изделия": "Фильтр сетчатый",
                                "Серия": SERIES,
                                "Конструктивное исполнение": "Y-образный",
                                "Условный проход": dn,
                                "Номинальное давление": ("16", "бар"),
                                "Тип присоединения": "фланцевое",
                                "Материал корпуса": material,
                                "Магнитная вставка": "да" if magnet else "нет",
                                "Материал сетки": "нержавеющая сталь " + mark[6],
                                "Исходное обозначение ячейки сетки": mark[2],
                                "Маркировка фланца": mark[3],
                                "Стандарт фланцев": mark[5],
                            }
                            row = out.add(
                                f"Страница {page.page_number}",
                                n,
                                f"{i}:{n}",
                                dict(
                                    name=title, price=w["text"], heading=headings[i - 3], column=i
                                ),
                                name=name,
                                brand="Волгопромстрой",
                                identity=[
                                    SERIES,
                                    dn,
                                    mark[2],
                                    mark[3],
                                    mark[5],
                                    mark[6],
                                    steel,
                                    magnet,
                                ],
                                facts=facts,
                                path=["Фильтры сетчатые", SERIES],
                                price=w["text"],
                                tariff="price_without_vat",
                                vat="excluded",
                                terms=dict(
                                    currency_source="Настройка источника",
                                    valid_until=until.isoformat(),
                                    subject_to_design="в связи с конструкцией" in footer,
                                    price_labels={"price_without_vat": "Базовая цена без НДС"},
                                ),
                                extra=dict(
                                    page=page.page_number,
                                    bbox=[w[k] for k in ("x0", "top", "x1", "bottom")],
                                    body_material=material,
                                    magnet=magnet,
                                    valid_until=until.isoformat(),
                                ),
                                variants=True,
                            )
                            row["values"]["valid_until"] = until
                        if len(out.rows) > self.settings.upload_max_rows:
                            raise SourceFormatError("Превышен лимит строк ФС-IX")
                if len(out.seen) != sum(
                    (p.extract_text() or "").count("Фильтр сетчатый") for p in doc.pages
                ):
                    raise SourceFormatError("Не все строки фильтров сопоставлены")
                return out.result(
                    file_format="pdf", pages=len(doc.pages), valid_until=until.isoformat()
                )
        except (PDFException, ValueError, OSError) as exc:
            raise SourceFormatError("Не распознана таблица ФС-IX") from exc
