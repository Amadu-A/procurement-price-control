# tests/test_lotar_zenon.py
"""Контрольные координаты, статусы и условия двух трёхколоночных прайсов."""

from datetime import date
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

import pytest
from openpyxl import Workbook

from app.application.import_profile import import_hashes
from app.application.source_ports import SourceFormatError
from app.infrastructure.database.imports import price_record
from app.infrastructure.database.source_conflicts import read_incoming
from app.infrastructure.sources.coded_xlsx import LotarParser, ZenonParser
from tests.test_specification_commercial import line, priced, rule, seller

TITLE = 'Американка нержавеющая нр/нр, 1/2" (PTFE), AISI304 (CF8), LTR-AD15/4'
FIRST = ("LTR-AD15/4", TITLE, 230)
SECOND = (
    "LTR-AD15/6",
    TITLE.replace("304", "316").replace("CF8", "CF8M").replace("/4", "/6"),
    None,
)
PANEL = ("00000080520", "Панель GROSSBOND, лист 1,22 × 50 м", 16879)


def book(lotar, rows, *, bad=False):
    wb = Workbook()
    sheet = wb.active
    if lotar:
        sheet.title = "Лист_1"
        sheet.append(["Наименование", "ТОП ПРАЙС ВЗЛЕТ-МСК", "Артикул"])
        for code, name, value in rows:
            sheet.append([name, value, code])
    else:
        sheet.title = "Sheet1"
        sheet["B1"] = "Адрес филиала: Москва"
        sheet["A3"] = "Москва - Лосиный остров"
        sheet["A4"] = "Дата: 08.12.2026"
        sheet["B4"] = "Телефоны: 111"
        sheet.append(["Артикул", "Номенклатура", "Цена, розница(руб)"])
        for row in rows:
            sheet.append(row)
    if bad:
        sheet["B1" if lotar else "C5"] = "Старая цена"
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


def parse(settings, tmp_path, lotar, rows, *, bad=False, filename="новая_091226.xlsx", buyer=None):
    path = tmp_path / "file.xlsx"
    path.write_bytes(book(lotar, rows, bad=bad))
    parser = LotarParser if lotar else ZenonParser
    return parser(settings).parse_configured(
        path, dict(original_filename=filename, recipient_organization_guid=buyer), lambda *_: None
    )


def commercial(item):
    return seller(
        **price_record(item["values"], "price_list"),
        source_terms=item["raw"]["source_terms"],
        purchase_price_field=item["pricing"]["purchase_price_field"],
    )


def test_lotar_price_limits_and_facts(settings, tmp_path):
    buyer = uuid4()
    joint = (
        "LTR-AP65/4",
        'Американка нержавеющая cв/св, 2_1/2" (PTFE), AISI304 (CF8), LTR-AP65/4',
        315,
    )
    doc = parse(settings, tmp_path, True, [FIRST, SECOND, joint], buyer=str(buyer))
    assert doc.price_date == date(2026, 12, 9) and doc.counts["price_date_source"] == "filename"
    assert [r["source_key"] for r in doc.rows] == [FIRST[0], SECOND[0], joint[0]]
    assert doc.rows[2]["values"]["name"] == joint[1]
    facts = {f["name"]: f["value"] for f in doc.rows[2]["raw"]["param"]}
    assert (facts["Размер"], facts["Тип присоединения"]) == ('2_1/2"', "св/св")
    assert set(facts.values()) >= {"AISI304", "CF8", "PTFE"}
    offer = commercial(doc.rows[0])
    assert offer["listed_price"] == 230 and offer["vat_mode"] == "unknown"
    assert not priced(line(), offer)
    assert not priced(line(), offer, context=dict(organization_guid=uuid4()))
    ctx = dict(organization_guid=buyer)
    assert Decimal(priced(line("2"), offer, context=ctx, rules=[rule()])["total"]) == 460
    assert not priced(line(), commercial(doc.rows[1]), context=ctx)
    assert not priced(line(), dict(offer, organization_guid=None), context=ctx)
    source = dict(
        config={"parser": "lotar_xlsx"}, kind="xlsx", adapter="generic", full_catalog=True
    )
    before = import_hashes(source, "v1")
    source["config"]["recipient_organization_guid"] = buyer
    after = import_hashes(source, "v1")
    assert before["key_profile_hash"] == after["key_profile_hash"]
    assert before["import_profile_hash"] != after["import_profile_hash"]


def test_zenon_brand_belongs_to_product(settings, tmp_path):
    cases = [
        ("Рулонный УФ-принтер JHF Venus, 3 м", "JHF"),
        ("Лента Infinilite IP65", "Infinilite"),
        ("Краска трафаретная SUN CHEMICAL, 20 мл", "SUN CHEMICAL"),
        ("Круг 3M™", "3M"),
        ("Рулон 3m", None),
        ("Фильтр JHF", None),
        ("Плёнка для принтера JHF", None),
        ("Цветовой каталог термоплёнок SISER", None),
        ("Панель GROSSBOND и ZENOCRYL", None),
        ("Лист ПВХ NONAME", None),
        ("Нож OLFA-совместимый", None),
    ]
    rows = [(f"{i:011d}", name, 5) for i, (name, _) in enumerate(cases, 1)]
    doc = parse(settings, tmp_path, False, rows)
    for (name, brand), row in zip(cases, doc.rows, strict=True):
        assert row["values"]["brand"] == brand
        assert row["values"]["name"] == name and not row["values"]["mpn"]


def test_zenon_codes_zero_and_duplicate(settings, tmp_path):
    rows = [
        (None, "Раздел 1", "ссылка >>"),
        PANEL,
        ("00-00005373", "Лист 12 мм", 13550),
        ("00000051541", "Набор", "Цена по запросу"),
        ("00-00000886", "Блок", 0),
        (None, "Раздел 2", "ссылка >>"),
        PANEL,
        ("00-00005136", "Принтер", 55752741),
        ("00000094752", "Плата", 10.07),
    ]
    doc = parse(settings, tmp_path, False, rows)
    assert doc.price_date == date(2026, 12, 8)
    assert doc.counts["unique_items"] == 6 and doc.counts["repeat_rows"] == 1
    assert not doc.rows[4]["primary"]
    assert doc.rows[4]["values"]["category_path"] == ["Раздел 2"]
    assert not any(r.get("duplicate_conflict") for r in doc.rows)
    panel, second, request, zero, _, large, cents = doc.rows
    assert panel["values"]["sku"] == PANEL[0] and not panel["values"]["mpn"]
    assert commercial(second)["retail_price"] == 13550 and second["source_key"] == "00-00005373"
    assert commercial(request)["price_status"] == "on_request"
    assert zero["raw"]["columns"]["C"] == 0 and commercial(zero)["price_status"] == "missing"
    assert commercial(zero)["listed_price"] is None
    assert commercial(cents)["retail_price"] == Decimal("10.07")
    assert commercial(large)["retail_price"] == 55752741
    for unit in ["шт.", "м", "рул.", "м²"]:
        reasons = []
        assert not priced(line(unit=unit), commercial(panel), reasons=reasons)
        assert "единица цены" in reasons[0]
    for reverse in (False, True):
        variants = [PANEL, (*PANEL[:2], 1)]
        if reverse:
            variants.reverse()
        conflict = parse(settings, tmp_path, False, variants)
        incoming, rows = read_incoming({"id": uuid4()}, conflict.rows, {})
        assert len(incoming) == 1 and list(rows)[-1]["primary"]
        assert commercial(list(rows)[-1])["retail_price"] == variants[-1][2]


@pytest.mark.parametrize("lotar", [True, False])
def test_bad_structure(settings, tmp_path, lotar):
    with pytest.raises(SourceFormatError, match="столбцы"):
        parse(settings, tmp_path, lotar, [FIRST], bad=True)
    with pytest.raises(SourceFormatError, match="дату"):
        parse(settings, tmp_path, True, [FIRST], filename="имя_310226.xlsx")
    with pytest.raises(SourceFormatError, match="ведущие нули"):
        parse(settings, tmp_path, False, [(80520, "Номер", 42)])
