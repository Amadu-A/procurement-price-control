# tests/test_specification_profiles.py
"""Регрессии по очереди подбора и несовместимым модификациям."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, union_all
from sqlalchemy.dialects import postgresql

from app.application.specification_pricing import SpecificationPricing
from app.domain.specification_profiles import assess_profile, clean_row, profile
from app.domain.structured_matching import apply_requested_code
from app.infrastructure.database.specification import BATCH_QUERIES, profile_query


def query(name, code="", brand=""):
    return dict(name=name, article=code, brand=brand, unit="шт.", quantity="1", row_id=0, note="")


def check(row, name, own=(), **kwargs):
    row = clean_row(row)
    return assess_profile(row, profile(row), dict(name=name, **kwargs), own)


@pytest.mark.parametrize(
    "section", ["5х35", "5х4", "5х1,5", "4х4", "4х1,5", "3х1,5", "2х1,5", "3*1.5"]
)
def test_origin_and_designation(section):
    row = query(f"Кабель ППГнг(A)-HF {section} Россия", brand="Россия")
    title = f"Кабель ППГ нг А-HF ПРОВОДНИК {section.replace('х', '×')} мм2"
    assert check(row, title)["accepted"]
    assert row["brand"] == "Россия"
    for other in ("FRHF", "LS"):
        assert not check(row, title.replace("-HF", "-" + other))["accepted"]
    assert not check(row, title.replace("ППГ", "ППГЭ"))["accepted"]
    assert not check(row | dict(note="Только Россия"), title + " Россия")["accepted"]
    assert not check(row | dict(brand="ООО Свет"), title)["accepted"]


def test_accessories_markings_and_suffix():
    row = query("Крышка для лотка 3000х200мм DKC", "12345", "DKC")
    assert not check(row, "Лоток DKC 3000х200х50 мм 12345")["accepted"]
    assert not check(row, "Крышка лотка DKC 3000х400 мм 12345")["accepted"]
    assert (
        check(row, "Крышка лотка DKC осн.200 L3000 12345DIY", article="12345")["match_status"]
        == "preliminary"
    )
    assert (
        check(row, "Крышка лотка DKC осн.200 L3000 12345K")["pricing_eligibility"]
        == "reference_only"
    )


def test_hex_nut_construction():
    row = query("Гайка шестигранная М6")
    assert check(row, "Гайка шестигранная DIN 934 M6")["accepted"]
    for title in (
        "Гайка удлиненная шестигранная DIN 6334 M6х17",
        "Гайка шестигранная колпачковая М6",
    ):
        assert check(row, title)["pricing_eligibility"] == "excluded"
    wire = query("Провод ПуГПнг(A)-HF 1x4 желто-зеленый")
    assert not check(wire, "Провод ПуГПнг(A)-HF 1x4 синий")["accepted"]
    assert check(wire, "Провод ПуГПнг(A)-HF 1x4 зелено-желтый")["accepted"]
    bolt = query("Болт с шестигранной головкой М6х20 DKC", "A", "DKC")
    assert check(bolt, "Болт шестигранный M6x20 другой")["relation"] == "analogue"
    assert not check(bolt, "Крюк болт с шестигранной головкой М6х20 DKC A")["accepted"]


@pytest.mark.parametrize(
    "articles,names", [(True, True), (False, True), (True, False), (False, False)]
)
async def test_missed_article(articles, names):
    row = query("Кабель ППГнг(A)-HF 4х4", "unlisted")
    doc = {"items": [{"source": {"Caption": row["name"]}}]}
    documents = AsyncMock()
    documents.load.return_value = doc, [2], [row]
    documents.checkpoint.return_value = {}
    catalog = AsyncMock()
    catalog.articles.return_value = {}
    catalog.commercial.return_value = ({}, {})
    names_service = AsyncMock()

    async def extract(rows, cache, save):
        for r in rows:
            cache[str(r["row_id"])] = dict(
                profile={},
                article_options=[],
                characteristics=[],
                attempts=[],
                verified=[],
                comparison={},
                status="empty",
            )

    names_service.extract.side_effect = extract
    names_service.match.return_value = {}
    vectors = AsyncMock()
    vectors.current.return_value = ("current", True)
    options = dict(articles=articles, names=names, refresh=False, comparison_currency="RUB")
    service = SpecificationPricing(
        documents,
        catalog,
        names_service,
        vectors,
        AsyncMock(),
        SimpleNamespace(spec_embedding_batch=10, catalog_origin="https://example.org"),
    )
    await service.execute(dict(parameters=options, lease_token="unit-test"))
    assert catalog.articles.await_count == int(articles)
    assert names_service.match.await_count == int(names)
    assert names_service.extract.await_count == int(names)
    if names:
        name_row = names_service.match.await_args.args[0][0]
        assert name_row["article"] == ""
        assert name_row["explicit_article"] is articles


def test_branch_connection_and_body_are_distinct():
    row = query("Ответвитель DL 100х50 в комплекте", "130K")
    body = [dict(name="Ширина", value="360", unit="мм")]
    assert check(row, "Т-образный ответвитель DL 100х50 в комплекте 130K", body)["accepted"]
    assert not check(row, "Т-образный ответвитель DL 150х50 в комплекте 130K", body)["accepted"]
    assert not check(
        query("Болт с шестигранной головкой М6х20"), "Болт с внутренним шестигранником DIN912 М6х20"
    )["accepted"]
    mat = query("Коврик диэлектрический 750*750-6мм")
    assert (
        check(mat, "Диэлектрический коврик 750x750", [dict(name="Толщина", value="6", unit="мм")])[
            "pricing_eligibility"
        ]
        == "reference_only"
    )


def test_article_in_names_fallback():
    requested = query("Фланец", "F2")
    for item, expected in (
        (dict(sku="F2"), "reference_only"),
        (dict(mpn="F2"), "automatic"),
        (dict(name="Фланец F2"), "automatic"),
    ):
        result = dict(accepted=True, reasons=[], pricing_eligibility="automatic")
        apply_requested_code(requested, item, result)
        assert result["pricing_eligibility"] == expected
    apply_requested_code(requested | dict(note="Замена запрещена"), {}, result)
    assert result["pricing_eligibility"] == "excluded"


def test_cte_names_unique_in_mixed_profile_batch():
    """Ветви сходных профилей компилируются вместе, даже если вторая ищет другой код."""
    plan = dict(anchors=["лоток", "лотк"], hints=["50", "3000"], code="A100", extended=True)
    branches = []
    for slot in range(BATCH_QUERIES):
        query = profile_query(plan | {"code": "A100" if slot % 2 else ""}, slot)
        branches.append(select(query.subquery().c.id))
    sql = str(union_all(*branches).compile(dialect=postgresql.dialect()))
    for slot in range(BATCH_QUERIES):
        assert sql.count(f"profile_{slot}_name AS MATERIALIZED") == 1
        assert sql.count(f"profile_{slot}_code AS MATERIALIZED") == slot % 2


def test_branch_including_cover_is_not_a_standalone_cover():
    row = query("Крышка на ответвитель Т-образный DL, B=100мм")
    assert check(row, "Крышка Т-ответвителя DL 100 мм")["accepted"]
    assert (
        check(row, "Т-образный ответвитель DL с крышкой 100х50")["pricing_eligibility"]
        == "excluded"
    )
    assert (
        check(
            query("Крышка для лотка 3000х200мм DKC", "12345", "DKC"),
            "Крышка DKC 200 мм L3000 12345DIY",
        )["article_evidence"]
        == "variant"
    )
