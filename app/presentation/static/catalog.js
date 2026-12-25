// app/presentation/static/catalog.js
import {api} from "./api.js";

// Список и карточка остаются в текущем состоянии даже при недоступности worker.
function watchCounters() {
    const header = document.querySelector("[data-counts-period]");
    if (!header) return;
    const note = document.querySelector("[data-stats-stale]");
    const interval = Number(header.dataset.countsPeriod) * 1000;
    let due = Date.now() + interval;
    let pending = false;
    let timer;
    function age() {
        const {checked, published, zone} = header.dataset;
        note.hidden = !published || Date.now() - Date.parse(checked) < 2 * interval;
        if (!note.hidden) {
            const stamp = new Date(published).toLocaleString("ru-RU", {
                timeZone: zone, dateStyle: "short", timeStyle: "short"
            });
            note.textContent = "Счётчики на " + stamp;
        }
    }
    function schedule() {
        clearTimeout(timer);
        if (!document.hidden && !pending) timer = setTimeout(refresh, Math.max(0, due - Date.now()));
    }
    async function refresh() {
        if (document.hidden || pending) return;
        pending = true;
        try {
            const response = await fetch("/catalog/stats", {
                credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000)
            });
            if (!response.ok) return;
            const data = await response.json();
            for (const field of header.querySelectorAll("[data-counter]")) {
                const value = data[field.dataset.counter];
                field.textContent = value == null ? "—" : value.toLocaleString("ru-RU");
            }
            header.dataset.checked = data.checked_at || "";
            header.dataset.published = data.published_at || "";
        } catch {
            // До следующего планового чтения оставляем последний успешный результат.
        } finally {
            pending = false;
            due = Date.now() + interval;
            age();
            schedule();
        }
    }
    document.addEventListener("visibilitychange", schedule);
    window.addEventListener("pageshow", schedule);
    window.addEventListener("pagehide", () => clearTimeout(timer));
    schedule();
}

export function initializeCatalog() {
    watchCounters();
    const multi = document.querySelector('.filter input[name="multi_supplier"]');
    const table = document.querySelector("[data-catalog]");
    const host = document.querySelector("[data-catalog-drawer]");
    if (!host) return;
    const pending = document.querySelector("#drawer-pending");
    let active = new URL(location.href).searchParams.get("product");
    let controller;
    let trigger;

    // Передаём выбор отдельно от прямой ссылки, чтобы заново получить список и счётчик.
    multi?.addEventListener("change", () => {
        if (active) {
            const keep = document.createElement("input");
            keep.type = "hidden";
            keep.name = "keep";
            keep.value = active;
            multi.form.append(keep);
        }
        multi.form.requestSubmit();
    });

    function listUrl() {
        const url = new URL(location.href);
        url.searchParams.delete("product");
        url.searchParams.delete("offer");
        url.searchParams.delete("version");
        if (url.hash === "#offers") url.hash = "";
        return url;
    }

    function clear() {
        controller?.abort();
        controller = null;
        active = null;
        host.replaceChildren();
    }

    function close(restoreFocus) {
        if (!active) return;
        if (!table) {
            location.assign(listUrl());
            return;
        }
        clear();
        history.replaceState(history.state, "", listUrl());
        if (restoreFocus) (trigger?.isConnected ? trigger : table.querySelector(".catalog-name"))?.focus({preventScroll: true});
    }

    function synchronizeRow(id, canonical, template, url) {
        if (!table) return;
        const rows = Array.from(table.querySelectorAll("tr[data-product-id]"))
            .filter(row => row.dataset.productId === id || row.dataset.productId === canonical);
        const previous = rows.find(row => row.dataset.productId === id) || rows[0];
        const current = template.content.querySelector("tr[data-product-id]");
        if (!previous) return;
        if (current) {
            const selector = trigger?.matches(".offer-link") ? ".offer-link" : ".catalog-name";
            for (const link of current.querySelectorAll(".catalog-name,.offer-link")) link.href = url.href;
            previous.replaceWith(current);
            trigger = current.querySelector(selector);
        } else {
            previous.remove();
            trigger = null;
        }
        for (const row of rows) if (row !== previous) row.remove();
    }

    function focusOffer(drawer) {
        const params = new URL(location.href).searchParams;
        const id = params.get("offer");
        if (!id) return;
        const line = Array.from(drawer.querySelectorAll("[data-offer-id]")).find(
            item => item.dataset.offerId === id && item.dataset.versionId === params.get("version")
        );
        const notice = document.createElement("p");
        notice.className = "offer-selection";
        notice.setAttribute("role", "status");
        if (!line) {
            notice.textContent = "Предложение или версия цены больше не действует. Сумма сохранена в спецификации.";
            drawer.querySelector(".catalog-offers-title:last-of-type")?.after(notice);
            return;
        }
        notice.textContent = "Выбрано в спецификации";
        line.prepend(notice);
        line.setAttribute("aria-current", "true");
        line.scrollIntoView({block: "center"});
    }

    async function render(id, restore = false) {
        controller?.abort();
        active = id;
        const request = new AbortController();
        controller = request;
        host.replaceChildren(pending.content.cloneNode(true));
        host.firstElementChild.focus({preventScroll: true});
        try {
            const endpoint = new URL("/catalog/products/" + encodeURIComponent(id) + "/drawer", location.origin);
            const listing = listUrl();
            for (const key of ["supplier", "source", "maker", "multi_supplier"]) {
                if (listing.searchParams.has(key)) endpoint.searchParams.set(key, listing.searchParams.get(key));
            }
            const response = await fetch(endpoint, {signal: request.signal});
            if (restore && response.status === 404 && active === id) return close(false);
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (request.signal.aborted || active !== id) return;
            const doc = new DOMParser().parseFromString(html, "text/html");
            const drawer = doc.querySelector("aside#offers[data-product-id]");
            const template = doc.querySelector("template[data-current-catalog-row]");
            if (!drawer || !template) throw new Error();
            if (restore && !template.content.querySelector("tr[data-product-id]")) return close(false);
            const canonical = drawer.dataset.productId;
            const url = new URL(listing);
            url.searchParams.set("product", canonical);
            url.hash = "offers";
            synchronizeRow(id, canonical, template, url);
            if (restore || id !== canonical) history.replaceState(history.state, "", url);
            active = canonical;
            drawer.querySelector(".catalog-close").href = listing.href;
            host.replaceChildren(drawer);
            drawer.focus({preventScroll: true});
            focusOffer(drawer);
        } catch {
            if (request.signal.aborted || active !== id) return;
            host.firstElementChild.removeAttribute("aria-busy");
            host.querySelector("[role=status]").textContent = "Не удалось загрузить предложения";
        }
    }

    host.addEventListener("click", async event => {
        const button = event.target.closest("[data-refresh-offer]");
        if (!button || button.disabled) return;
        const product = active;
        const status = button.parentElement.querySelector("[data-quote-status]");
        button.disabled = true;
        status.textContent = "Запрашиваем цену…";
        try {
            const accepted = await api(button.dataset.refreshOffer, "POST");
            for (let attempt = 0; attempt < 120; attempt++) {
                await new Promise(done => setTimeout(done, 1500));
                if (!button.isConnected || active !== product) return;
                const job = await api(accepted.status_url);
                if (job.status === "failed") throw new Error(job.error || "Не удалось обновить цену");
                if (job.status === "succeeded") {
                    const target = button.dataset.refreshOffer;
                    await render(product);
                    const refreshed = Array.from(host.querySelectorAll("[data-refresh-offer]")).find(item => item.dataset.refreshOffer === target);
                    if (refreshed) refreshed.parentElement.querySelector("[data-quote-status]").textContent = "Цена проверена";
                    return;
                }
                status.textContent = job.progress?.stage || "Ожидает обработки";
            }
            status.textContent = "Задание продолжает выполняться. Статус доступен в разделе «Прайсы».";
        } catch (error) {
            status.textContent = error.message;
        } finally {
            button.disabled = false;
        }
    });

    document.addEventListener("click", event => {
        if (multi && multi.closest("label").contains(event.target)) return;
        if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        if (host.contains(event.target)) {
            if (event.target.closest(".catalog-close")) {
                event.preventDefault();
                close(true);
            }
            return;
        }
        const row = event.target.closest("[data-catalog] tr[data-product-id]");
        if (!row) {
            if (active) {
                event.preventDefault();
                close(false);
            }
            return;
        }
        const control = event.target.closest("a,button,input,select,summary");
        if ((control && !control.matches(".catalog-name,.offer-link")) || window.getSelection()?.toString()) return;
        const link = control || row.querySelector(".catalog-name");
        event.preventDefault();
        if (active === row.dataset.productId) {
            close(false);
            return;
        }
        trigger = link;
        if (active || history.state?.catalogDrawer) history.replaceState(history.state, "", link.href);
        else history.pushState({...history.state, catalogDrawer: true}, "", link.href);
        render(row.dataset.productId);
    });

    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && active) {
            event.preventDefault();
            close(true);
        }
    });
    const opened = host.querySelector("aside[data-product-id]");
    if (opened) focusOffer(opened);
    const listing = new URL(location.href);
    const keep = listing.searchParams.get("keep");
    if (keep && table && !active) {
        listing.searchParams.delete("keep");
        history.replaceState(history.state, "", listing);
        if (/^[0-9a-f-]{36}$/i.test(keep)) render(keep, true);
    }
    window.addEventListener("popstate", () => {
        const id = new URL(location.href).searchParams.get("product");
        if (!id) clear();
        else if (id !== active) render(id);
    });

}
