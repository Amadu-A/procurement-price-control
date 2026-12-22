# tests/test_petrovich_replay.py
"""Регрессии проверки журнала без сети, реальных товаров и подстановки условных цен."""

import pytest

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_host import CONTROL
from scripts.replay_petrovich_moscow import replay


@pytest.fixture
def journal():
    sections = []
    cats = []
    for i, ident in enumerate(CONTROL):
        parent = i == 3
        cat = p.Category(ident, "Раздел", p.SITE + f"catalog/{ident}/", ("Раздел",), parent)
        cats.append(cat)
        page_url = p.moscow_category(cat).url
        pages = []
        audit = []
        for n in range(1, 3 if not i else 2):
            url = page_url if n == 1 else page_url + "?p=1"
            pages.append(
                dict(
                    url=url,
                    no=n,
                    utc="2026-01-02T10:00:00+00:00",
                    status=200,
                    city="Москва",
                    moscow=True,
                    extract="children" if parent else "products",
                    has_children=parent,
                    total=None if parent else (1 if i else 2),
                    next=page_url + "?p=1" if not i and n == 1 else None,
                    parsed=int(not parent),
                    dom_cards=int(not parent),
                )
            )
            if not parent:
                audit.append(
                    dict(
                        code=f"00{i}{n}",
                        name="Тест",
                        page=n,
                        href_checked=True,
                        region="Москва",
                        spec_count=2,
                        unit="шт.",
                        qty="1",
                        retail=None if n == 2 else "25.00",
                        gold="20.00",
                    )
                )
        sections.append(dict(id=ident, pages=pages, audit=audit, parent=parent, examples=[]))
    point = dict(
        product_id="0001",
        title="Тест",
        price_rub=25,
        unit="шт",
        specs=None,
        url=p.MOSCOW + "product/0001/",
    )
    live = dict(
        city_code="msk",
        state=dict(city="Москва"),
        utc_start="2026-01-02",
        search=dict(items=[point]),
        card=dict(item=point),
        network=dict(events=[]),
    )
    meta = dict(sha256="test")
    data = dict(
        registry=meta, sections=sections, project=dict(sha="A"), source=dict(sha="S"), live=live
    )
    return data, (meta, cats)


async def test_replay_checks_observed_fields_only(journal):
    report, items = await replay(*journal)
    assert (report["pages"], report["rows"], report["unique"], report["retail"]) == (5, 4, 4, 3)
    assert report["recorded_pairs"] == 8 and report["compared_pairs"] == 0
    assert report["missing"] == ["0002"] and not report["differences"]
    assert report["fields"]["0001"]["compared_pairs"] is None
    assert items[1]["retail"] is None
    assert all(not x["param"] and "gold" not in x for x in items)
    assert all(row["same_price"] for row in report["points"])


@pytest.mark.parametrize(
    "change", [{"moscow": False}, {"status": 403}, {"next": None}, {"no": 2}, {"total": 5}]
)
async def test_refuse_incomplete_or_foreign_page(journal, change):
    journal[0]["sections"][0]["pages"][0].update(change)
    with pytest.raises(ValueError):
        await replay(*journal)


async def test_duplicate_between_categories_cannot_hide_missing_row(journal):
    journal[0]["sections"][1]["audit"][0]["code"] = "0001"
    with pytest.raises(ValueError, match="Дубли"):
        await replay(*journal)


async def test_original_params_compared_without_completing_from_card(journal):
    section = journal[0]["sections"][0]
    row = section["audit"][0]
    params = [dict(name="Тип", value="Шайба"), dict(name="Материал", value="Сталь")]
    section["examples"] = [
        dict(row, url=p.SITE + "product/0001/", unit_label="За штуку", param=params)
    ]
    journal[0]["live"]["card"]["item"]["specs"] = [
        dict(label="Материал", value="Сталь"),
        dict(label="Код", value="1"),
    ]
    result, items = await replay(*journal)
    assert result["compared_pairs"] == 2
    assert result["points"][-1]["common"] == 1
    assert items[0]["param"] == params
