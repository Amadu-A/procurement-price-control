# tests/test_kimi.py
"""Закрытые ответы платформы Kimi. Тесты не используют реальные ключи и сеть."""

import asyncio
import json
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
    "region": "Москва и Московская область",
}
URL = "https://арматура.рф/product/3?variant=1"
OFFER = {
    "supplier": "Продавец",
    "product_name": BOLT,
    "url": URL,
    "price": "223.00",
    "currency": "RUB",
    "unit": "шт",
    "relation": "exact",
    "differences": [],
    "evidence": "223 руб/шт.",
}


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
        kimi_max_output_tokens=4096,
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
        assert json.loads(body.pop("input")) == ITEM
        fmt = body.pop("text")["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"]
        offer = fmt["schema"]["properties"]["offers"]["items"]
        assert {"url", "product_name", "price", "unit", "evidence"} <= set(offer["required"])
        assert body == dict(
            model="kimi-k3.1-pro",
            reasoning={"effort": "low"},
            stream=False,
            max_output_tokens=4096,
            tools=[dict(type="web_search")],
            include=["web_search_call.action.sources"],
            instructions=PROMPT,
        )
        source = httpx.URL(URL).copy_add_param("utm_source", "campaign")
        return httpx.Response(200, json=response(OFFER, source=str(source)))

    result = await client(handler).search(ITEM)
    assert requests == [("GET", "/v1/users/me/balance"), ("POST", "/v1/responses")]
    assert result["offers"][0]["price"] == "223.00"
    assert result["offers"][0]["url"] == str(httpx.URL(URL))
    assert result["metrics"] == dict(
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
        response(
            dict(OFFER, price="0"),
            dict(OFFER, price="223–250"),
            dict(OFFER, price="233.98", unit="кг"),
            dict(OFFER, price="5002", unit="уп.", pack_quantity="20", pack_unit="кг"),
            dict(OFFER, price=None, reason="Уточнить"),
        )
    )
    assert [o["price"] for o in result["offers"]] == ["233.98", "5002", None]
    assert result["metrics"]["rejected"] == 2
    assert result["errors"]
    assert _parse_search(response())["offers"] == []


@pytest.mark.parametrize(
    "price", ["01e10", "1,5", 1, True, "-1.10", "от 250", "0", "NaN", "Infinity", "9" * 20]
)
def test_bad_price(price):
    with pytest.raises(KimiError) as error:
        _parse_search(response(dict(OFFER, price=price)))
    assert error.value.code == "schema"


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
    with pytest.raises(KimiError) as error:
        _parse_search(response(dict(OFFER, url=link)))
    assert error.value.code == "no_verified_urls"


@pytest.mark.parametrize(
    ("variant", "code"),
    [
        ("no_call", "no_search"),
        ("no_sources", "no_sources"),
        ("failed", "search_failed"),
        ("malformed", "json"),
        ("missing_message", "no_message"),
        ("partial", "truncated"),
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
    if variant == "partial":
        data["status"] = "incomplete"
    if variant == "refusal":
        message["type"] = "refusal"
    if variant == "invalid":
        data["status"] = "in_progress"
    if variant == "broken":
        message["text"] = '{"offers":42}'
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
