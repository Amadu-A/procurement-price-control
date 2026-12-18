# tests/test_kimi.py
"""Закрытые ответы платформы Kimi. Тесты не используют реальные ключи и сеть."""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.application.kimi_port import KimiError
from app.infrastructure.kimi import PROMPT, KimiClient, _parse_search, safe_input
from app.infrastructure.storage import Storage

KEY = "isolated-api-credential"
BOLT = "Болт М20х80 ГОСТ 7798-70 8.8"
ITEM = {
    "name": BOLT,
    "article": None,
    "brand": None,
    "unit": "шт",
    "quantity": "10",
    "region": "Москва и Московская область",
}
URL = "https://арматура.рф/product/3?variant=1"
OFFER = {"supplier": "Продавец", "url": URL, "price": "223,00 ₽/шт."}


def response(*offers, source=URL):
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "content": [
                    {"type": "other", "text": "не ответ"},
                    {
                        "type": "output_text",
                        "text": json.dumps({"offers": offers}, ensure_ascii=False),
                    },
                ],
            },
            {
                "type": "web_search_call",
                "status": "completed",
                "action": {"type": "search", "sources": [{"type": "url", "url": source}]},
            },
        ],
        "usage": {
            "input_tokens": 120,
            "input_tokens_details": {"cached_tokens": 13, "cache_write_tokens": 77},
            "output_tokens": 80,
            "output_tokens_details": {"reasoning_tokens": 21},
        },
    }


def funds(value=1):
    return httpx.Response(
        200,
        json=dict(
            status=True, data=dict(available_balance=value, cash_balance=0.1, voucher_balance=0.9)
        ),
    )


def client(handler, storage=None, *, key=KEY, limit=50000):
    settings = SimpleNamespace(
        moonshot_api_key=SecretStr(key),
        kimi_model="kimi-k3.1-pro",
        kimi_balance_ttl_seconds=60,
        kimi_timeout_seconds=6,
        kimi_max_output_tokens=512,
        kimi_search_mode="responses_lite",
        kimi_basic_max_bytes=limit,
        spec_web_max_bytes=limit,
    )
    return KimiClient(settings, storage, transport=httpx.MockTransport(handler))


async def test_contract_single_post_and_source():
    requests = []

    def handler(request):
        assert request.url.host == "api.moonshot.ai" and request.url.scheme == "https"
        assert request.headers["authorization"] == "Bearer " + KEY
        requests.append((request.method, request.url.path))
        if request.method == "GET":
            return funds()
        assert request.headers["content-type"] == "application/json"
        assert KEY.encode() not in request.content
        body = json.loads(request.content)
        assert (
            body.pop("input")
            == "Товар — " + BOLT + ". Регион — " + ITEM["region"] + ". Нужно 10 шт."
        )
        assert "самых дешёвых" in body["instructions"]
        assert "Исключи PDF" in body["instructions"] and BOLT not in body["instructions"]
        assert body == dict(
            model="kimi-k3.1-pro",
            reasoning={"effort": "low"},
            stream=False,
            max_output_tokens=512,
            tools=[dict(type="web_search")],
            include=["web_search_call.action.sources"],
            instructions=PROMPT,
        )
        source = httpx.URL(URL).copy_add_param("utm_source", "campaign")
        return httpx.Response(200, json=response(OFFER, source=str(source)))

    result = await client(handler).search(ITEM)
    assert requests == [("GET", "/v1/users/me/balance"), ("POST", "/v1/responses")]
    assert result["offers"][0]["price"] == "223"
    assert result["offers"][0]["url"] == str(httpx.URL(URL))
    assert result["metrics"].pop("response_bytes") > 0
    assert result["metrics"] == dict(
        http_status=200,
        valid_json=1,
        requests=1,
        input_tokens=120,
        cached_tokens=13,
        cache_write_tokens=77,
        output_tokens=80,
        reasoning_tokens=21,
        web_search_call=1,
        sources=1,
        rejected=0,
    )
    assert result["errors"] == []


def test_response_separate_terms_on_one_card_and_neighbour_errors():
    result = _parse_search(
        response(dict(OFFER, unit="кг"), dict(OFFER, price="233,98 RUB/кг"), OFFER)
    )
    assert [(o["price"], o["unit"]) for o in result["offers"]] == [("233.98", "кг")]
    assert result["metrics"]["rejected"] == 2 and result["errors"]
    assert _parse_search(response())["offers"][0]["url"] == str(httpx.URL(URL))
    assert _parse_search(response(dict(OFFER, price=None)))["offers"][0]["price"] is None


@pytest.mark.parametrize("price", [1, True, {}, [], "a" * 513])
def test_bad_price(price):
    result = _parse_search(response(dict(OFFER, price=price)))
    assert result["generation_error"] == "schema" and result["offers"][0]["price"] is None


@pytest.mark.parametrize(
    "link",
    [
        URL.replace("variant=1", "variant=2"),
        URL + "2",
        URL.replace("product", "search"),
        "https://127.0.0.1/item",
        "https://u@x.example/product",
        "http://host.local/cart",
        "https://shop.example/cart?%74oken=secret",
        "javascript:alert(1)",
        "https://shop.example/",
    ],
)
def test_no_domain_only_matching_or_unsafe_link(link):
    result = _parse_search(response(dict(OFFER, url=link)))
    assert result["generation_error"] == "no_verified_urls"
    assert [v["url"] for v in result["offers"]] == [str(httpx.URL(URL))]
    assert result["offers"][0]["price"] is None


@pytest.mark.parametrize(
    ("variant", "code"),
    [
        ("no_call", "no_search"),
        ("no_sources", "no_sources"),
        ("failed", "search_failed"),
        ("malformed", "json"),
        ("missing_message", "no_message"),
        ("refusal", "refused"),
        ("invalid", "invalid"),
        ("broken", "schema"),
    ],
)
def test_diagnostics(variant, code):
    data = response(OFFER)
    call = data["output"][-1]
    message = data["output"][1]["content"][-1]
    if variant == "no_call":
        data["output"].pop()
    if variant == "no_sources":
        call["action"]["sources"] = []
    if variant == "failed":
        call["status"] = "failed"
    if variant == "missing_message":
        data["output"].pop(1)
    if variant == "malformed":
        message["text"] = "..."
    if variant == "refusal":
        message["type"] = "refusal"
    if variant == "invalid":
        data["status"] = "in_progress"
    if variant == "broken":
        message["text"] = '{"offers":42}'
    if variant not in ("no_call", "no_sources", "failed"):
        result = _parse_search(data)
        assert result["generation_error"] == code and result["errors"]
        assert result["metrics"]["web_search_call"] == 1
        assert (
            result["offers"][0]["url"] == str(httpx.URL(URL))
            and result["offers"][0]["price"] is None
        )
        return
    with pytest.raises(KimiError) as error:
        _parse_search(data)
    assert error.value.code == code
    assert error.value.metrics["web_search_call"] == (0 if variant == "no_call" else 1)


@pytest.mark.parametrize(
    "value",
    [
        "https://supplier.example/item",
        "127.0.0.1",
        "токен: x",
        "Authorization: Bearer abc",
        "00112233-0000-0000-0000-000000000011",
        "password=myprivate",
        "sk-" + "a" * 32,
        r"\\share\products",
        "user@example.net",
        "MOONSHOT_API_KEY=x",
        "TOKEN = x",
    ],
)
async def test_keep_secrets_local(value):
    data = dict(ITEM, brand=value)
    assert not safe_input(data)
    api = client(lambda r: pytest.fail("Запрет внешнего запроса"))
    assert not api.safe_input(data)
    assert not api.safe_input(dict(ITEM, article=KEY))
    with pytest.raises(KimiError) as error:
        await api.search(data)
    assert error.value.code == "unsafe"
    assert not safe_input(dict(ITEM, Note="закрытый договор"))


async def test_missing_key():
    api = client(lambda r: pytest.fail("Нет ключа"), key="")
    info = await api.balance()
    assert info["error"] == "Kimi не настроен" and not info["configured"]
    with pytest.raises(KimiError) as error:
        await api.search(ITEM)
    assert error.value.code == "not_configured"


async def test_singleflight_shared_cache_and_no_fake_zero(tmp_path, monkeypatch):
    stamp = [1200]
    monkeypatch.setattr("app.infrastructure.kimi.time", lambda: stamp[0])
    requests = []

    async def handler(request):
        requests.append(request.method)
        await asyncio.sleep(0.01)
        return funds(0.000002) if len(requests) == 1 else httpx.Response(503, text=KEY)

    storage = Storage(tmp_path)
    api = client(handler, storage)
    worker = client(handler, storage)
    responses = await asyncio.gather(*(x.balance() for x in [api, worker] * 6))
    assert requests == ["GET"] and all(v == responses[0] for v in responses)
    assert responses[0]["available_balance"] == "0.000002" and not responses[0]["stale"]
    assert responses[0]["cash_balance"] == "0.1" and responses[0]["voucher_balance"] == "0.9"
    stamp[0] += 61
    failed = await worker.balance()
    assert failed["stale"] and failed["checked_at"] == responses[0]["checked_at"]
    assert failed["available_balance"] == "0.000002" and failed["error"]
    assert await api.balance() == failed and len(requests) == 2
    assert KEY not in storage.path("kimi-private/balance.json").read_text("utf8")


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (401, {}, "auth"),
        (403, {}, "auth"),
        (429, {"error": {"type": "exceeded_current_quota_error"}}, "quota"),
        (
            200,
            {
                "status": True,
                "data": {"available_balance": 0, "cash_balance": 0, "voucher_balance": 0},
            },
            "quota",
        ),
    ],
)
async def test_no_paid_request_after_block(status, body, code):
    methods = []

    def handler(request):
        methods.append(request.method)
        return httpx.Response(status, json=body)

    api = client(handler)
    for _ in range(2):
        with pytest.raises(KimiError) as error:
            await api.search(ITEM)
        assert error.value.code == code
        assert error.value.metrics["requests"] == 0
    assert methods == ["GET"]


@pytest.mark.parametrize(
    "data",
    [
        {"status": False},
        {"status": "true"},
        {"status": True, "data": {}},
        {
            "status": True,
            "data": {"available_balance": False, "cash_balance": 1, "voucher_balance": 0},
        },
    ],
)
async def test_invalid_balance_is_not_zero(data):
    value = await client(lambda r: httpx.Response(200, json=data)).balance()
    assert value["stale"] and value["available_balance"] is None and value["error"]


@pytest.mark.parametrize(
    ("status", "reason", "code"),
    [
        (429, "exceeded_current_quota_error", "quota"),
        (401, "invalid_authentication_error", "auth"),
        (403, "permission_denied", "model"),
        (404, "model_not_found", "model"),
        (429, "rate_limit", "rate"),
        (502, "unknown", "network"),
        (307, "redirect", "invalid"),
        (400, "content_filter", "refused"),
    ],
)
async def test_failures_do_not_leak_or_repost(status, reason, code):
    req = []

    def handler(request):
        req.append(request.method)
        if request.method == "GET":
            return funds()
        return httpx.Response(
            status,
            json={"error": {"type": reason, "message": KEY}},
            headers={"Location": "https://other.example/", "Retry-After": "15"},
        )

    api = client(handler)
    with pytest.raises(KimiError) as error:
        await api.search(ITEM)
    assert error.value.code == code and KEY not in str(error.value)
    assert error.value.metrics["requests"] == 1
    if code == "rate":
        assert error.value.retry_after == 15
    if code in ("auth", "quota"):
        with pytest.raises(KimiError):
            await api.search(ITEM)
        assert (await api.balance())["stale"]
    assert req == ["GET", "POST"]


async def test_timeout_and_size():
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.method == "GET":
            return funds()
        if len(methods) == 2:
            raise httpx.ReadTimeout(KEY, request=request)
        return httpx.Response(200, content=b"1" * 50001)

    api = client(handler)
    for code in ("timeout", "invalid"):
        with pytest.raises(KimiError) as error:
            await api.search(ITEM)
        assert error.value.code == code and KEY not in str(error.value)
        assert error.value.metrics["requests"] == 1
    assert methods == ["GET", "POST", "POST"]


@pytest.mark.parametrize(
    "price,expected", [("233,98 руб./кг", "233.98"), (None, None), ("5 002 ₽ за упаковку", "5002")]
)
def test_three_fields_and_long_url(price, expected):
    url = "https://shop.example/goods/" + ("a" * 1800) + "?variant=15"
    result = _parse_search(response(dict(OFFER, url=url, price=price), source=url))
    assert result["offers"][0]["price"] == expected
    assert result["metrics"]["valid_json"] == 1


@pytest.mark.parametrize("partial", [True, False])
def test_only_completed_search_sources_recovered(partial):
    data = response(OFFER)
    data["output"][1]["content"][-1]["text"] = '{"offers":[{"supplier":"раз'
    if partial:
        data["status"] = "incomplete"
    result = _parse_search(data)
    assert result["metrics"]["truncated"] == result["metrics"]["recovered"] == 1
    assert result["metrics"]["valid_json"] == 0 and result["errors"]
    assert result["offers"] == [
        dict(
            url=str(httpx.URL(URL)),
            supplier=None,
            price=None,
            origins=[
                dict(rank=1, mode="responses_lite", url_hash=sha256(URL.encode()).hexdigest())
            ],
        )
    ]
    data["output"][-1]["status"] = "failed"
    with pytest.raises(KimiError, match="не завершён"):
        _parse_search(data)


@pytest.mark.parametrize("case", ["ok", "empty", "invalid-url", "401", "429", "timeout", "size"])
async def test_basic_never_calls_model(case):
    seen = []

    def handler(request):
        if request.method == "GET":
            assert request.url.path == "/v1/users/me/balance"
            return funds()
        assert request.url.path == "/v1/tools/search"
        assert request.headers["authorization"] == "Bearer " + KEY
        assert request.headers["content-type"] == "application/json"
        seen.append(json.loads(request.content))
        if case in {"401", "429"}:
            return httpx.Response(int(case), json={"error": {"message": KEY}})
        if case == "timeout":
            raise httpx.ReadTimeout(KEY, request=request)
        if case == "size":
            return httpx.Response(200, content=b"1" * 60000)
        hit = dict(
            url="http://127.0.0.1/p" if case == "invalid-url" else URL,
            title="Болт",
            site_name="Завод",
            snippet="Товар",
            text="223 ₽/шт.",
            date="2026-01-02",
        )
        return httpx.Response(200, json={"search_results": [] if case == "empty" else [hit, hit]})

    api = client(handler)
    del api.settings.kimi_model
    del api.settings.kimi_max_output_tokens
    api.settings.kimi_search_mode = "search_basic"
    item = dict(ITEM, brand="Тест", article="A-11")
    if case in {"401", "429", "timeout", "size"}:
        with pytest.raises(KimiError) as caught:
            await api.search(item)
        assert KEY not in str(caught.value)
        if case in {"timeout", "size"}:
            assert caught.value.metrics["unknown_cost"] == 1
        if case == "size":
            assert caught.value.metrics["oversize"] == 1
    else:
        result = await api.search(item)
        assert len(result["offers"]) == int(case == "ok")
        assert result["metrics"]["basic_search"] == int(case != "empty")
        assert result["metrics"]["input_tokens"] == result["metrics"]["web_search_call"] == 0
        if case == "ok":
            offer = result["offers"][0]
            assert (
                offer["price"] == "223" and offer["unit"] == "шт." and offer["date"] == "2026-01-02"
            )
        elif case == "invalid-url":
            assert result["errors"]
    assert seen == [
        dict(
            text_query="Купить " + BOLT + " A-11 Тест " + ITEM["region"] + " 10 шт",
            limit=5,
            timeout_seconds=10,
            include_content=True,
        )
    ]


def test_all_sources_survive_bad_json_and_tracking_without_losing_variants():
    data = response()
    data["output"][1]["content"][-1]["text"] = "{"
    links = [
        URL + "#details",
        URL + "&ysclid=z",
        URL.replace("variant=1", "variant=2"),
        URL.split("?")[0] + ".PDF?x=3#page",
    ]
    data["output"][-1]["action"]["sources"] = [dict(url=u) for u in links]
    result = _parse_search(data)
    assert result["generation_error"] == "truncated" and result["metrics"]["sources"] == 4
    first, second, document = result["offers"]
    assert first["url"] == str(httpx.URL(URL)) and len(first["origins"]) == 2
    assert second["url"].endswith("variant=2") and document["non_product"]
