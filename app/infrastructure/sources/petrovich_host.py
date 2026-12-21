# app/infrastructure/sources/petrovich_host.py
"""Выделенный браузер списков. Только локальный сокет, без произвольных URL и JS от worker."""

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import struct
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

from app.infrastructure.sources import petrovich as p
from app.infrastructure.sources.petrovich_egress import allowed_host, tunnel

RUNTIME = Path(".runtime/petrovich")
SOCKET = RUNTIME / "browser.sock"
GENERATION = RUNTIME.parent / "enabled"
CONTROL = ("12106", "12104", "94777250", "245635348")
_HOST = "moscow.petrovich.ru"
_PROFILE = re.compile(r"/user/v?[0-9]{1,2}(?:\.[0-9]{1,2})?/profile/?")
_HOME = r"""()=>{
    const text=(document.title+' '+(document.body?.innerText || '')).slice(0,3000);
    const cities=[...document.querySelectorAll('header [data-test*="city"],header [class*="city"],header [data-test*="location"]')]
      .filter(el=>el.getClientRects().length).map(el=>el.innerText?.trim());
    return {
        started:window.pet4Data?.session?.started===true,
        city:cities.includes('Москва'),
        blocked:/в доступе отказано|доступ (временно )?(ограничен|запрещ[её]н)|access denied|вы не робот|captcha/i.test(text)
          || [...document.querySelectorAll('iframe[src*="captcha"],#captcha')].some(el=>el.getClientRects().length)
    };
}"""


def is_profile(url, method, kind):
    u = urlsplit(url)
    return (
        method == "GET"
        and kind in {"xhr", "fetch"}
        and u.scheme == "https"
        and u.netloc == "api.petrovich.ru"
        and bool(_PROFILE.fullmatch(u.path))
    )


def permitted(url, resource, navigation):
    try:
        u = urlsplit(url)
        if u.scheme != "https" or not allowed_host(u.hostname or "") or u.netloc != u.hostname:
            return False
        if resource == "document":
            return u.hostname == _HOST and url in navigation
        return resource in {
            "xhr",
            "fetch",
            "script",
            "stylesheet",
            "image",
            "font",
            "other",
            "manifest",
        } and not u.path.startswith("/product/")
    except ValueError:
        return False


class Watch:
    def __init__(self, page, network):
        self.page = page
        self.network = network
        self.targets = {p.MOSCOW}
        self.pending: p.Stop | None = None
        self.confirmed = False

    def stop(self, why):
        if not self.network.stopped:
            self.network.stopped = p.Stop(why)

    def check(self):
        if self.network.stopped:
            raise self.network.stopped

    async def route(self, route):
        req = route.request
        try:
            top = req.resource_type == "document" and req.frame == self.page.main_frame
            if top and req.url not in self.targets:
                self.stop("Переход за пределы московского раздела")
            if (
                not self.network.stopped
                and permitted(req.url, req.resource_type, self.targets)
                and (top or req.resource_type != "document")
                and req.method in ({"GET"} if top else {"GET", "POST", "HEAD", "OPTIONS"})
            ):
                await route.continue_()
            else:
                await route.abort()
        except BrowserError:
            with suppress(BrowserError):
                await route.abort()

    def response(self, response):
        req = response.request
        code = response.status
        kind = req.resource_type
        self.network.report[str(code)] += 1
        if kind == "document":
            if response.url not in self.targets:
                self.stop("Сменился адрес документа каталога")
                return
            self.network.main_status = code
            if code == 401 and not self.pending and not self.confirmed and response.url == p.MOSCOW:
                self.pending = p.Stop.from_response(
                    "Петрович · HTTP 401 · главная страница", response
                )
                return
            if code == 200:
                self.pending = None
                self.network.document = p.response_details(response)
        if self.network.stopped or (
            code not in (401, 403, 429) and not (code == 503 and kind == "document")
        ):
            return
        if code == 401 and is_profile(req.url, req.method, kind):
            # Принимается только вместе с успешным документом, регионом и проверенным DOM.
            self.network.report["profile_401"] += 1
            return
        addr = urlsplit(req.url)
        path = addr.path if kind == "document" or addr.path == "/__qrator/validate" else ""
        refusal = p.Stop.from_response(
            f"HTTP {code} · {kind} · {req.method} {addr.hostname}{path}", response
        )
        if code != 503 or refusal.retry_at:
            self.network.stopped = refusal

    async def home(self):
        self.page.on("response", self.response)
        self.page.context.on("page", lambda _: self.stop("Открыта посторонняя вкладка"))
        await self.page.context.route("**/*", self.route)
        try:
            await self.page.goto(p.MOSCOW, wait_until="commit", timeout=30000)
        except BrowserError as exc:
            self.check()
            if self.pending:
                raise self.pending from None
            if isinstance(exc, p.BrowserTimeout):
                raise p.Stop("Таймаут открытия главной страницы в Chromium") from None
            raise p.Stop("Ошибка перехода на главную страницу в Chromium") from None
        end = monotonic() + 20
        while monotonic() < end:
            self.check()
            try:
                state = await self.page.evaluate(_HOME)
            except BrowserError:
                state = None
            self.check()
            if state and state["blocked"]:
                raise self.pending or self.network.page_denial(
                    "Проверка или запрет на главной странице"
                )
            if (
                state
                and state["started"]
                and state["city"]
                and self.network.main_status == 200
                and self.page.url == p.MOSCOW
                and not self.pending
            ):
                self.confirmed = True
                self.network.report["moscow_ready"] = 1
                return
            await asyncio.sleep(0.4)
        self.check()
        if self.pending:
            raise self.pending
        raise p.Stop("Не подтверждены Москва и анонимная сессия", self.network.main_status)


def profiles():
    # Snap допускает профиль в SNAP_USER_COMMON. У обычного Chromium — каталог проекта.
    path = Path.home() / "snap/chromium/common"
    base = path if str(shutil.which("chromium")).startswith("/snap/") else RUNTIME.resolve()
    return base / "procurement-price-control"


def owned_processes(directory):
    match = "--user-data-dir=" + str(directory)
    for cmd in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if cmd.stat().st_uid != os.getuid():
                continue
            args = cmd.read_bytes().replace(b"\0", b" ").decode(errors="replace").split()
            if (
                match in args
                and args
                and Path(args[0]).name in {"chrome", "chromium", "chromium-browser"}
            ):
                yield int(cmd.parent.name)
        except OSError:
            continue


async def discard(path):
    if (
        path.parent != profiles()
        or not re.fullmatch("run-[a-z0-9_]{8}", path.name)
        or path.is_symlink()
    ):
        return
    if not path.is_dir() or path.stat().st_uid != os.getuid():
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in owned_processes(path):
            with suppress(ProcessLookupError):
                os.kill(pid, sig)
        for _ in range(25):
            if not list(owned_processes(path)):
                await asyncio.to_thread(shutil.rmtree, path)
                return
            await asyncio.sleep(0.1)
    raise p.Stop("Не освобождён профиль предыдущего задания")


@asynccontextmanager
async def browser(network):
    base = profiles()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or os.getuid() == 0:
        raise p.Stop("Недопустимое окружение Chromium")
    profile = Path(tempfile.mkdtemp(prefix="run-", dir=base))
    proc = None
    try:
        async with tunnel() as gateway, async_playwright() as playwright:
            proc = await asyncio.create_subprocess_exec(
                "chromium",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
                "--user-data-dir=" + str(profile),
                "--disk-cache-dir=" + str(profile / "cache"),
                "--disk-cache-size=134217728",
                "--disable-quic",
                "--disable-background-networking",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--proxy-server=" + gateway,
                "--proxy-bypass-list=<-loopback>",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            active = profile / "DevToolsActivePort"
            async with asyncio.timeout(25):
                while not active.is_file() or len(active.read_text().splitlines()) < 2:
                    if proc.returncode is not None:
                        raise p.Stop("Chromium завершился до проверки готовности")
                    await asyncio.sleep(0.2)
                port, path = active.read_text().splitlines()[:2]
                if not port.isdigit() or not re.fullmatch(r"/devtools/browser/[a-f0-9-]+", path):
                    raise p.Stop("Некорректный локальный адрес Chromium")
                if proc.pid not in set(owned_processes(profile)):
                    raise p.Stop("Не подтверждён владелец профиля")
                client = await playwright.chromium.connect_over_cdp("ws://127.0.0.1:" + port + path)
            try:
                (context,) = client.contexts
                (page,) = context.pages
                if page.url != "about:blank":
                    raise p.Stop("Не получена изолированная вкладка")
                yield Watch(page, network)
            finally:
                with suppress(BrowserError, TimeoutError):
                    async with asyncio.timeout(5):
                        session = await client.new_browser_cdp_session()
                        await session.send("Browser.close")
                        await proc.wait()
    finally:
        if proc and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        await discard(profile)


class Catalog:
    def __init__(self, watch, categories, control=False):
        self.watch = watch
        self.cats = categories
        self.control = control
        self.previous = None
        self.crawl = p.Crawl(watch.network, "Москва", None)

    async def page(self, request):
        cat = self.cats[request["category"]]
        n = request["number"]
        target = request["target"]
        if not isinstance(n, int) or not 1 <= n <= 100000:
            raise p.Stop("Некорректный номер страницы")
        w = self.watch
        w.check()
        if not w.confirmed:
            raise p.Stop("Не подтверждена Москва")
        if target == "button":
            if self.previous != (cat.external_id, n - 1, "button"):
                raise p.Stop("Нельзя нажать кнопку без подтверждённой страницы")
            w.targets = {w.page.url, cat.url + f"?p={n - 1}"}
        else:
            if p.page_number(cat, target) != n:
                raise p.Stop("Не подтверждён адрес страницы")
            w.targets = {target}
            if n == 1:
                w.targets.add(cat.url + "?p=0")
            w.network.main_status = None
            w.network.document = {}
        await asyncio.sleep(2.1)
        w.check()
        state, following, items = await self.crawl.open(w.page, cat, n, target, set())
        w.check()
        if w.pending or w.network.main_status != 200 or w.page.url not in w.targets:
            raise p.Stop("Не подтверждён документ раздела", w.network.main_status)
        self.previous = (cat.external_id, n, following)
        result = dict(
            url=w.page.url, total=self.crawl.page_total, state=state, next=following, items=items
        )
        if self.control:
            result["evidence"] = await price_evidence(w.page)
        return result


async def price_evidence(page):
    """Только контрольный замер. Текст видимых цен и их оформления, без исходного HTML."""
    return await page.evaluate(r"""() => [...document.querySelectorAll(
      '#product-list-content [data-test="catalog-listing-item"][data-item-code]'
    )].slice(0,300).map(c=>({
      code:c.dataset.itemCode,
      prices:[...c.querySelectorAll('.price-r__text')].filter(s=>s.getClientRects().length)
        .slice(0,8).map(s=>{
          let crossed=false, node=s;
          while(node && node!==c){
            if(getComputedStyle(node).textDecorationLine.includes('line-through'))crossed=true;
            node=node.parentElement;
          }
          return {amount:s.innerText.trim().slice(0,30),size:getComputedStyle(s).fontSize,
            crossed,block:s.closest('[data-test*="price"]')?.getAttribute('data-test')};
        }),
      text:[...c.querySelectorAll('[class*="part_priceBlock"]')].map(b=>b.innerText.trim()).join(' ').slice(0,220)
    }))""")


async def reply(writer, **data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    writer.write(len(payload).to_bytes(4) + payload)
    await writer.drain()


async def receive(reader):
    async with asyncio.timeout(150):
        line = await reader.readline()
        if not line:
            return None
        return json.loads(line)


@asynccontextmanager
async def session_guard(lock):
    """Запрещает переключение установки на весь сеанс, в том числе контрольный."""
    import fcntl

    async with lock:
        with (RUNTIME.parent / "petrovich-deploy.lock").open("a") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise p.Stop("Идёт обновление службы Петровича") from exc
            yield


class Service:
    """Один владелец до закрытия соединения. Новая проверка готовности не открывает браузер."""

    def __init__(self):
        self.revision = GENERATION.read_text().strip() if GENERATION.is_file() else "test"
        meta, categories = p.registry()
        self.digest = meta["sha256"]
        self.categories = {c.external_id: p.moscow_category(c) for c in categories}
        self.lock = asyncio.Lock()
        self.tasks = set()

    async def run(self, reader, writer, control, network=None):
        network = network or p.Network(30)
        async with browser(network) as watch:
            await watch.home()
            await reply(writer, metrics=dict(network.report))
            network.report.clear()
            cats = {key: self.categories[key] for key in CONTROL} if control else self.categories
            catalog = Catalog(watch, cats, control)
            while request := await receive(reader):
                if request.get("action") != "page" or request.get("category") not in cats:
                    raise p.Stop("Запрос вне реестра")
                try:
                    result = await catalog.page(request)
                except p.SourceFormatError as e:
                    result = {"error": str(e), "format": True}
                except p.Stop:
                    raise
                except (BrowserError, p.SourceAccessError, TimeoutError) as e:
                    watch.check()
                    if watch.page.is_closed() or network.main_status in (401, 403, 429):
                        raise p.Stop("Прерван доступ к документу", network.main_status) from e
                    result = {"error": "Сбой перехода Chromium", "temporary": True}
                await reply(writer, metrics=dict(network.report), **result)
                network.report.clear()

    async def handle(self, reader, writer):
        network = p.Network(30)
        job = None
        self.tasks.add(asyncio.current_task())
        try:
            peer = writer.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12
            )
            _, uid, _ = struct.unpack("3i", peer)
            if uid not in {os.getuid(), 11001}:
                return
            first = await asyncio.wait_for(receive(reader), 5)
            if not first or first.get("version") != p.VERSION:
                raise p.Stop("Несовместимая версия браузерного обработчика")
            if first.get("action") in {"ready", "blank"}:
                if first["action"] == "blank":
                    if self.lock.locked():
                        raise p.Stop("Проверка вкладки невозможна во время обхода")
                    async with self.lock:
                        await check_blank()
                await reply(
                    writer,
                    ready=True,
                    registry=self.digest,
                    busy=self.lock.locked(),
                    revision=self.revision,
                )
                return
            control = uid == os.getuid() and first.get("owner") == "control"
            if first.get("action") != "open" or not (
                control
                or re.fullmatch(r"petrovich:[a-f0-9]{32}:[a-f0-9]{32}", first.get("owner") or "")
            ):
                raise p.Stop("Неизвестная сессия")
            if self.lock.locked():
                raise p.Stop("Сессия Петровича уже занята")
            if not control:
                job = first["owner"].split(":")[1]
            async with session_guard(self.lock):
                task = asyncio.create_task(self.run(reader, writer, control, network))
                try:
                    while not task.done():
                        if reader.at_eof():
                            # При штатном EOF даём контексту закрыть вкладку и убрать профиль.
                            await asyncio.wait({task}, timeout=8)
                            if not task.done():
                                return
                        await asyncio.wait({task}, timeout=0.25)
                    task.result()
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
        except (OSError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            error = network.stopped or (
                exc if isinstance(exc, p.Stop) else p.Stop("Ошибка сеанса Chromium")
            )
            if job:
                # В журнал попадает только UUID задания и безопасные метаданные, без токена аренды.
                print(json.dumps(dict(job=job, **error.details())), flush=True)
            with suppress(OSError):
                await reply(
                    writer,
                    error=str(error),
                    **error.details(),
                    metrics=dict(network.report),
                )
        finally:
            writer.close()
            self.tasks.discard(asyncio.current_task())


async def check_blank():
    async with browser(p.Network(30)) as watch:
        if not await watch.page.evaluate("location.href==='about:blank' && !!document.body"):
            raise p.Stop("Недоступен DOM Chromium")


async def serve():
    os.umask(0o077)
    service = Service()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    for path in profiles().glob("run-*"):
        await discard(path)
    await check_blank()
    server = await asyncio.start_unix_server(service.handle, path=SOCKET, limit=2048)
    SOCKET.chmod(0o666)
    try:
        async with server:
            while not stop.is_set():
                if (
                    service.revision != "test"
                    and not service.lock.locked()
                    and (
                        not GENERATION.is_file()
                        or GENERATION.read_text().strip() != service.revision
                    )
                ):
                    break
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), 1)
    finally:
        SOCKET.unlink(missing_ok=True)
        for task in list(service.tasks):
            task.cancel()
        await asyncio.gather(*service.tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(serve())
