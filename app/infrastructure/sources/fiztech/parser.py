# app/infrastructure/sources/fiztech/parser.py
"""Проверка издания и публикация различимых исполнений ФИЗТЕХ."""

import json
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

import pdfplumber

from app.application.source_ports import SourceFormatError, SourcePriceList
from app.domain.catalog import fingerprint
from app.domain.characteristics import dictionary
from app.infrastructure.sources.fiztech import equipment, gauges, spares, thermometers
from app.infrastructure.sources.fiztech.common import clean
from app.infrastructure.sources.price_formats import PDF_LOCK, file_format, inspect_document
from app.infrastructure.storage import digest

VERSION = "fiztech-pdf-v1"
PARSERS = {
    "fiztech-gauges": ("прайс-лист манометры", gauges.parse),
    "fiztech-thermometers": ("прайс-лист термометры", thermometers.parse),
    "fiztech-equipment": ("прайс-лист дополнительное оборудование", equipment.parse),
    "fiztech-spares": ("каталог запасных частей", spares.parse),
}
MONTHS = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()


def edition(page) -> str:
    """Убираем закрытый белой плашкой текст, сверяя глифы с растром обложки."""
    lines = defaultdict(list)
    for char in page.chars:
        lines[round(char["bottom"], 1), round(char["size"], 1)].append(char)
    if max(page.width, page.height) > 2500:
        raise SourceFormatError("Недопустимый размер обложки")
    with PDF_LOCK:
        image = page.to_image(resolution=144).original.convert("L")
    found = set()
    for line in lines.values():
        letters = sorted(line, key=lambda c: c["x0"])
        text = "".join(c["text"] for c in letters).lower()
        match = re.search(r"редакция\s*[–—:-]?\s*([а-я]+)\s+(20\d{2})", text)
        if not match or match[1] not in MONTHS:
            continue
        visible = []
        for char in letters[match.start(1) : match.end()]:
            if char["text"].strip():
                box = tuple(round(char[k] * 2) for k in ("x0", "top", "x1", "bottom"))
                low, high = image.crop(box).getextrema()
                visible.append(high - low > 75)
        if visible and sum(visible) >= 0.9 * len(visible):
            found.add(f"{match[2]}-{MONTHS.index(match[1]) + 1:02}")
    if len(found) != 1:
        raise SourceFormatError("Не подтверждена видимая редакция PDF на обложке", 200)
    return found.pop()


def identify(path: Path, settings) -> tuple[str, str]:
    try:
        if file_format(path) != "pdf":
            raise SourceFormatError("Ожидался файл PDF", 200)
        inspect_document(path, "pdf", settings.price_pdf_max_pages)
        with pdfplumber.open(path) as doc:
            title = clean(doc.pages[0].extract_text()).lower()
            for code, (family, _) in PARSERS.items():
                if title.startswith(family + " ") and "fiztech.ru" in title and len(doc.pages) > 2:
                    return code, edition(doc.pages[-1])
            raise SourceFormatError("Титул PDF не соответствует прайсам ФИЗТЕХ", 200)
    except SourceFormatError:
        raise
    except Exception as error:
        raise SourceFormatError("Не удалось прочитать обложки ФИЗТЕХ", 200) from error


def inspect_pdf(path: Path, code: str, settings) -> str:
    family, month = identify(path, settings)
    if family != code:
        raise SourceFormatError(f"Титул PDF соответствует другой серии ({family})", 200)
    return month


def _audit(page, items: list[dict]) -> dict:
    text = clean(page.extract_text())
    audit = getattr(page, "fiztech_audit", {})
    # Считаем текстовые заголовки независимо от распознавания векторной сетки.
    headers = len(re.findall(r"\bцена\s+без\b", text, re.I))
    if len(re.findall(r"\bцена\b", text, re.I)) > headers + len(
        re.findall(r"\bваша\b|цена\s+(?:деления|по запросу)", text, re.I)
    ):
        raise ValueError("неизвестная шапка цен")
    cells = {tuple(item["bbox"]) for item in items}
    if (
        headers != audit.get("tables", 0)
        or audit.get("unparsed")
        or len(cells) != audit.get("numeric", 0) + audit.get("requests", 0)
        or bool(headers) != bool(items)
    ):
        raise ValueError(f"не подтверждено покрытие таблиц ({headers}) и цен ({len(cells)})")
    result = dict(audit, page=page.page_number, headers=headers, items=len(items))
    if not items:
        result["reason"] = "Нет товарных цен · " + (text[:70] or "иллюстрации")
    else:
        blocks = defaultdict(Counter)
        for item in items:
            blocks[item["block"]][item["status"]] += 1
        result["variants"] = dict(blocks)
        result["warnings"] = sorted({i["warning"] for i in items if i.get("warning")})
        result.update(Counter(item["status"] for item in items))
    return result


def _facts(features: dict) -> list:
    facts = []
    for name, value in features.items():
        if value is not None and value != "":
            fact, issue = dictionary().fact(name, str(value))
            facts.append(dict(name=name, value=str(value), unit=None) if issue else fact)
    return facts


def _offer(
    key: str, items: list, number: int, origin: dict, issues: list, confirmations: dict
) -> dict:
    first = items[0]
    features = dict(first["features"])
    compatible = sorted(
        {i["features"]["Совместимость"] for i in items if i["features"].get("Совместимость")}
    )
    if compatible:
        features["Совместимость"] = " / ".join(compatible)
    terms = {
        "retail_only": True,
        "fiztech": True,
        "price_labels": {"price_without_vat": "Розничная цена без НДС"},
    }
    if first.get("thermo"):
        terms["thermo"] = first["thermo"]
    conflict = len({Decimal(item["price"]) if item["price"] else None for item in items}) != 1
    approval = confirmations.get(first["name"]) if conflict else None
    if approval and any(
        Decimal(i["price"]) == Decimal(approval["selected_rub"]) for i in items if i["price"]
    ):
        conflict = False
        terms["confirmation"] = dict(
            **approval,
            name=first["name"],
            cells=[{"page": i["page"], "rub": i["price"], "bbox": i["bbox"]} for i in items],
        )
    reason = (
        "Разные цены одной детали"
        if conflict
        else next(
            (i.get("warning") or "Требуется проверка" for i in items if i.get("review")), None
        )
    )
    if reason:
        issues.append(
            dict(
                row=number,
                name=first["name"],
                reason=reason,
                cells=[(i["page"], i["price"]) for i in items],
            )
        )
        terms.update(price_status_label="На проверке · " + reason, unconfirmed_price=True)
    price = None if reason else terms.get("confirmation", {}).get("selected_rub", first["price"])
    values = dict(
        name=first["name"],
        model=first["model"],
        brand="ФИЗТЕХ",
        configuration_key="fiztech:" + fingerprint(first["identity"]),
        unit="шт.",
        price_unit="шт.",
        price_quantity=1,
        vat_mode="excluded",
        retail_price=price,
        price_without_vat=price,
        currency="RUB",
        discount_included=False,
        price_flags={"retail_price": "invalid" if reason else "numeric" if price else "on_request"},
        category_path=["ФИЗТЕХ", first["block"]],
        info_url=origin["publication_url"],
    )
    return dict(
        source_key=key,
        primary=True,
        row=number,
        sheet=origin["series"],
        values=values,
        pricing=dict(purchase_price_field="retail_price", vat_mode="excluded", currency="RUB"),
        raw=dict(
            unit="шт.",
            pdf_pages=sorted({i["page"] for i in items}),
            **origin,
            name=first["name"],
            param=_facts(features),
            source_terms=terms,
            sources=items,
            issue=reason,
        ),
    )


def parse_pdf(path: Path, source: dict, checkpoint, settings) -> SourcePriceList:
    """Сначала проверяем всю серию. Одна цена может относиться к группе моделей."""
    code = source["code"]
    month = inspect_pdf(path, code, settings)
    origin = dict(
        series=code,
        publication_url=source.get("url"),
        document_url=source.get("document_url"),
        sha256=source.get("document_sha256") or digest(path),
        filename=source.get("filename"),
        edition=month,
        parser=VERSION,
    )
    coverage = []
    groups = defaultdict(list)
    totals = Counter()
    with pdfplumber.open(path) as doc:
        for page in doc.pages:
            checkpoint(page.page_number, len(doc.pages))
            try:
                items = PARSERS[code][1](page)
                result = _audit(page, items)
                coverage.append(result)
                for key in (
                    "tables",
                    "numeric",
                    "requests",
                    "missing",
                    "dashes",
                    "unparsed",
                    "direct",
                    "calculated",
                    "items",
                ):
                    totals[key] += result.get(key, 0)
                for item in items:
                    item["page"] = page.page_number
                    key = "fiztech-" + fingerprint([code, item["identity"]])
                    groups[key].append(item)
                if totals["items"] > settings.upload_max_rows:
                    raise ValueError("превышено ограничение на число исполнений")
            except Exception as error:
                raise SourceFormatError(
                    f"{code}, стр. {page.page_number} · {str(error)[:350]}"
                ) from error
    if not groups or not totals["numeric"]:
        raise SourceFormatError("В серии ФИЗТЕХ нет подтверждённых цен")
    issues = []
    confirmations = json.loads(
        Path(__file__).with_name("confirmed.json").read_text(encoding="utf-8")
    ).get(origin["sha256"], {})
    rows = [
        _offer(key, groups[key], i, origin, issues, confirmations)
        for i, key in enumerate(sorted(groups), 1)
    ]
    count = sum(r["values"]["retail_price"] is not None for r in rows)
    counts = dict(
        totals,
        product_rows=len(rows),
        unique_items=len(rows),
        priced_rows=count,
        retail_prices=count,
        repeats=totals["items"] - len(rows),
        review=len(issues),
        issues=issues,
        confirmations=[c for r in rows if (c := r["raw"]["source_terms"].get("confirmation"))],
        file_format="pdf",
        currency="RUB",
        edition=month,
        pages=len(coverage),
        coverage=coverage,
        categories=len({r["values"]["category_path"][-1] for r in rows}),
    )
    return SourcePriceList(None, rows, [], counts, issues, VERSION)
