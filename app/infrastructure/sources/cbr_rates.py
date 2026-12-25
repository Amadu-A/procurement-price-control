# app/infrastructure/sources/cbr_rates.py
"""Официальный курс валют на дату оценки по справочнику ЦБ РФ."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from time import monotonic
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources import http

CODES = ("USD", "EUR")


@dataclass(frozen=True)
class Quote:
    nominal: int
    value: Decimal
    unit: Decimal


@dataclass(frozen=True)
class Bulletin:
    effective: date
    url: str
    quotes: dict[str, Quote]
    xml: bytes

    @property
    def digest(self) -> str:
        return sha256(self.xml).hexdigest()


def parse(body: bytes, day: date, url: str, codes: tuple[str, ...] | None = None) -> Bulletin:
    """Нарушение структуры документа блокирует всё. Ошибка валюты блокирует только её."""
    try:
        table = fromstring(body, forbid_dtd=True)
        effective = datetime.strptime(table.get("Date", ""), "%d.%m.%Y").date()
        if table.tag != "ValCurs" or effective > day:
            raise ValueError
    except (DefusedXmlException, ParseError, LookupError, ValueError) as error:
        raise SourceFormatError("ЦБ РФ не вернул справочник на дату оценки") from error
    quotes = {}
    indexed = {}
    for entry in table.findall("Valute"):
        for node in entry.findall("CharCode"):
            code = (node.text or "").strip()
            if re.fullmatch("[A-Z]{3}", code) and code not in {"RUB", "RUR", "XXX", "XTS"}:
                indexed.setdefault(code, []).append(entry)
    for code, rows in indexed.items():
        if codes is not None and code not in codes:
            continue
        if len(rows) != 1 or any(
            len(rows[0].findall(k)) != 1 for k in ("CharCode", "Nominal", "Value")
        ):
            continue
        nominal = (rows[0].findtext("Nominal") or "").strip()
        value = (rows[0].findtext("Value") or "").strip().replace(",", ".")
        if not re.fullmatch(r"[1-9][0-9]{0,7}", nominal) or not re.fullmatch(
            r"[0-9]{1,12}(?:\.[0-9]{1,12})?", value
        ):
            continue
        raw = Decimal(value)
        if raw > 0:
            quotes[code] = Quote(int(nominal), raw, raw / int(nominal))
    return Bulletin(effective, url, quotes, body)


def fetch(day: date, timeout: int, codes: tuple[str, ...] | None = None) -> Bulletin:
    """Один документ для всех запрошенных валют, без перенаправлений и повторов."""
    url = f"https://www.cbr.ru/scripts/XML_daily.asp?date_req={day:%d/%m/%Y}"
    deadline = monotonic() + 2 * timeout
    try:
        with (
            httpx.Client(
                transport=http.PinnedTransport(), trust_env=False, timeout=timeout
            ) as client,
            client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response,
        ):
            if response.status_code != 200:
                raise SourceAccessError(
                    f"ЦБ РФ вернул HTTP {response.status_code}", response.status_code
                )
            data = bytearray()
            for chunk in http.limited_chunks(response, 512_000):
                if monotonic() > deadline:
                    raise SourceAccessError("Истекло время ожидания курсов ЦБ РФ", temporary=True)
                data.extend(chunk)
    except (httpx.HTTPError, OSError) as error:
        raise SourceAccessError("Не удалось получить справочник ЦБ РФ", temporary=True) from error
    return parse(bytes(data), day, url, codes)
