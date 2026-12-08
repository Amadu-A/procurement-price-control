// app/presentation/static/catalog.js
export function initializeCatalog() {
    const table = document.querySelector("[data-catalog]");
    if (!table) return;
    const host = document.querySelector("[data-catalog-drawer]");
    const pending = document.querySelector("#drawer-pending");
    let active = new URL(location.href).searchParams.get("product");
    let controller;
    let trigger;

    function listUrl() {
        const url = new URL(location.href);
        url.searchParams.delete("product");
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
        clear();
        history.replaceState(history.state, "", listUrl());
        if (restoreFocus) (trigger?.isConnected ? trigger : table.querySelector(".catalog-name"))?.focus({preventScroll: true});
    }

    function synchronizeRow(id, canonical, template, url) {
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

    async function render(id) {
        controller?.abort();
        active = id;
        const request = new AbortController();
        controller = request;
        host.replaceChildren(pending.content.cloneNode(true));
        host.firstElementChild.focus({preventScroll: true});
        try {
            const endpoint = new URL("/catalog/products/" + encodeURIComponent(id) + "/drawer", location.origin);
            const listing = listUrl();
            for (const key of ["supplier", "source", "maker"]) {
                if (listing.searchParams.has(key)) endpoint.searchParams.set(key, listing.searchParams.get(key));
            }
            const response = await fetch(endpoint, {signal: request.signal});
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (request.signal.aborted || active !== id) return;
            const doc = new DOMParser().parseFromString(html, "text/html");
            const drawer = doc.querySelector("aside#offers[data-product-id]");
            const template = doc.querySelector("template[data-current-catalog-row]");
            if (!drawer || !template) throw new Error();
            const canonical = drawer.dataset.productId;
            const url = new URL(listing);
            url.searchParams.set("product", canonical);
            url.hash = "offers";
            synchronizeRow(id, canonical, template, url);
            if (id !== canonical) history.replaceState(history.state, "", url);
            active = canonical;
            drawer.querySelector(".catalog-close").href = listing.href;
            host.replaceChildren(drawer);
            drawer.focus({preventScroll: true});
        } catch {
            if (request.signal.aborted || active !== id) return;
            host.firstElementChild.removeAttribute("aria-busy");
            host.querySelector("[role=status]").textContent = "Не удалось загрузить предложения";
        }
    }

    document.addEventListener("click", event => {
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
    window.addEventListener("popstate", () => {
        const id = new URL(location.href).searchParams.get("product");
        if (!id) clear();
        else if (id !== active) render(id);
    });

}
