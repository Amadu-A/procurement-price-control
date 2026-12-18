# tests/test_diagnose_petrovich.py
"""Офлайн-проверка диагностики без подключения к магазину и Grid."""

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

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


def entry(method, request_id="1", **kw):
    message = dict(method="Network." + method, params=dict(requestId=request_id, **kw))
    return {"message": json.dumps({"message": message})}


def test_driver_redirects_and_failures():
    events = d.Events()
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
    assert not events.items[1]["automatic"] and events.items[2]["automatic"]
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


@pytest.fixture
def clock(monkeypatch):
    now = 100.0

    def advance(seconds):
        nonlocal now
        assert seconds >= 0
        now += seconds

    timer = SimpleNamespace(monotonic=lambda: now, time=d.time.time, sleep=advance)
    monkeypatch.setattr(d, "time", timer)
    return timer


@pytest.mark.parametrize("timeout", [False, True])
def test_one_navigation_even_on_denial(timeout, clock):
    seen = []
    events = d.Events()
    result = {}

    def navigate():
        seen.append("goto")
        events.add("document", d.TARGET, status=401)
        if timeout:
            raise TimeoutError

    def wait(seconds):
        seen.append(seconds)
        clock.sleep(seconds)

    d.observe(result, events, navigate, snapshot, wait, lambda: seen.append("screen"), lambda: None)
    assert seen == ["goto", 10, "screen"] and result["navigation_count"] == 1
    assert result["wait_s"] == result["wait_seconds"] == 10
    assert ("navigation_error" in result) == timeout
    assert not result["after"]["loaded"] and result["dom"]["access_denied"]


def local_args():
    return SimpleNamespace(
        wait_seconds=15, grid=False, headless=False, binary="demo", chromedriver="demo"
    )


def network_log(resource, url, status, method="GET"):
    request = entry(
        "requestWillBeSent", url, request=dict(url=url, method=method), type=resource, frameId="A"
    )
    response = (
        entry("loadingFailed", url, errorText="net::ERR_NAME_NOT_RESOLVED")
        if status is None
        else entry("responseReceived", url, type=resource, response=dict(url=url, status=status))
    )
    return [request, response]


@pytest.mark.parametrize("case", ["denied", "dns", "empty", "products"])
def test_local_selenium_observation(tmp_path, monkeypatch, clock, case):
    driver = MagicMock(window_handles=["tab"], capabilities={})
    driver.get_screenshot_as_png.return_value = b"screen"
    status = {"denied": 401, "dns": None}.get(case, 200)
    logs, reads = [], []

    @contextmanager
    def session(args):
        assert not args.grid and not args.headless
        try:
            yield driver
        finally:
            driver.quit()

    def navigate(url):
        driver.get_log.assert_any_call("performance")
        clock.sleep(2)
        logs.extend(network_log("Document", url, status))
        if case == "dns":
            raise RuntimeError("net::ERR_NAME_NOT_RESOLVED")
        if case == "denied":
            base = "https://petrovich.ru/__qrator/"
            logs.extend(network_log("Script", base + "qauth.js", 200))
            logs.extend(network_log("XHR", base + "validate?token=do-not-log", 403, "POST"))

    def get_log(kind):
        if kind != "performance":
            return []
        batch = logs.copy()
        logs.clear()
        return batch

    def read(_):
        reads.append(clock.monotonic())
        # Чтение и разбор входят в интервал наблюдения, а не сдвигают следующий замер.
        clock.sleep(0.25)
        if case == "products" and len(reads) == 3:
            fixture = Path(__file__).parent / "fixtures" / "petrovich" / "603758.html"
            data = snapshot([fixture.read_text(encoding="utf-8")])
            return dict(
                data, roots=1, count=1, visible=1, cities=["Санкт-Петербург"], text="", notice=""
            )
        return dict(snapshot(), roots=0, count=0, visible=0)

    monkeypatch.setattr(d, "chrome", session)
    driver.get.side_effect = navigate
    driver.get_log.side_effect = get_log
    driver.execute_script.side_effect = read
    result, events = {}, d.Events()
    path = tmp_path / "screen.png"
    d.selenium_case(local_args(), result, events, path)

    driver.set_page_load_timeout.assert_called_once_with(30)
    driver.get.assert_called_once_with(d.TARGET)
    driver.quit.assert_called_once()
    assert path.read_bytes() == b"screen" and result["navigation_count"] == 1
    assert result["navigation_s"] == 2 and result["wait_s"] == result["wait_seconds"] == 15
    assert reads == [102, 112, 117]
    assert [result[k]["since_navigation_s"] for k in ("dom", "at_10s", "after")] == [0, 10, 15]
    assert not result["at_10s"]["loaded"]
    after = result["after"]
    assert after["loaded"] == (case == "products")
    assert events.items[0]["main"] and events.items[0]["status"] == status
    assert "do-not-log" not in json.dumps([events.items, result])
    if case == "denied":
        assert [(e["type"], e["status"]) for e in events.items] == [
            ("document", 401),
            ("script", 200),
            ("xhr", 403),
        ]
        assert events.items[-1]["path"] == "/__qrator/validate"
    elif case == "dns":
        assert (
            result["navigation_error"] == events.items[0]["error"] == "net::ERR_NAME_NOT_RESOLVED"
        )
    elif case == "empty":
        assert after["access_denied"] and after["unique_codes"] == 0
    else:
        assert after["unique_codes"] == after["analysis"]["parsed"] == 1
        assert after["analysis"]["moscow"]["status"] == "rejected"
        assert after["analysis"]["examples"][0]["code"] == "603758"


def test_local_chrome_quits_on_error(monkeypatch):
    # Проверяем настоящий finally менеджера chrome без зависимости от установки Selenium.
    webdriver = MagicMock()
    driver = webdriver.Chrome.return_value
    monkeypatch.setitem(sys.modules, "selenium", SimpleNamespace(webdriver=webdriver))
    monkeypatch.setitem(sys.modules, "selenium.webdriver.chrome.service", MagicMock())
    with pytest.raises(RuntimeError, match="Сбой"):
        with d.chrome(local_args()) as session:
            assert session is driver
            raise RuntimeError("Сбой")
    driver.quit.assert_called_once()
    webdriver.Remote.assert_not_called()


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


def test_minimal_fragment():
    markup = """<div data-item-code="1" onclick="do-not-log">
        <a data-test="product-link" href="/product/1/?token=do-not-log">Кран</a>
        <script>do-not-log</script><img src="do-not-log">
        <input value="do-not-log"><!--do-not-log--></div>"""
    excerpt = d.excerpt(snapshot([markup]))
    assert 'href="/product/1/"' in excerpt and 'data-item-code="1"' in excerpt
    assert "Кран" in excerpt and "do-not-log" not in excerpt
    error = dict(snapshot(), text="Доступ запрещён <term> 192.0.2.1 token=do-not-log")
    excerpt = d.excerpt(error)
    assert "Доступ запрещён &lt;term&gt;" in excerpt and "do-not-log" not in excerpt
    assert "192.0.2.1" not in excerpt


@pytest.mark.parametrize("wait", [None, 15])
def test_cli_measurements(tmp_path, monkeypatch, clock, wait):
    args = ["diagnose", "--driver", "selenium", "--binary", "demo", "--chromedriver", "demo"]
    if wait:
        args.extend(["--wait-seconds", str(wait)])
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(d, "OUTPUT", tmp_path)

    def scenario(args, result, events, path):
        def navigate():
            events.add("document", d.TARGET, status=401, main=True)
            events.add("xhr", "https://petrovich.ru/__qrator/validate?token=do-not-log", status=403)

        d.observe(
            result,
            events,
            navigate,
            snapshot,
            clock.sleep,
            lambda: None,
            lambda: None,
            args.wait_seconds,
            path.with_name("fragment.html"),
        )

    monkeypatch.setattr(d, "selenium_case", scenario)
    assert d.main() == 0
    report = next(tmp_path.glob("*/result.json"))
    result = json.loads(report.read_bytes())
    assert result["wait_s"] == (wait or 10)
    assert ("at_10s" in result) == bool(wait)
    assert result["qrator"]["observed"] and result["qrator"]["statuses"] == [403]
    assert report.with_name("fragment.html").is_file()
    assert "do-not-log" not in report.with_name("events.json").read_text(encoding="utf-8")
