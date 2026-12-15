# app/infrastructure/sources/upp.py
"""Координатный разбор текстового PDF Уралпромприбора, без OCR и вымышленных артикулов."""

import re

import pdfplumber
from pdfminer.pdfexceptions import PDFException

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources.equipment import Positions, unique_date
from app.infrastructure.sources.pdf_prices import lines_of
from app.infrastructure.sources.price_formats import file_format, inspect_document

BLOCKS = "БКН"
PARTS = "Комплекты монтажных частей"
ITEM = "Тип изделия"
MODEL = "Модель"


def marking(name):
    facts = {"Исходная маркировка": name}
    issue = None
    if m := re.fullmatch(r"(БКН?)(\d)([-\w/]*)(?: \((09Г2С)\))?", name):
        facts.update({ITEM: "Клапанный блок", "Серия": m[1], MODEL: name.partition(" ")[0]})
        if m[1] == "БКН" and m[2] in {"3", "5"}:
            facts["Количество вентилей"] = m[2]
            facts["Назначение"] = "Монтаж датчиков разности давлений"
            if m[2] == "3":
                facts["Наличие уравнительного вентиля"] = "да"
        if name == "БКН3":
            facts.update(
                {
                    "Материал корпуса": "Нержавеющая сталь",
                    "Марка стали": "12Х18Н10Т",
                    "Максимальное рабочее давление": ("40", "МПа"),
                    "Минимальная рабочая температура": ("-60", "°C"),
                    "Максимальная рабочая температура": ("170", "°C"),
                    "Рабочая среда": "Жидкость, пар, газ",
                }
            )
        if m[4]:
            facts.update({"Материал корпуса": "Сталь", "Марка стали": m[4]})
        if m[3]:
            facts["Исполнение"] = m[3].lstrip("-")
        if "NPN" in name:
            issue = "В PDF указано NPN. Вероятная опечатка, тип резьбы требует подтверждения"
    elif m := re.fullmatch(r"(КБ-\d+) \((БКН[\d-]+) с дренажом (М\d+[х×x]\d+,\d+)\)", name):
        facts.update(
            {
                ITEM: "Клапанный блок",
                "Серия": "КБ",
                MODEL: m[1],
                "Базовая модель": m[2],
                "Наличие дренажа": "да",
                "Резьба дренажного присоединения": re.sub("[хx]", "×", m[3]),
            }
        )
    elif m := re.fullmatch(r"КМЧ М(\d+) \((ниппель (.+?)\s*\+\s*гайка (.+?))\)", name):
        facts.update(
            {
                ITEM: "Комплект монтажных частей",
                "Серия": "КМЧ",
                "Обозначение комплекта": "КМЧ М" + m[1],
                "Тип резьбы": "метрическая",
                "Диаметр резьбы": (m[1], "мм"),
                "Состав комплекта": m[2],
                "Материал ниппеля": m[3].replace("ст.20", "Сталь 20"),
            }
        )
        if m[4] == "цинк":
            facts["Обозначение гайки"] = "гайка цинк"
        else:
            facts["Материал гайки"] = m[4].replace("ст.20", "Сталь 20")
    elif m := re.fullmatch(r"Шайба медная (\d+)[х×x](\d+)[х×x](\d+) \(Прокладка ([\d -]+)\)", name):
        facts.update(
            {
                ITEM: "Шайба / уплотнительная прокладка",
                "Материал": "Медь",
                "Обозначение": m[4],
                "Размеры": ("×".join(m.groups()[:3]), "мм"),
            }
        )
    elif name.startswith("Пробка/заглушка "):
        facts.update({ITEM: "Пробка/заглушка", "Обозначение материала": name.split()[-1]})
    elif m := re.fullmatch(r"Переходник (\S+) (\S+)", name):
        facts.update({ITEM: "Переходник", "Обозначение": m[1], "Обозначение материала": m[2]})
    else:
        facts[ITEM] = "Комплектующие"
        issue = "Новая маркировка, проверьте тип изделия"
    if m := re.search(r"(\d+/\d+)NPT\b", name):
        facts.update({"Тип резьбы": "NPT", "Присоединительный размер": (m[1], "дюйм")})
    return facts, issue


def extract(page, out):
    section = None
    for line in lines_of(page.extract_words()):
        words = [w["text"] for w in line]
        text = " ".join(words)
        if "Цена без НДС" in text and BLOCKS in words and words[0].startswith("№"):
            section = BLOCKS
            left = line[0]["x1"]
            right = line[words.index("Цена")]["x0"]
        elif text == PARTS and section:
            section = PARTS
        elif text.startswith("Директор"):
            break
        elif section and words[0].isdigit():
            if line[0]["x0"] > left:
                raise SourceFormatError("Смещена нумерация PDF")
            name = " ".join(w["text"] for w in line[1:] if w["x0"] < right)
            original = " ".join(w["text"] for w in line[1:] if w["x0"] >= right)
            if not name or not re.fullmatch(r"\d+(?: \d{3})*(?:[.,]\d{1,2})?", original):
                raise SourceFormatError(f"{section} №{words[0]}: проверьте колонки PDF")
            facts, issue = marking(name)
            n = int(words[0])
            kit = facts[ITEM] == "Комплект монтажных частей"
            box = [
                min(w["x0"] for w in line),
                min(w["top"] for w in line),
                max(w["x1"] for w in line),
                max(w["bottom"] for w in line),
            ]
            sheet = f"{page.page_number} · {section}"
            row = out.add(
                sheet,
                n,
                "Цена " + str(n),
                dict(number=n, name=name, amount=original),
                name=name,
                brand=None,
                mpn=facts.get(MODEL),
                identity=[name],
                path=[section],
                facts=facts,
                price=original.replace(" ", ""),
                unit="компл" if kit else "шт",
                vat="excluded",
                issue=issue,
                terms={"currency_source": "Условие источника, валюта в PDF не указана"},
                extra=dict(
                    physical_page=page.page_number,
                    bbox=box,
                    source_group_path=[section],
                    marking=name,
                    position=n,
                ),
            )
            row["raw"]["source_terms"]["price_labels"] = {
                "price_without_vat": "Базовая цена без НДС"
            }
            out.stats["blocks" if section == BLOCKS else "kits" if kit else "accessories"] += 1


class UppParser:
    version = "uralprompribor-v1"

    def __init__(self, settings):
        self.settings = settings

    def parse_configured(self, path, config, checkpoint):
        if path.stat().st_size > self.settings.upload_max_bytes or file_format(path) != "pdf":
            raise SourceFormatError("Ожидался PDF Уралпромприбора допустимого размера")
        inspect_document(path, "pdf", self.settings.price_pdf_max_pages)
        try:
            with pdfplumber.open(path) as doc:
                first = doc.pages[0].extract_text() or ""
                day = unique_date(s for s in first.splitlines() if "Прайс-лист с" in s)
                out = Positions(self.version, day, checkpoint)
                for page in doc.pages:
                    checkpoint(page.page_number, len(doc.pages))
                    extract(page, out)
                    if len(out.rows) > self.settings.upload_max_rows:
                        raise SourceFormatError("Слишком много строк PDF")
                if not out.stats["blocks"] or not out.stats["kits"]:
                    raise SourceFormatError("Не найдены оба раздела PDF")
                return out.result(file_format="pdf", pages=len(doc.pages))
        except (PDFException, ValueError, OSError) as exc:
            raise SourceFormatError("Не распознана таблица Уралпромприбора") from exc
