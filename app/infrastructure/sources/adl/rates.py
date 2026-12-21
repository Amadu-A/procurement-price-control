# app/infrastructure/sources/adl/rates.py
"""Официальный курс евро на дату оценки по справочнику ЦБ РФ."""

import re
from datetime import date, datetime
from decimal import Decimal
from time import monotonic
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.application.source_ports import SourceAccessError, SourceFormatError
from app.infrastructure.sources import http


def _eur(body: bytes, day: date) -> tuple[Decimal, date]:
    """XML_daily отдаёт курс на предыдущую действующую дату в выходные и праздники."""
    try:
        table = fromstring(body, forbid_dtd=True)
        effective = datetime.strptime(table.get("Date", ""), "%d.%m.%Y").date()
        if table.tag != "ValCurs" or effective > day:
            raise ValueError
        (euro,) = [v for v in table.findall("Valute") if v.findtext("CharCode") == "EUR"]
        nominal = (euro.findtext("Nominal") or "").strip()
        value = (euro.findtext("Value") or "").strip().replace(",", ".")
        if not re.fullmatch(r"[1-9]\d{0,7}", nominal) or not re.fullmatch(
            r"\d{1,12}(?:\.\d{1,12})?", value
        ):
            raise ValueError
        rate = Decimal(value) / Decimal(nominal)
        if rate <= 0:
            raise ValueError
    except (DefusedXmlException, ParseError, LookupError, ValueError) as error:
        raise SourceFormatError("ЦБ РФ не вернул однозначный курс EUR на дату оценки") from error
    return rate, effective


def fetch_eur(day: date, timeout: int) -> tuple[Decimal, date, str]:
    """Запрос отдельного задания. Данные и дату курса сохраняет вызывающий код."""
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
                    raise SourceAccessError(
                        "Истекло время ожидания курса EUR ЦБ РФ", temporary=True
                    )
                data.extend(chunk)
    except httpx.HTTPError as error:
        raise SourceAccessError("Не удалось получить курс EUR ЦБ РФ", temporary=True) from error
    value, effective = _eur(bytes(data), day)
    return value, effective, url
