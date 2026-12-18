# tests/test_diagnose_petrovich.py
"""Офлайн-проверка диагностики без подключения к магазину и Grid."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import diagnose_petrovich as d


def test_playwright_privacy():
    events = d.Events()
    req = SimpleNamespace(resource_type="document", method="GET", url=d.TARGET)
    r = SimpleNamespace(
        request=req,
        url=d.TARGET + "?token=do-not-log",
        status=401,
        headers={
            "Authorization": "do-not-log",
            "Set-Cookie": "id=do-not-log",
            "Content-Type": "text/html; charset=UTF-8",
            "WWW-Authenticate": "do-not-log",
            "X-Request-Id": "ab12cd34",
            "Retry-After": "60",
        },
    )
    events.response(r)
    events.console("error", "Failed to load do-not-log", "https://cdn.p-static.ru/auth/do-not-log")
    doc, console = events.items
    assert doc["status"] == 401 and doc["main"] and doc["www_authenticate"]
    assert doc["x-request-id"] == "ab12cd34" and doc["content_type"] == "text/html"
    assert doc["retry_after"] == "60" and doc["path"] == "/catalog/12106/"
    assert console["scope"] == "site_static"
    assert "do-not-log" not in json.dumps(events.items)
    assert d.address("https://petrovich.ru.example.org/")["scope"] == "third_party"


def test_finished_xhr():
    class Req:
        resource_type = "xhr"
        method = "GET"

    events = d.Events()
    req = Req()
    r = SimpleNamespace(
        request=req,
        url=d.TARGET,
        status=403,
        headers={"content-length": "23"},
        body=lambda: b"forbidden do-not-log",
    )
    events.response(r)
    events.finished(req)
    assert events.items[0]["indicators"] == ["forbidden"]
    assert "do-not-log" not in json.dumps(events.items)


def test_driver_redirects_and_failures():
    events = d.Events()

    def entry(method, **kw):
        return {
            "message": json.dumps(
                {"message": {"method": "Network." + method, "params": dict(requestId="1", **kw)}}
            )
        }

    d.Performance(events).consume(
        [
            entry(
                "requestWillBeSent",
                request=dict(url=d.TARGET, method="GET"),
                timestamp=1,
                wallTime=events.wall + 1,
                type="Document",
                frameId="A",
            ),
            {"message": "invalid"},
            entry(
                "requestWillBeSent",
                request=dict(url=d.TARGET + "?q=a", method="GET"),
                redirectResponse=dict(status=302, url=d.TARGET),
                type="Document",
                frameId="A",
                timestamp=2,
            ),
            entry(
                "responseReceived",
                response=dict(url=d.TARGET, status=401),
                timestamp=3,
                type="Document",
            ),
            entry("requestWillBeSent", request=dict(url=d.TARGET + "xhr"), type="XHR", timestamp=4),
            entry(
                "responseReceived",
                response=dict(url=d.TARGET + "xhr", status=403),
                timestamp=5,
                type="XHR",
            ),
            entry(
                "requestWillBeSent",
                request=dict(url=d.TARGET + "site.js"),
                type="Script",
                timestamp=6,
            ),
            entry("loadingFailed", timestamp=7, errorText="net::ERR_NAME_NOT_RESOLVED"),
        ]
    )
    assert [r["status"] for r in events.items] == [None, 302, 401, 403, None]
    assert events.items[2]["main"] and events.items[3]["t"] == 5
    assert events.items[-1]["error"] == "net::ERR_NAME_NOT_RESOLVED"


def snapshot(cards=None):
    return dict(
        cards=cards or [],
        cities=["Псков"],
        title="Каталог",
        url=d.TARGET,
        text="Доступ запрещён",
        notice="Доступ запрещён",
        busy=False,
        captcha=False,
        pagination="",
        visible_codes=["603758"] if cards else [],
        codes=["603758"] if cards else [],
    )


def test_offline_prices_and_region():
    card = (Path(__file__).parent / "fixtures" / "petrovich" / "603758.html").read_text(
        encoding="utf-8"
    )
    summary = d.summarize(snapshot([card]))
    assert summary["loaded"] and "cards" not in summary
    info = summary["analysis"]
    assert info["parsed"] == 1 and info["moscow"]["status"] == "rejected"
    item = info["examples"][0]
    assert item["code"] == "603758" and item["retail"] == "517.00" and item["gold"] == "502.00"
    assert len(item["param"]) == 7 and not item["missing"]


@pytest.mark.parametrize("timeout", [False, True])
def test_one_navigation_even_on_denial(timeout):
    seen = []
    events = d.Events()
    result = {}

    def navigate():
        seen.append("goto")
        events.add("document", d.TARGET, status=401)
        if timeout:
            raise TimeoutError

    d.observe(
        result, events, navigate, snapshot, seen.append, lambda: seen.append("screen"), lambda: None
    )
    assert seen == ["goto", 10, "screen"] and result["navigation_count"] == 1
    assert ("navigation_error" in result) == timeout
    assert not result["after"]["loaded"] and result["dom"]["access_denied"]


def test_temporary_denial():
    assert d.access_denied("Доступ временно\nограничен")
    assert d.access_denied("Доступ к сайту временно ограничен")
    assert not d.access_denied("Доступ открыт")


def test_unanswered_requests():
    class Req:
        resource_type = "fetch"
        url = d.TARGET + "?s=test-secret"
        method = "POST"

    events = d.Events()
    events.requested(Req())
    events.close_pending()
    tracker = d.Performance(events)
    tracker.consume(
        [
            {
                "message": json.dumps(
                    {
                        "message": {
                            "method": "Network.requestWillBeSent",
                            "params": dict(
                                requestId="x", request=dict(url=Req.url, method="POST"), type="XHR"
                            ),
                        }
                    }
                )
            }
        ]
    )
    tracker.close_pending()
    assert [x["type"] for x in events.items] == ["fetch", "xhr"]
    assert all(x["status"] is None and x["pending"] for x in events.items)
    assert "test-secret" not in json.dumps(events.items)
