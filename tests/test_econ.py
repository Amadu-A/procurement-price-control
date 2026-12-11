# tests/test_econ.py
"""Проверки документов ЭКОН и синтетического PDF с объединёнными ячейками."""

import os
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from app.application.source_ports import SourceFormatError
from app.domain.characteristics import dictionary
from app.infrastructure.sources.econ import parse_econ
from app.presentation.schemas import SourceConfig

FIXTURE = Path("tests/fixtures/econ-table.pdf")
REFERENCES = {
    "Вентили обратные клапаны фильтры": ("econ_valves_filters", "2026-05-18", [14, 26, 25], 5, 0),
    "Конденсатоотводчики": ("econ_steam_traps", "2026-04-27", [12, 12, 12, 12, 13], 11, 25),
    "Запорно-Регулирующие клапаны": ("econ_control_soft", "2026-04-09", [24, 25, 17, 34], 5, 100),
    "09 Регулирующие клапаны": ("econ_control_metal", "2026-04-09", [24, 24, 19, 34], 5, 101),
    "редукционные клапаны": ("econ_pressure_reducing", "2026-04-09", [18, 9], 3, 27),
}
CONTROL = {
    "В513.015": ("26.09", "EUR", "Условный проход", "15"),
    "В513.300": ("1800.25", "EUR", "Номинальное давление", "16"),
    "Ф611.020": ("29.04", "EUR", "Присоединительный размер", "G3/4″"),
    "Ф613.125": ("346.36", "EUR", "Размер ячейки", "0.8"),
    "Ф613.150": ("433.43", "EUR", "Размер ячейки", "1.5"),
    "Ф613.250": ("1212.24", "EUR", "Размер ячейки", "2"),
    "Ф613.500": ("13593.23", "EUR", "Размер ячейки", "3"),
    "Ф613.600": ("18203.06", "EUR", "Марка материала", "ВЧ45"),
    "ПМ621.45.015": ("14768.66", "RUB", "Максимальный перепад давления", "4.5"),
    "ПМ621.45.025": ("32835.68", "RUB", "Присоединительный размер", "G1″"),
    "ПМ623.45.040": ("66844.80", "RUB", "Номинальное давление", "16"),
    "ТД631.015": ("47.88", "EUR", "Тип присоединения", "резьбовое"),
    "ТД633.015": ("86.11", "EUR", "Номинальное давление", "40"),
    "ТБ633.015": ("122.92", "EUR", "Серия", "ТБ633"),
    "ПВ651.015": ("4428.12", "RUB", "Тип изделия", "Прерыватель вакуума"),
    "Р623.СФ1.4.25.220.4.0л.ЭПР0.6.220В.17.015": ("46584.89", "RUB", "Класс герметичности", "VI"),
    "Р623.СМ1.4.25.220.4.0л.ЭПР0.6.220В.27.015": ("42884.91", "RUB", "Класс герметичности", "IV"),
    "Р623.СФ2.6.16.220.160л.ППМ320НЗ.0824б.ЭПП111.3.100": (
        "192597.92",
        "RUB",
        "Модель позиционера",
        "ЭПП111",
    ),
    "Д623.СМ2.3.25.200.4.0л.РПС1.1080б.015": (
        "69967.47",
        "RUB",
        "Диапазон настройки выходного давления",
        "1–8",
    ),
    "Д623.СМ2.3.25.200.4.0л.РПС1.0420б.015": (
        "69967.47",
        "RUB",
        "Диапазон настройки выходного давления",
        "0.4–2",
    ),
    "Д623.СМ2.3.25.200.4.0л.РПС1.4012б.015": (
        "69967.47",
        "RUB",
        "Диапазон настройки выходного давления",
        "4–12",
    ),
}


def test_pdf_profile_keeps_geometry_and_rejects_other_series(settings, tmp_path):
    profile = SourceConfig(parser="econ_pdf")
    assert profile.structured_only

    def read(file, code):
        return parse_econ(file, {"code": code}, lambda *_: None, settings)

    record = read(FIXTURE, "econ_valves_filters")
    assert record.rows[1]["raw"]["pdf"]["cells"][5] == "0,8"
    assert record.rows[1]["values"]["price_with_vat"] == "50.11"
    assert record.rows[0]["raw"]["source_terms"] == {"price_date": "2026-06-01"}
    with pytest.raises(SourceFormatError, match="серии"):
        read(FIXTURE, "econ_control_soft")
    with pytest.raises(SourceFormatError):
        read(Path("tests/fixtures/price.pdf"), "econ_valves_filters")
    damaged = tmp_path / "Испорченная таблица.pdf"
    damaged.write_bytes(FIXTURE.read_bytes().replace(b"50.11", b"error"))
    with pytest.raises(SourceFormatError, match="цена"):
        read(damaged, "econ_valves_filters")


def test_all_original_documents(settings):
    root = Path(os.getenv("PPC_TEST_ECON_FILES", "examples"))
    paths = list(root.glob("Прайс ЭКОН*.pdf"))
    if not paths and not os.getenv("PPC_TEST_ECON_FILES"):
        pytest.skip("Коммерческие оригиналы ЭКОН предоставляются отдельно")
    all_rows = {}
    for label, (code, day, counts, tables, rub) in REFERENCES.items():
        (path,) = (p for p in paths if label in p.name)
        result = parse_econ(path, {"code": code}, lambda *_: None, settings)
        assert str(result.price_date) == day
        assert result.counts["tables"] == tables
        assert Counter(r["raw"]["pdf"]["page"] for r in result.rows) == dict(enumerate(counts, 1))
        assert sum(r["values"]["currency"] == "RUB" for r in result.rows) == rub
        for r in result.rows:
            v, raw = r["values"], r["raw"]
            key = r["source_key"]
            assert key == v["article"] == v["mpn"] and key not in all_rows
            assert key.startswith(v["series"] + ".") and v["series"] in v["name"]
            assert v["vat_mode"] == "included" and v["listed_price"] == v["price_with_vat"]
            assert not any(
                v.get(k)
                for k in (
                    "vat_rate",
                    "discount_included",
                    "price_without_vat",
                    "manufacturer",
                    "wholesale_price",
                )
            )
            params = {}
            for item in raw["param"]:
                fact, issue = dictionary().fact(**item)
                assert issue is None, (key, item, issue)
                params[fact["name"]] = fact["value"]
            all_rows[key] = (Decimal(v["listed_price"]), v["currency"], params, raw)
    assert len(all_rows) == 354
    assert Counter(r[1] for r in all_rows.values()) == {"RUB": 253, "EUR": 101}
    for key, (amount, currency, field, value) in CONTROL.items():
        price, money, facts, _ = all_rows[key]
        assert (price, money, facts[field]) == (Decimal(amount), currency, value), key
    assert all_rows["ТБ633.015"][3]["pdf"]["cells"][1] == "ТБ133"
    assert all_rows["ТД633.015"][3]["diagnostics"]
    assert all_rows["Ф613.600"][2]["Размер ячейки"] == "4"
    assert "Условный проход" not in all_rows["Ф611.020"][2]
    assert any(
        w["field"] == "Обозначение в артикуле / PN"
        for w in all_rows["Р623.СФ2.6.16.220.160л.ППМ320НЗ.0824б.ЭПП111.3.100"][3]["diagnostics"]
    )
