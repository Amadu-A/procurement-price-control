# scripts/diagnose_petrovich.py
"""Один прямой переход на раздел «Петровича». Диагностика не запускает сбор каталога."""

import argparse
import json
import os
import platform
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import unquote, urlsplit

from lxml import html

from app.application.source_ports import SourceFormatError
from app.infrastructure.sources import petrovich as parser

TARGET = "https://petrovich.ru/catalog/12106/"
OUTPUT = Path(".tmp/reports/petrovich-diagnostics")
TYPES = {"document", "script", "xhr", "fetch"}
FAIL = re.compile(r"(?:net::)?ERR_[A-Z0-9_]+|NS_ERROR_[A-Z_]+|TimeoutError")
# Подсчёт DOM не инициирует кликов, прокрутки, ожидания селекторов или переходов.
DOM = r"""() => {
 const all=(root, selector)=>Array.from(root?.querySelectorAll(selector)||[]);
 const show=e=>!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
 const root=all(document,'#product-list-content');
 const cards=all(root[0],'[data-test="catalog-listing-item"][data-item-code]');
 const visible=cards.filter(show);
 const body=document.body?.innerText || '';
 const cities=all(document.querySelector('header')||document,
 '[data-test*="city"],[data-test*="region"],[data-test*="location"],[class*="city-name"],[class*="city-select"]')
 .filter(show).map(e=>e.innerText?.trim()).filter(t=>t && t.length<100);
 const pages=document.querySelector('#catalog-pagination');
 const links=all(document,'a[href*="/product/"]').filter(show);
 const codes=items=>[...new Set(items.map(n=>n.getAttribute('data-item-code')).filter(c=>/^\d+$/.test(c)))];
 return {
  title: document.title,url: location.href,language:navigator.language,stage:document.readyState,
  roots:root.length,count:cards.length,visible:visible.length,codes:codes(cards),visible_codes:codes(visible),
  visible_links:links.length,cities:[...new Set(cities)],pagination:pages?.outerHTML||'',
  cards: cards.map(c=>c.outerHTML),busy:!!root[0]&&(root[0].getAttribute('aria-busy')==='true' ||
    all(root[0],'[aria-busy="true"],[data-test="loader"],.ptui_loadable-content__loader,.ptui_spinner').some(show)),
  login_form:all(document,'input[type=password],form[action*="login"],[data-test="login-form"]').some(show),
  captcha:all(document,'[data-test="captcha"],iframe[src*="captcha"],#captcha,form[action*="captcha"]').some(show),
  text:(visible.length? (visible[0].innerText||'') :
   links.length? (links[0].parentElement.innerText||'') :body).slice(0,1000),
  notice:body.slice(0,2500),empty:false,children:false
 };
}"""


def address(url: str) -> dict:
    """События хранят только адрес узла и очищенный путь."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return dict(host=None, path=None, scope="browser")
        host = parts.hostname
        path = unquote(parts.path).split("?", 1)[0].split("#", 1)[0]
    except (ValueError, TypeError):
        return dict(host=None, path=None, scope="invalid")
    path = re.sub(r"(?i)(/(?:token|auth|session|secret|signature|key)/)[^/]+", r"\1…", path)
    path = re.sub(r"[^/]*[@=;:\\\s][^/]*|[a-zA-Z0-9_-]{24,}|[0-9]{10,}", "…", path)
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        host = "…"
    scope = "site" if host == "petrovich.ru" or host.endswith(".petrovich.ru") else "third_party"
    if host == "p-static.ru" or host.endswith(".p-static.ru"):
        scope = "site_static"
    return dict(scheme=parts.scheme, host=host, path=path[:300], scope=scope)


def clean(text: str) -> str:
    """Только короткий фрагмент для отчёта, без контактов, параметров и реквизитов сессии."""
    text = re.sub(r"(?i)https?://\S+|[^\s@]+@[^\s@]+|[^\s?]*\?\S+", "…", text)
    text = re.sub(
        r"(?i)(?:authorization|bearer|cookie|token|password|session|secret|api.key)\b[^\n]*",
        "…",
        text,
    )
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:\+?\d[ ()-]*){10,}|[\w-]{25,}", "…", text)
    return " ".join(text.split())[:450]


def headers(fields: dict) -> dict:
    selected = {k.lower(): str(v) for k, v in fields.items()}
    result = dict(www_authenticate="www-authenticate" in selected)
    mime = selected.get("content-type", "").split(";")[0].strip()
    if re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
        result["content_type"] = mime
    retry = selected.get("retry-after", "")
    if re.fullmatch(r"\d{1,10}|[A-Za-z]{3}, \d{1,2} [A-Za-z]{3} \d{4} \d\d:\d\d:\d\d GMT", retry):
        result["retry_after"] = retry
    for name in ("x-request-id", "x-correlation-id", "cf-ray", "x-trace-id"):
        if re.fullmatch("[a-fA-F0-9-]{6,64}(?:-[A-Z]{3})?", selected.get(name, "")):
            result[name] = selected[name]
    return result


def error_name(value) -> str:
    match = FAIL.search(str(value))
    return (
        match[0]
        if match
        else type(value).__name__
        if isinstance(value, Exception)
        else "network_error"
    )


def offline(data: dict) -> dict:
    """Парсер получает только уже считанные карточки и пагинацию, без доступа к странице."""
    category = parser.Category(
        "12106", "Трубы профильные стальные", TARGET, ("Трубы профильные стальные",)
    )
    goods = {}
    issues = Counter()
    valid = 0
    for fragment in data["cards"]:
        try:
            v = parser.item(html.fromstring(fragment))
        except (ValueError, SourceFormatError) as exc:
            issues[clean(str(exc))] += 1
            continue
        valid += 1
        for key in ("name", "unit_label", "unit"):
            if v.get(key):
                v[key] = clean(v[key])
        v["param"] = [
            {k: clean(x) if isinstance(x, str) else x for k, x in param.items()}
            for param in v["param"]
        ]
        goods.setdefault(v["code"], v)
    try:
        status, _, items = parser.extract(data, category, 1, "Москва", set())
        full = dict(status=status, count=len(items))
    except (SourceFormatError, parser.Stop, ValueError) as exc:
        full = dict(status="rejected", reason=clean(str(exc)), count=0)
    samples = list(goods.values())[:3]
    for sample in samples:
        sample["missing"] = [
            key for key in ("name", "url", "unit", "retail", "gold", "param") if not sample.get(key)
        ]
    return dict(
        parsed=valid,
        unique_parsed=len(goods),
        errors=dict(issues),
        moscow=full,
        with_retail=sum(bool(v["retail"]) for v in goods.values()),
        with_gold=sum(bool(v["gold"]) for v in goods.values()),
        examples=samples,
    )


def access_denied(text: str) -> bool:
    """Применяется и к уже сохранённому фрагменту без повторной загрузки страницы."""
    return bool(
        re.search(
            r"доступ (?:к .{0,80} )?(?:временно )?(?:ограничен|запрещ[её]н|заблокирован)\b"
            r"|access denied|forbidden|ваш (?:запрос|ip).{0,40}заблокирован",
            " ".join(text.split()),
            re.I,
        )
    )


def summarize(data: dict) -> dict:
    try:
        info = offline(data)
    except Exception as exc:
        info = {"error": error_name(exc)}
    note = data.pop("notice")
    text = data.pop("text")
    data.pop("cards")
    data["pagination"] = bool(data["pagination"])
    data["cities"] = [clean(x) for x in data["cities"]]
    data["url"] = address(data["url"])
    data["title"] = clean(data["title"])
    screen = data["title"] + "\n" + note
    data["fragment"] = clean(text)
    data["access_denied"] = access_denied(screen)
    data["captcha"] |= bool(
        re.search(
            r"captcha|подтвердите,? что вы (?:не робот|человек)|введите код с картинки|проверка безопасности",
            screen,
            re.I,
        )
    )
    data["login_required"] = bool(
        re.search(
            r"требуется (?:вход|авторизация)|необходимо авторизоваться|войдите, чтобы продолжить",
            screen,
            re.I,
        )
    )
    data["unique_codes"] = len(data["codes"])
    data["loaded"] = bool(data["visible_codes"])
    data["analysis"] = info
    return data


class Events:
    """Журнал не принимает тела запросов и полные заголовки."""

    def __init__(self):
        self.items = []
        self.denied = {}
        self.unanswered = {}
        self.start = time.monotonic()
        self.wall = time.time()

    def elapsed(self):
        return round(time.monotonic() - self.start, 3)

    def add(self, kind, url="", *, at=None, status=None, fields=None, **extra):
        value = dict(
            t=self.elapsed() if at is None else round(max(0, at), 3),
            type=kind,
            **address(url),
            status=status,
            **extra,
        )
        if fields is not None:
            value.update(headers(fields))
        self.items.append(value)
        return value

    @staticmethod
    def main_document(req):
        if req.resource_type != "document":
            return False
        try:
            frame = req.frame
            return frame == frame.page.main_frame
        except Exception:
            return req.url == TARGET

    def requested(self, req):
        if req.resource_type in TYPES:
            self.unanswered[req] = self.elapsed()

    def close_pending(self):
        for req, at in self.unanswered.items():
            self.add(
                req.resource_type,
                req.url,
                at=at,
                method=req.method,
                main=self.main_document(req),
                pending=True,
            )
        self.unanswered.clear()

    def response(self, r):
        req = r.request
        self.unanswered.pop(req, None)
        typ = req.resource_type
        if typ in TYPES or r.status == 429:
            entry = self.add(
                typ,
                r.url,
                status=r.status,
                fields=r.headers,
                method=req.method,
                main=self.main_document(req),
            )

            if typ in ("xhr", "fetch") and entry["scope"] == "site" and r.status == 403:
                self.denied[req] = (r, entry)

    def finished(self, req):
        # Только уже загруженный ответ. В журнал идут признаки, без тела и значений полей.
        pair = self.denied.pop(req, None)
        if not pair:
            return
        response, entry = pair
        try:
            if not 0 < int(response.headers.get("content-length", "0")) <= 65536:
                return
            body = response.body()[:65536].decode("utf-8", "ignore").casefold()
            entry["indicators"] = [
                word
                for word in (
                    "access denied",
                    "forbidden",
                    "captcha",
                    "unauthorized",
                    "authentication required",
                    "доступ ограничен",
                    "доступ запрещен",
                )
                if word in body
            ]
        except Exception as exc:
            entry["read_error"] = error_name(exc)

    def failed(self, req):
        self.unanswered.pop(req, None)
        if req.resource_type in TYPES:
            self.add(
                req.resource_type,
                req.url,
                error=error_name(req.failure),
                method=req.method,
                main=self.main_document(req),
            )

    def console(self, level, message, url="", at=None):
        # Аргументы консоли могут содержать данные пользователя.
        category = next(
            (
                k
                for k in (
                    "CORS",
                    "Content Security Policy",
                    "Failed to load",
                    "TypeError",
                    "SyntaxError",
                    "ReferenceError",
                    "Uncaught",
                )
                if k.lower() in message.lower()
            ),
            None,
        )
        self.add("console", url, at=at, level=level, category=category or error_name(message))


class Performance:
    """События Network из журнала ChromeDriver, без управления сетевым обменом."""

    def __init__(self, events):
        self.events = events
        self.pending = {}
        self.offset = None
        self.frame = None

    def consume(self, records):
        for record in records:
            try:
                self.consume_one(record)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                self.events.add("log_error", error=error_name(exc))

    def consume_one(self, record):
        payload = json.loads(record["message"])["message"]
        method = payload["method"]
        p = payload["params"]
        key = p.get("requestId")
        typ = p.get("type", "").lower()
        if "timestamp" in p and "wallTime" in p and self.offset is None:
            self.offset = p["wallTime"] - p["timestamp"] - self.events.wall
        at = p["timestamp"] + self.offset if "timestamp" in p and self.offset is not None else None
        if method == "Network.requestWillBeSent":
            if "redirectResponse" in p:
                self.response(key, p["redirectResponse"], at)
            req = p["request"]
            if self.frame is None and typ == "document" and req["url"] == TARGET:
                self.frame = p.get("frameId")
            self.pending[key] = dict(
                type=typ,
                at=at,
                url=req["url"],
                method=req.get("method"),
                main=typ == "document" and self.frame == p.get("frameId"),
            )
        elif method == "Network.responseReceived":
            self.response(key, p["response"], at, typ)
        elif method == "Network.loadingFailed":
            src = self.pending.pop(key, {})
            if src.get("type") in TYPES:
                self.events.add(
                    src["type"],
                    src["url"],
                    at=at,
                    main=src["main"],
                    method=src["method"],
                    error=error_name(p.get("errorText")),
                )
        elif method == "Network.loadingFinished":
            self.pending.pop(key, None)

    def close_pending(self):
        for src in self.pending.values():
            if src["type"] in TYPES and not src.get("answered"):
                self.events.add(
                    src["type"],
                    src["url"],
                    at=src["at"],
                    method=src["method"],
                    main=src["main"],
                    pending=True,
                )
        self.pending.clear()

    def response(self, key, r, at, typ=None):
        src = self.pending.get(key, {})
        src["answered"] = True
        typ = typ or src.get("type")
        if typ in TYPES or r.get("status") == 429:
            self.events.add(
                typ or "unknown",
                r["url"],
                at=at,
                status=r["status"],
                fields=r.get("headers", {}),
                method=src.get("method"),
                main=src.get("main"),
            )


def package(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def take(result, events, label, read):
    try:
        at = events.elapsed()
        data = read()
        result[label] = {"at": at, **summarize(data)}
    except Exception as exc:
        result[label] = {"at": events.elapsed(), "error": error_name(exc)}


def observe(result, events, navigate, read, wait, screenshot, collect):
    """Ровно один переход. Даже при отказе документ получает полное время наблюдения."""
    start = events.elapsed()
    result["launch_s"] = start
    result["navigation_count"] = 1
    try:
        navigate()
    except Exception as exc:
        result["navigation_error"] = error_name(exc)
    entered = events.elapsed()
    result["navigation_s"] = round(entered - start, 3)
    take(result, events, "dom", read)
    collect()
    waiting = events.elapsed()
    wait(10)
    result["wait_s"] = round(events.elapsed() - waiting, 3)
    take(result, events, "after", read)
    collect()
    try:
        screenshot()
        result["screenshot"] = True
    except Exception as exc:
        result["screenshot_error"] = error_name(exc)
    collect()


def playwright_case(args, result, events, path):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=args.binary, headless=args.headless, timeout=30000
        )
        try:
            result["browser"] = browser.version
            context = browser.new_context()
            page = context.new_page()
            if len(context.pages) != 1:
                raise RuntimeError("Нарушена изоляция сессии")
            page.on("request", events.requested)
            page.on("response", events.response)
            page.on("requestfailed", events.failed)
            page.on("requestfinished", events.finished)
            page.on("pageerror", lambda e: events.add("pageerror", page.url, error=error_name(e)))
            page.on(
                "console",
                lambda msg: events.console(msg.type, msg.text, msg.location.get("url", "")),
            )
            observe(
                result,
                events,
                lambda: page.goto(TARGET, wait_until="domcontentloaded", timeout=30000),
                lambda: page.evaluate(DOM),
                lambda delay: page.wait_for_timeout(delay * 1000),
                lambda: page.screenshot(path=str(path), timeout=5000),
                lambda: None,
            )
        finally:
            events.close_pending()
            browser.close()


@contextmanager
def chrome(args):
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    options = webdriver.ChromeOptions()
    options.page_load_strategy = "eager"
    options.set_capability("goog:loggingPrefs", {"performance": "ALL", "browser": "ALL"})
    if args.headless:
        options.add_argument("--headless")
    if args.grid:
        endpoint = os.environ["SUPPLIER_BROWSER_URL"]
        session = webdriver.Remote(command_executor=endpoint, options=options)
    else:
        options.binary_location = args.binary
        session = webdriver.Chrome(
            options=options, service=Service(executable_path=args.chromedriver)
        )
    try:
        yield session
    finally:
        session.quit()


def selenium_case(args, result, events, path):
    with chrome(args) as driver:
        driver.set_page_load_timeout(30)
        driver.set_script_timeout(5)
        if len(driver.window_handles) != 1:
            raise RuntimeError("Нарушена изоляция сессии")
        caps = driver.capabilities
        result.update(
            browser=caps.get("browserVersion"),
            chromedriver=(caps.get("chrome", {}).get("chromedriverVersion") or "").split(" ")[0]
            or None,
        )
        # Remote WebDriver может не регистрировать расширение Chromium автоматически.
        if not hasattr(driver, "get_log") and hasattr(driver.command_executor, "add_command"):
            driver.command_executor.add_command("getLog", "POST", "/session/$sessionId/se/log")
        tracker = Performance(events)

        def collect():
            for kind in ("performance", "browser"):
                try:
                    if hasattr(driver, "get_log"):
                        logs = driver.get_log(kind)
                    else:
                        logs = driver.execute("getLog", {"type": kind})["value"]
                    result.pop(kind + "_log_error", None)
                    if kind == "performance":
                        tracker.consume(logs)
                    else:
                        for msg in logs:
                            events.console(
                                msg["level"],
                                msg["message"],
                                at=msg["timestamp"] / 1000 - events.wall,
                            )
                except Exception as exc:
                    result[kind + "_log_error"] = type(exc).__name__

        collect()
        observe(
            result,
            events,
            lambda: driver.get(TARGET),
            lambda: driver.execute_script("return (" + DOM + ")()"),
            time.sleep,
            lambda: path.write_bytes(driver.get_screenshot_as_png()),
            collect,
        )
        tracker.close_pending()


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    parser_cli = argparse.ArgumentParser(description=__doc__)
    parser_cli.add_argument("--driver", choices=("playwright", "selenium"), required=True)
    parser_cli.add_argument(
        "--grid", action="store_true", help="Использовать существующий Selenium Grid проекта"
    )
    parser_cli.add_argument("--headless", action="store_true")
    parser_cli.add_argument("--binary", help="Путь к локальному Chrome или Chromium")
    parser_cli.add_argument("--chromedriver", help="Путь к локальному ChromeDriver")
    args = parser_cli.parse_args()
    if args.grid and (args.driver != "selenium" or args.binary or args.chromedriver):
        parser_cli.error("Для Grid укажите только --driver selenium --grid")
    if not args.grid and (not args.binary or args.driver == "selenium" and not args.chromedriver):
        parser_cli.error("Укажите --binary и для локального Selenium также --chromedriver")
    stamp = datetime.now(UTC)
    out = OUTPUT / (
        platform.system().lower() + "-" + args.driver + "-" + stamp.strftime("%Y%m%dT%H%M%SZ")
    )
    out.mkdir(parents=True, exist_ok=False)
    result = dict(
        started_utc=stamp.isoformat(),
        target=TARGET,
        host=platform.node(),
        os=platform.platform(),
        python=platform.python_version(),
        driver=args.driver,
        grid=args.grid,
        headless=args.headless,
        playwright=package("playwright"),
        selenium=package("selenium"),
        navigation_count=0,
    )
    events = Events()
    try:
        scenario = playwright_case if args.driver == "playwright" else selenium_case
        scenario(args, result, events, out / "screen.png")
    except Exception as exc:
        result["runtime_error"] = error_name(exc)
        result["error_class"] = type(exc).__name__
        if result["navigation_count"] == 0:
            result["startup_detail"] = clean(str(exc).splitlines()[0]) if str(exc) else None
    finally:
        items = sorted(events.items, key=lambda x: x["t"])
        result["finished_utc"] = datetime.now(UTC).isoformat()
        result["documents"] = [e for e in items if e["type"] == "document" and e.get("main", True)]
        result["denials"] = [e for e in items if e["status"] in (401, 403, 429)]
        result["total_s"] = events.elapsed()
        save(out / "events.json", items)
        save(out / "result.json", result)
        print(
            out.as_posix(),
            result.get("runtime_error"),
            result.get("navigation_count"),
            result.get("after", {}).get("count"),
        )
    return int("runtime_error" in result)


if __name__ == "__main__":
    raise SystemExit(main())
