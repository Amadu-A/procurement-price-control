# app/infrastructure/specification_io.py
"""Чтение исходной спецификации и два экспорта из одного сохранённого результата."""

import asyncio
import json
import shutil
from copy import copy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from app.application.supplier_enrichment import product_url
from app.domain.specification_article_codes import source_article
from app.domain.specification_facts import FACTS_VERSION, caption_facts
from app.domain.specification_onec import compact, enrich
from app.domain.specification_online import WEB_OFFERS_LIMIT, first_web_run, schedule, web_completed
from app.domain.specification_review import (
    MANUAL_REFERENCE,
    initial,
    local_menu,
    make_registry,
    merge_document,
    unconfirmed_amount,
)

VARIANTS = "Варианты подбора"
REFERENCE_MARK = 'N("procurement-price-control:reference")=0'
VARIANT_HEADERS = (
    "Строка Excel",
    "Индекс Mapper",
    "Исходная позиция",
    "Найденный товар",
    "Поставщик",
    "Артикул",
    "Источник",
    "Карточка",
    "Цена",
    "Валюта",
    "Единица цены",
    "Партия",
    "Сумма",
    "Соответствие",
    "Подтверждено",
    "Требует проверки",
    "Расхождения",
    "Причина / комментарий",
    "Сопоставление 1С",
    "Основание проверки давления",
    "Модель карточки",
    "SKU поставщика",
)
OUTPUT_COLUMNS = {
    "Z": ("Наименование товара", 64),
    "AA": ("Артикул/MPN", 32),
    "AB": ("Источник цены", 44),
    "AC": ("Ссылка на карточку товара", 56),
    "AD": ("Ед. изм. поставщика", 25),
    "AE": ("Кол-во поставщика", 22),
}
LEGACY_COLUMNS = {"Z": "AB", "AA": "AD", "AB": "AE"}
PACK_MARK = 'N("procurement-price-control:pack")=0'
ESTIMATE_MARK = 'N("procurement-price-control:preliminary")=0'
PENDING_MARK = 'N("procurement-price-control:unconfirmed")=0'
PENDING_HEADER = "Сумма без подтверждения"
SERVICE = "procurement-price-control:export:"
UNCONFIRMED = "Не подтверждено пользователем. В итог не включено"
EXPORT_VERSION = 2
AUTHOR = "Контроль закупочных цен"
MONEY_FORMAT = "#,##0.00##########"
TEMPLATE = Path(__file__).resolve().parents[1] / "resources/specification_v1.xlsx"
FIELDS = {
    "Caption": 3,
    "Units": 4,
    "Quantity": 5,
    "Brand": 13,
    "Article": 14,
    "UserComment1": 17,
    "Pages": 18,
    "Note": 19,
}
MAPPING = (
    "Наименование 1С",
    "Код номенклатуры 1С",
    "GUID номенклатуры 1С",
    "Единица измерения 1С",
    "Статус сопоставления",
    "Индекс позиции Mapper",
)
PRICES = (
    "contract_price",
    "currency",
    "discount_percent",
    "purchase_price",
    "price_date",
    "retail_price",
    "total",
)
HEADERS = (
    "Номенклатура",
    "Ед. изм.",
    "Кол-во",
    "Цена (договорная)",
    "Валюта",
    "% скидки",
    "Цена закупки",
    "Дата цены",
    "Цена (розничная)",
    "Сумма",
    "Бренд",
    "Артикул",
)


def text(value) -> str:
    return str(value) if value is not None else ""


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, data) -> None:
    temporary = path.with_suffix(".part")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, default=str), encoding="utf-8"
    )
    temporary.replace(path)


def source(row: dict) -> dict:
    return row.get("source", row)


def rows(document: dict, maximum: int) -> list[dict]:
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list) or not 0 < len(items) <= maximum:
        raise ValueError(f"items — ожидается от 1 до {maximum} товарных позиций")
    result = []
    for i, item in enumerate(items):
        src = source(item) if isinstance(item, dict) else None
        if (
            not isinstance(src, dict)
            or not isinstance(src.get("Caption"), str)
            or not src["Caption"].strip()
        ):
            raise ValueError(f"Позиция {i + 1}: отсутствует исходная номенклатура Caption")
        for field in FIELDS:
            value = src.get(field)
            limit = {"Note": 20000, "Brand": 4096, "Article": 4096}.get(field, 32000)
            path = f"items[{i}]." + ("source." if "source" in item else "") + field
            if isinstance(value, (list, dict, bool)):
                raise ValueError(f"{path} — ожидается строка, число или null")
            if len(text(value)) > limit:
                raise ValueError(f"{path} — допустимо не более {limit} символов")
        if any(
            item.get(f) is not None and not isinstance(item[f], dict) for f in ("onec", "matching")
        ):
            raise ValueError(f"Позиция {i + 1}: некорректные поля Mapper")
        result.append(
            dict(
                row_id=i,
                name=src["Caption"].strip(),
                unit=text(src.get("Units")).strip(),
                quantity=text(src.get("Quantity")),
                brand=text(src.get("Brand")).strip(),
                article=source_article(src.get("Article")),
                **(
                    {"article_warning": "Приоритет source.Article, внешний Article отличается"}
                    if src is not item
                    and source_article(item.get("Article"))
                    and source_article(item["Article"]) != source_article(src.get("Article"))
                    else {}
                ),
                note=text(src.get("Note")).strip(),
            )
        )
    return result


def legacy_columns(sheet):
    return any(
        sheet[old + "1"].value == OUTPUT_COLUMNS[new][0] for old, new in LEGACY_COLUMNS.items()
    )


def spec_sheet(book):
    found = [s for s in book.worksheets if tuple(c.value for c in s[1][2:14]) == HEADERS]
    if len(found) != 1:
        raise ValueError("Ожидается один лист шаблона Extracting/Mapper с графами C:N")
    sheet = found[0]
    legacy = legacy_columns(sheet)
    for letter, (header, _) in OUTPUT_COLUMNS.items():
        title = sheet[letter + "1"]
        if legacy:
            header = OUTPUT_COLUMNS[LEGACY_COLUMNS[letter]][0] if letter in LEGACY_COLUMNS else None
        if title.value not in (None, header) or (
            title.value is None
            and any(
                sheet.cell(i, title.column).value is not None for i in range(2, sheet.max_row + 1)
            )
        ):
            raise ValueError(f"Столбец {letter} занят другим полем")
    return sheet


def json_scalar(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def inspect_file(
    path: Path, filename: str, maximum: int, byte_limit: int
) -> tuple[dict, list[int]]:
    if path.stat().st_size > byte_limit:
        raise ValueError("Превышен размер спецификации")
    if path.suffix == ".json":
        try:
            doc = read_json(path)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise ValueError("Некорректный JSON спецификации") from exc
        rows(doc, maximum)
        for key in ("review", "pricing_summary"):
            if key in doc:
                raise ValueError(f"{key} — поле зарезервировано сервисом цен")
        for i, item in enumerate(doc["items"]):
            for key in ("pricing", "characteristic_extraction", "web_observations"):
                if key in item:
                    raise ValueError(f"items[{i}].{key} — поле зарезервировано сервисом цен")
        return doc, list(range(2, len(doc["items"]) + 2))
    if path.suffix != ".xlsx":
        raise ValueError("Ожидается файл XLSX или JSON")
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
            if (
                len(entries) > 1024
                or sum(e.file_size for e in entries) > byte_limit * 6
                or any(
                    e.flag_bits & 1 or e.filename.lower().endswith("vbaproject.bin")
                    for e in entries
                )
            ):
                raise ValueError("Книга превышает ограничения формата XLSX")
        # Сначала проверяем размеры на потоковом представлении до создания ячеек.
        probe = load_workbook(path, read_only=True, keep_links=False)
        try:
            if len(probe.worksheets) > 32 or any(
                (s.max_row or 0) > maximum * (5 if s.title == VARIANTS else 1) + 128
                or (s.max_column or 0) > 256
                for s in probe.worksheets
            ):
                raise ValueError("Превышены допустимые размеры листа")
        finally:
            probe.close()
        book = load_workbook(path)
    except (BadZipFile, KeyError, ParseError, InvalidFileException, OSError) as exc:
        raise ValueError("Повреждённая книга XLSX") from exc
    try:
        sheet = spec_sheet(book)
        service = service_columns(sheet)
        previous_export = any(sheet[k + "1"].value is not None for k in OUTPUT_COLUMNS)
        indexes = []
        items = []
        for index in range(2, sheet.max_row + 1):
            if not text(sheet.cell(index, 3).value).strip():
                continue
            item = {f: json_scalar(sheet.cell(index, c).value) for f, c in FIELDS.items()}
            item["original_columns"] = {
                get_column_letter(c): json_scalar(sheet.cell(index, c).value)
                for c in range(1, sheet.max_column + 1)
                if sheet.cell(index, c).value is not None
                and c not in service.values()
                and not (previous_export and (6 <= c <= 12 or 26 <= c <= 31))
            }
            code = sheet.cell(index, 14)
            if (
                type(code.value) in (int, float)
                and int(code.value) == code.value
                and code.number_format
                and set(code.number_format.split(";")[0]) == {"0"}
            ):
                item["Article"] = str(int(code.value)).zfill(len(code.number_format.split(";")[0]))
            if sheet["T1"].value == MAPPING[0]:
                values = [sheet.cell(index, c).value for c in range(20, 26)]
                item.update(
                    onec=dict(zip(("name", "code", "onec_guid", "unit"), values[:4], strict=True))
                    if any(values[:4])
                    else None,
                    matching={"status": values[4]},
                    index=values[5],
                )
            items.append(item)
            indexes.append(index)
        doc = {"file_name": filename, "items": items}
        rows(doc, maximum)
        return doc, indexes
    finally:
        book.close()


class SpecificationDocuments:
    def __init__(self, storage, settings):
        self.storage, self.s = storage, settings

    def folder(self, ident):
        return self.storage.path(f"specifications/{ident}")

    async def prepare(self, ident, filename, body):
        folder = self.folder(ident)
        folder.mkdir(parents=True, exist_ok=False)
        path = folder / ("input" + Path(filename).suffix.lower())
        try:
            await asyncio.to_thread(path.write_bytes, body)
            doc, indices = await asyncio.to_thread(
                inspect_file, path, filename, self.s.spec_max_rows, self.s.spec_max_bytes
            )
            await asyncio.to_thread(
                write_json, folder / "input-rows.json", {"document": doc, "indices": indices}
            )
            return len(indices)
        except BaseException:
            await self.discard(ident)
            raise

    async def discard(self, ident):
        folder = self.folder(ident)
        if folder.is_dir():
            await asyncio.to_thread(shutil.rmtree, folder)

    async def load(self, job):
        data = await asyncio.to_thread(read_json, self.folder(job["id"]) / "input-rows.json")
        doc = data["document"]
        return doc, data["indices"], rows(doc, self.s.spec_max_rows)

    async def checkpoint(self, job):
        path = self.folder(job["id"]) / "checkpoint.json"
        return await asyncio.to_thread(read_json, path) if path.exists() else {}

    async def save_checkpoint(self, job, state):
        await asyncio.to_thread(write_json, self.folder(job["id"]) / "checkpoint.json", state)

    def auto_folder(self, job: dict) -> Path:
        """Отделяет исходный снимок рабочего процесса от утверждённых файлов."""
        return self.folder(job["id"]) / job["progress"]["result_path"]

    async def review_state(self, job: dict) -> dict:
        """Читает единый атомарный указатель ревизии и её ручные решения."""
        path = self.auto_folder(job) / "review.json"
        if path.exists():
            return await asyncio.to_thread(read_json, path)
        state = initial()
        # При восстановлении старого меню не заменяем снимок новым курсом.
        original = path.with_name("result.json")
        if original.exists():
            doc = await asyncio.to_thread(read_json, original)
            if snapshot := doc.get("pricing_summary", {}).get("currency_snapshot"):
                state["currency_snapshot"] = snapshot
        return state

    async def registry(self, job: dict) -> list[dict]:
        """Открывает только компактный список допущенных вариантов, без исходной книги и VLM."""
        folder = self.auto_folder(job)

        def entries():
            path = folder / "choices.json"
            if not path.exists():
                if (folder / "review.json").exists() and read_json(folder / "review.json")[
                    "status"
                ] == "approved":
                    raise FileNotFoundError("Утверждённое задание без сохранённого меню")
                doc = read_json(folder / "result.json")
                saved = read_json(folder.parent / "input-rows.json")
                try:
                    items = doc["items"]
                    if [source(r)["Caption"] for r in items] != [
                        source(r)["Caption"] for r in saved["document"]["items"]
                    ] or any(
                        not all(v.get("technical_key") for v in r["pricing"]["variants"])
                        for r in items
                    ):
                        raise FileNotFoundError("Невозможно проверить исходный подбор")
                    return make_registry(doc, saved["indices"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise FileNotFoundError("Неполная диагностика старого задания") from exc
            rows = read_json(path)
            if all(r.get("menu_version") == 2 for r in rows):
                return rows
            if (folder / "review.json").exists() and read_json(folder / "review.json")[
                "status"
            ] == "approved":
                return rows
            raw = read_json(folder / "result.json")["items"]
            for i, row in enumerate(rows):
                if (
                    i >= len(raw)
                    or row["row_id"] != str(i)
                    or source(raw[i])["Caption"] != row["name"]
                ):
                    raise FileNotFoundError("Не совпадают строки сохранённого расчёта")
                variants = raw[i]["pricing"].get("variants", [])
                trusted = [
                    v for v in variants if not v.get("selectable") and v.get("technical_key")
                ]
                row["choices"] = local_menu(
                    [*row["choices"], *trusted], row["automatic"]["offer_id"]
                )
                if row.get("nearest") and not trusted and len(row["choices"]) < 3:
                    row["legacy_hint"] = "Недостаточно данных для выбора. Повторите расчёт."
            return rows

        return await asyncio.to_thread(entries)

    async def facts_view(self, path: Path) -> dict:
        """В старом результате безопасно восстановить только проверяемые цитаты исходника."""

        def load():
            data = read_json(path)
            if data.pop("facts_version", None) in (3, FACTS_VERSION):
                return data
            for item in data["items"]:
                previous = [] if "pricing" in item else item.get("characteristics", [])
                item.pop("pricing", None)
                if item["status"] != "not_required":
                    item["characteristics"] = caption_facts(item["name"], previous)
                    if item["status"] != "error":
                        item["status"] = "extracted" if item["characteristics"] else "empty"
            return data

        return await asyncio.to_thread(load)

    async def onec_view(self, path=None, *, draft=None):
        """Компактная выгрузка из выбранной версии, без нового задания и пересчёта."""

        def project():
            doc = read_json(path) if draft is None else draft
            if draft is not None or "exact_priced" not in doc["pricing_summary"]:
                enrich(doc)
            return compact(doc)

        return await asyncio.to_thread(project)

    async def save_review(self, job: dict, state: dict) -> None:
        """Публикует изменения одной заменой файла под блокировкой задания."""
        await asyncio.to_thread(write_json, self.auto_folder(job) / "review.json", state)

    async def snapshot(
        self, job: dict, entries: list[dict], state: dict, *, public: bool = False
    ) -> dict:
        """Собирает диагностику при выгрузке, вне пути обычного изменения."""

        def combine() -> dict:
            """Не блокируем цикл API на больших документах."""
            folder = self.auto_folder(job)
            result = merge_document(read_json(folder / "result.json"), entries, state)
            for entry, item in zip(entries, result["items"], strict=True):
                caption = item.get("characteristic_extraction", {}).get("caption")
                if caption and caption.get("facts_version") not in (3, FACTS_VERSION):
                    facts = caption_facts(entry["name"], caption.get("characteristics", []))
                    caption.update(characteristics=facts, facts_version=FACTS_VERSION)
                    if caption["status"] != "error":
                        caption["status"] = "extracted" if facts else "empty"
                if online := state.get("online", {}).get(entry["row_id"]):
                    item["web_observations"] = [
                        read_json(folder / name) for name in online["files"]
                    ]
            result["review"]["export_version"] = EXPORT_VERSION
            return enrich(result) if public else result

        return await asyncio.to_thread(combine)

    @staticmethod
    def original_export(state: dict) -> bool:
        """Совпадает ли автоматическая выгрузка с версией правил приложения."""
        return state.get("export_version") == EXPORT_VERSION

    async def preview(self, job: dict, state: dict, version: str) -> Path:
        """Книга ревизии без повторного поиска. Утверждённая публикация хранится отдельно."""
        folder = self.auto_folder(job)
        target = folder / f"export-v{EXPORT_VERSION}-{version}-{state['revision']}.xlsx"
        if target.is_file():
            return target
        entries = await self.registry(job)
        doc = await self.snapshot(job, entries, state)
        path = self.folder(job["id"]) / ("input" + Path(job["filename"]).suffix.lower())
        await asyncio.to_thread(export, path, doc, [row["excel_row"] for row in entries], target)
        return target

    async def observation(self, job, key, task, report):
        name = f"web-{key}-{task['run']}.json"
        public = dict(
            report,
            choices=[{k: v for k, v in item.items() if k != "_kimi"} for item in report["choices"]],
        )
        await asyncio.to_thread(write_json, self.auto_folder(job) / name, public)
        return name

    async def publish_automatic(self, job: dict, state: dict) -> dict:
        """Храним локальный исходник для правок. Пару файлов открываем одним указателем."""
        entries = await self.registry(job)
        final = dict(state, status="automatic")
        doc = await self.snapshot(job, entries, final)
        publication = Path(job["progress"]["result_path"]) / "automatic"
        await self._write_version(
            job, self.folder(job["id"]) / publication, doc, [row["excel_row"] for row in entries]
        )
        final.update(
            automatic_publication=str(publication),
            automatic_revision=final["revision"],
            automatic_summary=doc["pricing_summary"],
        )
        await self.save_review(job, final)
        return final

    async def results(
        self, job: dict, doc: dict, indices: list[int], *, approved: bool = False
    ) -> bool:
        """Готовит связанные файлы в отдельной папке до публикации ссылки на неё."""
        folder = self.folder(job["id"])
        target = folder / str(job["lease_token"])
        target.mkdir(exist_ok=True)
        build_excel = True
        if not approved:
            entries = await asyncio.to_thread(make_registry, doc, indices)
            await asyncio.to_thread(write_json, target / "choices.json", entries)
            state = initial() | dict(export_version=EXPORT_VERSION)
            if snapshot := doc["pricing_summary"].get("currency_snapshot"):
                state["currency_snapshot"] = snapshot
            opts = job.get("parameters", {})
            if opts.get("web") and opts.get("web_provider") == "kimi":
                state["budget"] = bool(opts.get("budget"))
                schedule(
                    entries,
                    state,
                    opts.get("web_mode", "all"),
                    opts.get("web_region") or self.s.spec_web_region,
                )
            if first_web_run(job, state):
                # Без подходящих строк готов сам локальный расчёт. В остальных случаях
                # промежуточный JSON нужен только для сборки итоговой ревизии.
                build_excel = web_completed(state)
                if build_excel:
                    state.update(automatic_publication=target.name, automatic_revision=0)
            await asyncio.to_thread(write_json, target / "review.json", state)
            await asyncio.to_thread(merge_document, doc, entries, state)
        await self._write_version(job, target, doc, indices, build_excel=build_excel)
        return not approved and state.get("web", {}).get("status") == "running"

    async def _write_version(self, job, target, doc, indices, *, build_excel=True):
        target.mkdir(exist_ok=True)
        path = self.folder(job["id"]) / ("input" + Path(job["filename"]).suffix.lower())
        if all("characteristic_extraction" in item for item in doc["items"]):
            summary = {
                "facts_version": FACTS_VERSION,
                "items": [
                    {
                        "row_id": i,
                        "excel_row": indices[i],
                        "name": source(item)["Caption"],
                        "status": (item["characteristic_extraction"].get("caption") or {}).get(
                            "status", "not_required"
                        ),
                        "characteristics": (
                            item["characteristic_extraction"].get("caption") or {}
                        ).get("characteristics", []),
                    }
                    for i, item in enumerate(doc["items"])
                ],
            }
            await asyncio.to_thread(write_json, target / "characteristics.json", summary)
        doc["review"]["export_version"] = EXPORT_VERSION
        await asyncio.to_thread(enrich, doc)
        await asyncio.to_thread(write_json, target / "result.json", doc)
        if build_excel:
            await asyncio.to_thread(export, path, doc, indices, target / "result.xlsx")


def literal(cell, value):
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def template(doc):
    book = load_workbook(TEMPLATE)
    sheet = book.active
    sheet.insert_cols(16)
    for col in range(18, 15, -1):
        letter = get_column_letter(col + 1)
        dim = copy(sheet.column_dimensions[get_column_letter(col)])
        dim.index = letter
        dim.min = dim.max = col + 1
        sheet.column_dimensions[letter] = dim
    sheet.column_dimensions["P"].width = 30
    for index in range(1, sheet.max_row + 1):
        sheet.cell(index, 16)._style = copy(sheet.cell(index, 17)._style)
    sheet["P1"] = "Источник/Наименование файла"
    mapped = any("onec" in r or "matching" in r for r in doc["items"])
    if mapped:
        for col, (h, width) in enumerate(zip(MAPPING, (63, 28, 38, 24, 26, 26), strict=True), 20):
            sheet.cell(1, col, h)._style = copy(sheet["S1"]._style)
            sheet.column_dimensions[get_column_letter(col)].width = width
    sample = sheet.max_row
    for index, item in enumerate(doc["items"], 2):
        if index > sample:
            for col in range(1, 20):
                sheet.cell(index, col)._style = copy(sheet.cell(sample, col)._style)
            dim = copy(sheet.row_dimensions[sample])
            dim.index = index
            sheet.row_dimensions[index] = dim
        for f, col in FIELDS.items():
            literal(sheet.cell(index, col), source(item).get(f))
        literal(sheet.cell(index, 16), doc.get("file_name"))
        if mapped:
            onec = item.get("onec") or {}
            for c, v in enumerate(
                [
                    *(onec.get(k) for k in ("name", "code", "onec_guid", "unit")),
                    (item.get("matching") or {}).get("status"),
                    item.get("index"),
                ],
                20,
            ):
                cell = sheet.cell(index, c)
                cell._style = copy(sheet.cell(index, 19)._style)
                literal(cell, v)
    if sample > len(doc["items"]) + 1:
        sheet.delete_rows(len(doc["items"]) + 2, sample - len(doc["items"]) - 1)
        for idx in list(sheet.row_dimensions):
            if idx > len(doc["items"]) + 1:
                del sheet.row_dimensions[idx]
    return book


def remove_service_sheet(book, sheet) -> None:
    """Старый экспорт узнаём по структуре, навигации и авторским комментариям на основном листе."""
    if VARIANTS not in book.sheetnames:
        return
    old = book[VARIANTS]
    if tuple(cell.value for cell in old[1]) not in (VARIANT_HEADERS, VARIANT_HEADERS[:20]):
        return
    if old.freeze_panes != "C2" or not old.auto_filter.ref:
        return
    if not any(
        cell.comment and cell.comment.author == AUTHOR and f"«{VARIANTS}»" in cell.comment.text
        for (cell,) in sheet.iter_rows(min_row=2, min_col=9, max_col=9)
    ):
        return
    book.remove(old)


def price_highlights(sheet, packs, preliminary, references=(), pending=(), amount=None):
    # Отдельное правило сохраняет исходные заливки и удаляется при повторной обработке.
    formatting = sheet.conditional_formatting
    for existing in list(formatting):
        rules = formatting[existing]
        other = [
            rule
            for rule in rules
            if rule.formula not in ([PACK_MARK], [ESTIMATE_MARK], [REFERENCE_MARK], [PENDING_MARK])
        ]
        if len(other) != len(rules):
            del formatting[str(existing.sqref)]
            for rule in other:
                formatting.add(str(existing.sqref), rule)
    for rows, first, end, mark, color in (
        (packs, "A", "AE", PACK_MARK, "FFFFF2CC"),
        (preliminary, "I", "I", ESTIMATE_MARK, "FFFFF4C6"),
        (references, "F", "L", REFERENCE_MARK, "FFFFD7B5"),
        (pending, "F", "K", PENDING_MARK, "FFE8EBEE"),
        (pending, "Z", "AE", PENDING_MARK, "FFE8EBEE"),
        (pending, amount, amount, PENDING_MARK, "FFE8EBEE"),
    ):
        if not rows:
            continue
        chunks = []
        start = last = rows[0]
        for idx in rows[1:]:
            if idx != last + 1:
                chunks.append(f"{first}{start}:{end}{last}")
                start = idx
            last = idx
        chunks.append(f"{first}{start}:{end}{last}")
        # Excel читает фон дифференциального стиля из bgColor, в том числе поверх заливки Mapper.
        fill = PatternFill(patternType="solid", fgColor=color, bgColor=color)
        existing_rules = [rule for group in formatting for rule in formatting[group]]
        if any(rule.priority <= 1 for rule in existing_rules):
            for rule in existing_rules:
                rule.priority += 1
        marker = FormulaRule(formula=[mark], fill=fill)
        marker.priority = 1
        formatting.add(" ".join(chunks), marker)


def annotate(cell, note):
    if note:
        cell.comment = Comment(note, AUTHOR)
    elif cell.comment and cell.comment.author == AUTHOR:
        cell.comment = None


def service_columns(sheet) -> dict:
    """Распознаём собственные служебные поля даже у строки без числовой цены."""
    result = {}
    for cell in sheet[1][31:]:
        note = cell.comment
        if note and note.author == AUTHOR and note.text.startswith(SERVICE):
            key = note.text.removeprefix(SERVICE)
            if key in ("amount", "label", "value"):
                result[key] = cell.column
    return result


def estimate_columns(sheet, summary: dict) -> int:
    """Ищем свободные столбцы, не сдвигая формулы, Mapper или пользовательские данные."""
    positions = service_columns(sheet)

    def free(c):
        return all(
            x.value is None and not x.comment and not x.hyperlink
            for (x,) in sheet.iter_rows(min_col=c, max_col=c)
        ) and not any(area.min_col <= c <= area.max_col for area in sheet.merged_cells.ranges)

    if "amount" not in positions:
        positions["amount"] = next((c for c in range(32, 257) if free(c)), None)
    amount = positions["amount"]
    if not amount:
        raise ValueError("Нет свободного столбца для суммы без подтверждения")
    if "label" not in positions or "value" not in positions:
        label = next((c for c in range(amount + 1, 256) if free(c) and free(c + 1)), None)
        if not label:
            raise ValueError("Нет места для блока итогов")
        positions.update(label=label, value=label + 1)
    for role, header, width in (
        ("amount", PENDING_HEADER, 32),
        ("label", "Оценка стоимости", 42),
        ("value", summary["currency"], 22),
    ):
        cell = sheet.cell(1, positions[role])
        cell._style = copy(sheet["S1"]._style)
        literal(cell, header)
        annotate(cell, SERVICE + role)
        sheet.column_dimensions[cell.column_letter].width = width
    for i, (label, key) in enumerate(
        (
            ("В расчёте", "budget_total"),
            ("Без подтверждения", "unconfirmed"),
            ("С учётом неподтверждённых", "including_unconfirmed"),
            ("Без стоимости партии, строк", "unconfirmed_unpriced_count"),
        ),
        2,
    ):
        caption = sheet.cell(i, positions["label"])
        literal(caption, label)
        cell = sheet.cell(i, positions["value"])
        cell.value = Decimal(summary[key])
        cell.number_format = "#,##0.00" if i < 5 else "0"
        for x in (cell, caption):
            x.fill = PatternFill("solid", fgColor="FFE8EBEE" if i != 4 else "FFE1F0E7")
    return amount


def _tariffs(value: dict) -> str:
    lines = []
    for t in value.get("tariff_options") or []:
        rate = (
            f"{t.get('amount')} {t.get('currency') or ''} / {t.get('unit') or 'единица не указана'}"
        )
        lines.append(
            " · ".join(
                dict.fromkeys(
                    str(x)
                    for x in (
                        rate,
                        t.get("label"),
                        t.get("basis"),
                        t.get("restriction"),
                        t.get("variant"),
                        t.get("sku"),
                    )
                    if x
                )
            )
        )
    return "\n".join(lines)[:3500]


def _web_notes(price: dict) -> str:
    """Условия вариантов храним в примечании источника, не меняя сумму и структуру шаблона."""
    notes = []
    for value in (price.get("web_offers") or [])[:WEB_OFFERS_LIMIT]:
        link = product_url(value.get("web_offer_url") or value.get("source_url"))
        if not link:
            continue
        name = " · ".join(filter(None, (value.get("supplier_name"), value.get("product_name"))))
        rate = "Цена не подтверждена"
        money = value.get("currency") or "валюта не указана"
        if value.get("raw_price") is not None:
            rate = f"{value['raw_price']} {money} / {value.get('raw_unit') or 'единица не подтверждена'}"
        if value.get("total"):
            rate += f" · партия {value['total']} {money}"
        else:
            rate += " · в расчёт не включено"
        reasons = [value.get("reason"), *(value.get("warnings") or [])]
        details = " · ".join(dict.fromkeys(filter(None, reasons)))
        notes.append(
            f"{name[:500]}\n{link[:3000]}\n{rate[:400]}\n{_tariffs(value)}\n{details[:2000]}"
        )
    if not notes:
        return ""
    heading = "Интернет-предложения для сверки. Суммы не складываются.\n"
    # Оставляем место вводному тексту. Сокращаем только длинные пояснения после ссылок.
    if sum(map(len, notes)) > 28000:
        room = 28000 // len(notes)
        notes = [part[: room - 1] + "…" if len(part) > room else part for part in notes]
    return heading + "\n\n".join(notes)


def _source_note(summary: str, alternatives: str) -> str:
    """Сохраняем ссылки всех продавцов даже при длинных предупреждениях о цене."""
    if not alternatives:
        return summary
    intro = summary[: 32000 - len(alternatives) - 2]
    return "\n\n".join(filter(None, (intro, alternatives)))


def _preview_price(price: dict, currency: str) -> tuple[dict, Decimal | None, str]:
    """Данные закрытого списка не записываются в исходное решение или задание 1С."""
    v = price["display_offer"]
    amount = unconfirmed_amount(v, currency)
    raw = v.get("raw_price") or v.get("purchase_price")
    raw_unit = v.get("raw_unit") or v.get("supplier_unit")
    original = (
        f"Исходная цена продавца {raw} {v.get('currency') or ''} / {raw_unit or 'единица не указана'}"
        if raw
        else _tariffs(v) or "Цена продавца не подтверждена"
    )
    reasons = [
        v.get("calculation_error"),
        v.get("reason"),
        *(v.get("conflicts") or []),
        *(v.get("differences") or []),
        *(v.get("reasons") or []),
        price.get("reason"),
    ]
    reasons = list(dict.fromkeys(filter(None, reasons)))
    if not reasons:
        reasons = ["Требуется выбор предложения пользователем"]
    note = "\n".join([UNCONFIRMED, *reasons, original, *(v.get("warnings") or [])])
    web = v.get("source_type") == "web" or v.get("web_offer_url")
    return (
        dict(
            v,
            source_url=v.get("web_offer_url") or v.get("source_url"),
            source_description=v.get("source_description") or v.get("supplier_name"),
            product_card_url=None if web else v.get("product_card_url"),
            purchase_price=(v.get("source_unit_price") or v.get("purchase_price"))
            if amount
            else None,
            supplier_quantity=v.get("supplier_quantity") if amount else None,
            supplier_unit=v.get("supplier_unit") or v.get("raw_unit"),
            total=None,
        ),
        amount,
        note,
    )


def export(path: Path, doc: dict, indexes: list[int], target: Path) -> None:
    book = load_workbook(path) if path.suffix == ".xlsx" else template(doc)
    try:
        sheet = spec_sheet(book)
        remove_service_sheet(book, sheet)
        if legacy_columns(sheet):
            for old, new in reversed(LEGACY_COLUMNS.items()):
                shift = sheet[new + "1"].column - sheet[old + "1"].column
                sheet.move_range(f"{old}1:{old}{sheet.max_row}", cols=shift)
                if old in sheet.column_dimensions:
                    sheet.column_dimensions[new].width = sheet.column_dimensions[old].width
        summary = doc.get("pricing_summary", {})
        amount_col = estimate_columns(sheet, summary) if "unconfirmed" in summary else None
        if amount_col:
            for i in range(2, sheet.max_row + 1):
                sheet.cell(i, amount_col).value = None
        # Удалённая номенклатурная строка может ещё содержать результаты предыдущего запуска.
        active_rows = set(indexes)
        for i in range(2, sheet.max_row + 1):
            if i not in active_rows and (
                any(sheet[k + str(i)].value is not None for k in OUTPUT_COLUMNS)
                or (sheet.cell(i, 9).comment and sheet.cell(i, 9).comment.author == AUTHOR)
            ):
                for col in (*range(6, 13), *range(26, 32)):
                    cell = sheet.cell(i, col)
                    cell.hyperlink = None
                    cell.value = None
                    annotate(cell, None)
        for letter, (header, width) in OUTPUT_COLUMNS.items():
            title = sheet[letter + "1"]
            if title.value is None:
                title.value = header
                title._style = copy(sheet["S1"]._style)
                sheet.column_dimensions[letter].width = width
        highlighted, preliminary, references, pending = [], [], [], []
        for i, item in zip(indexes, doc["items"], strict=True):
            price = item["pricing"]
            alternatives = _web_notes(price)
            displayed = price.get("display_offer")
            if displayed and not price.get("unconfirmed"):
                price = price | {
                    key: displayed[key]
                    for key in ("product_name", "product_article", "product_mpn")
                    if displayed.get(key)
                }
            gray = price.get("unconfirmed") and price.get("display_offer")
            if gray:
                price, amount, notice = _preview_price(price, summary["currency"])
                pending.append(i)
                subtotal = sheet.cell(i, amount_col)
                subtotal.value = amount
                subtotal.number_format = "#,##0.00"
            for col, key in enumerate(PRICES, 6):
                cell = sheet.cell(i, col)
                cell.hyperlink = None
                annotate(cell, None)
                value = price.get(key)
                if value is None:
                    cell.value = None
                elif key == "price_date":
                    cell.value = date.fromisoformat(value)
                    cell.number_format = "dd.mm.yyyy"
                elif key == "currency":
                    literal(cell, value)
                elif key == "discount_percent":
                    cell.value = Decimal(value) / 100
                    cell.number_format = (
                        "0%"
                        if Decimal(value) == Decimal(value).to_integral_value()
                        else "0.##########%"
                    )
                else:
                    cell.value = Decimal(value)
                    cell.number_format = "#,##0.00" if key == "total" else MONEY_FORMAT
            name, identifiers, ref, card, label, count = sheet[f"Z{i}:AE{i}"][0]
            for cell in (name, identifiers, ref, card, label, count):
                cell.hyperlink = None
                annotate(cell, None)
            literal(name, price.get("product_name"))
            codes = (price.get("product_article"), price.get("product_mpn"))
            literal(identifiers, " / ".join(code for code in codes if code) or None)
            identifiers.number_format = "@"
            if local := [v for v in price.get("offers", []) if v.get("search_note")]:
                lines = []
                for v in local:
                    status = (
                        "Только для бюджета"
                        if v.get("manual_only") or v.get("pricing_eligibility") == "reference_only"
                        else "Можно принять"
                        if v.get("order_allowed")
                        else "Требуется проверка"
                    )
                    lines.append(
                        " · ".join(
                            filter(
                                None,
                                (v.get("supplier_name"), v["search_note"], status, v.get("reason")),
                            )
                        )
                    )
                annotate(identifiers, "\n".join(lines))
            card_url = product_url(price.get("product_card_url"))
            literal(card, card_url)
            if card_url:
                card.hyperlink = card_url
            url = product_url(price.get("source_url"))
            literal(ref, url or price.get("source_description"))
            if url:
                ref.hyperlink = url
            literal(label, price.get("supplier_unit"))
            qty = price.get("supplier_quantity")
            count.value = Decimal(qty) if qty is not None else None
            count.number_format = (
                "0"
                if count.value is None or count.value == count.value.to_integral_value()
                else "0.########"
            )
            note = price.get("quantity_note")
            if note and not gray:
                highlighted.append(i)
                origin = source(item).get("Units") or ""
                note += f" Фактически {price['actual_quantity']} {origin}. Излишек {price['excess_quantity']} {origin}."
            annotate(
                count, note or (price.get("reason") if price.get("status") == "no_price" else None)
            )
            if price.get("manual_reference"):
                literal(
                    ref, " · ".join(filter(None, [price.get("supplier_name"), MANUAL_REFERENCE]))
                )
            if gray:
                annotate(name, notice)
                annotate(sheet.cell(i, 9), notice)
                annotate(
                    ref,
                    _source_note(
                        "\n".join(filter(None, [price.get("supplier_name"), notice, note]))[:32000],
                        alternatives,
                    ),
                )
                continue
            if price.get("purchase_price") is None:
                if alternatives:
                    annotate(ref, alternatives)
                annotate(
                    sheet.cell(i, 9),
                    " ".join(
                        filter(
                            None,
                            [
                                MANUAL_REFERENCE if price.get("manual_reference") else None,
                                price.get("supplier_name"),
                                price.get("reason"),
                                *price.get("mapper_conflicts", []),
                            ],
                        )
                    ),
                )
                annotate(sheet.cell(i, 11), None)
                continue
            tax_labels = {
                "with_vat": "с НДС",
                "without_vat": "без НДС",
                "no_vat": "поставщик не начисляет НДС",
                "unknown": "НДС не подтверждён",
            }
            details = [
                f"{price['supplier_name']} · {price.get('price_date') or 'дата прайса не указана'}",
                "Налоговая база — " + tax_labels[price["vat_basis"]] + ".",
            ]
            if price.get("vat_rate") is not None:
                details.append(f"Ставка НДС {price['vat_rate']}%.")
            if price["is_estimated"]:
                details.append("Ориентировочная цена.")
            details.extend(price.get("warnings", []))
            if price.get("status") == "reference":
                references.append(i)
            if price.get("match_status") == "preliminary":
                preliminary.append(i)
            if note:
                details.append(note)
            annotate(ref, _source_note(" ".join(details), alternatives))
            annotate(sheet.cell(i, 9), " ".join(details))
            retail_tax = price.get("retail_vat_basis")
            annotate(
                sheet.cell(i, 11),
                "Розничная цена, " + tax_labels[retail_tax] + "." if retail_tax else None,
            )
        price_highlights(
            sheet,
            highlighted,
            preliminary,
            references,
            pending,
            get_column_letter(amount_col) if amount_col else None,
        )
        temp = target.with_name(uuid4().hex + ".part")
        try:
            book.save(temp)
            if not (target.name.startswith("export-v") and target.exists()):
                temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    finally:
        book.close()
