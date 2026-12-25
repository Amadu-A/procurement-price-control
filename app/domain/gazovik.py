# app/domain/gazovik.py
"""Название из собственной полосы и проверка условия листа MADAS."""

import re

_PAYMENT = re.compile(
    r"(?:Все )?цены указаны в евро с НДС[. ]+оплата в рублях по курсу ЦБ(?: РФ)? на момент оплаты\.?",
    re.I,
)


def title(group: str | None, name: str) -> str:
    heading = " ".join((group or "").split())
    if not heading or re.match(r"^(?:цена с НДС|наименование)\b", heading, re.I):
        return name
    if re.search(
        r"(?<!\w)" + re.escape(heading.casefold()) + r"(?!\w)", " ".join(name.split()).casefold()
    ):
        return name
    return f"{heading} {name}"


def payment(note: str | None) -> bool:
    return bool(_PAYMENT.fullmatch(" ".join((note or "").split())))


def confirmed(fields: dict, terms: dict) -> bool:
    return bool(
        fields.get("profile") == "gazovik"
        and fields.get("sheet", "").startswith("MADAS_")
        and fields.get("payment_cell")
        and fields.get("rule") == "CBR_EUR_PAYMENT"
        and payment(terms.get("payment_note"))
    )
