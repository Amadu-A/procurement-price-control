# app/domain/xlsx_profile.py
"""Общие правила сравнения заголовков и единиц прайса."""

import re
import unicodedata

RASHWORK_PROFILES = frozenset({"rashwork_comparison", "rashwork_catalog"})
ECON_PROFILE = "econ_pdf"
KRATS_PROFILE = "krats_membrane_tanks"
IMPULS_PROFILE = "impuls_personal_price"
IMP_PUMPS_PROFILE = "imp_pumps"
PUMP_PROFILES = frozenset({"pumpman", "shimge", "kipa_xlsx", "electropompa"})
EFI_PROFILES = frozenset({"efi_balancing", "efi_special", "efi_standard", "efi_personal"})
GAZOVIK_PROFILE = "gazovik_xlsx"
KFLEX_PROFILE = "kflex_xlsx"
KATVUL_PROFILE = "katvul_xlsx"
EKOMERA_PROFILE = "ekomera_xlsx"
GRANDFAR_PROFILE = "grandfar_xlsx"
VECTOR_PROFILE = "vector_boilers_doc"
LD_PRIDE_PROFILE = "ld_pride_xls"
VZLET_ARMATURA_PROFILE = "vzlet_armatura_xlsx"
VZLET_TER_PROFILE = "vzlet_ter"
KPSR_PROFILE = "kpsr_price"
ZENON_SKU = re.compile(r"[0-9]{11}|[0-9]{2}-[0-9]{8}")
EQUIPMENT_PROFILES = frozenset(
    [
        "teplosila_xls",
        "energotehnomash_xlsx",
        "rosma_xls",
        "temper_brass_xlsx",
        "uralprompribor_pdf",
        "volgopromstroi_fs_ix_pdf",
        "xotpipe_xls",
        "newinex_xlsx",
        "veda_xls",
        "elcom_xlsx",
        "lotar_xlsx",
        "zenon_xlsx",
    ]
)

PRICE_FIELDS = frozenset(
    {
        "listed_price",
        "price_with_vat",
        "price_without_vat",
        "retail_price",
        "wholesale_price",
        "purchase_price",
    }
)
TAX_FIELDS = frozenset({"price_with_vat", "price_without_vat"})
TARIFF_FIELDS = PRICE_FIELDS - TAX_FIELDS - {"listed_price"}
KEY_FIELDS = ("item_code", "sku", "ens_number", "jde_number", "article")
CAT_COLUMNS = ("category", "subcategory")


def header_key(value: object) -> str:
    return " ".join(
        re.findall(
            r"[a-zа-я0-9]+",
            unicodedata.normalize(
                "NFKC",
                str(value),
            )
            .casefold()
            .replace("ё", "е"),
        )
    )


_UNITS = {
    "шт": "шт.",
    "штука": "шт.",
    "штуки": "шт.",
    "пог м": "пог. м",
    "погм": "пог. м",
    "компл": "компл.",
    "комплект": "компл.",
    "рул": "рул.",
    "рулон": "рул.",
    "упак": "упак.",
    "упаковка": "упак.",
    "м2": "м²",
    "м 2": "м²",
}


def normalize_unit(value: str) -> str:
    return _UNITS.get(header_key(value), value.strip())
