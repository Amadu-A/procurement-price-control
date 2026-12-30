// app/presentation/static/suppliers.js
import {api, element, message, withFeedback} from "./api.js";

const delayMs = 450;

function origin(url) {
    try {
        return new URL(url).origin;
    } catch {
        return null;
    }
}

function connectionData(form) {
    const {price_url, auth_required, auth_username, auth_password} = form.elements;
    const url = price_url.value.trim() || null;
    const data = {url, auth_required: Boolean(url && auth_required?.checked)};
    if (data.auth_required) {
        if (auth_username.value.trim()) data.auth_username = auth_username.value.trim();
        if (auth_password.value) data.auth_password = auth_password.value;
    }
    return data;
}

function updateBadge(detail) {
    const badge = detail?.querySelector("[data-supplier-connection-badge]");
    if (!badge || detail.querySelector("[data-listing], [data-fiztech], [data-ridan], [data-metallservis], [data-kipa]")) return;
    const online = Boolean(detail.querySelector('[data-connection][data-saved-online="yes"]'));
    badge.classList.toggle("badge--succeeded", online);
    badge.textContent = online ? "Обновление цен подключено" : "Обновление цен не подключено";
}

function scheduleFields(form) {
    const fields = form.elements;
    const period = Number(fields.refresh_interval_hours.value);
    const calendar = !fields.refresh_interval_hours.disabled && [24,168].includes(period);
    form.querySelector("[data-calendar]").hidden = !calendar;
    form.querySelector("[data-weekday]").hidden = period !== 168;
    fields.refresh_time.disabled = !calendar;
    fields.refresh_weekday.disabled = !calendar || period !== 168;
}

function scheduleData(fields) {
    const data = {refresh_interval_hours: Number(fields.refresh_interval_hours.value)};
    if (!fields.refresh_time.disabled) data.refresh_time = fields.refresh_time.value;
    if (!fields.refresh_weekday.disabled) data.refresh_weekday = Number(fields.refresh_weekday.value);
    return data;
}

function showKipaFiles(target, batch) {
    const list = element("dl");
    list.className = "supplier-form__schedule";
    for (const [code, file] of Object.entries(batch.files)) {
        const row = element("dd");
        const url = new URL(file.url);
        const name = url.pathname.split("/").pop();
        if (["https://www.kipa.ru", "https://kipa.ru"].includes(url.origin)
            && !url.username && !url.password && url.pathname.toLowerCase().startsWith("/assets/docs/")) {
            const link = element("a", name + "\u00A0↗");
            link.href = url.href;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.title = file.title || "Открыть файл на сайте КИПА";
            row.append(link);
        } else {
            row.textContent = file.title || name;
        }
        list.append(element("dt", code), row);
    }
    target.replaceChildren(element("strong", "Найдено на сайте · редакция " + batch.edition), list);
}

function initializeEditor(form) {
    const section = form.querySelector("[data-connection]");
    const fields = form.elements;
    const flag = fields.auth_required;
    const auth = form.querySelector("[data-auth-fields]");
    const indicator = form.querySelector("[data-check-connection]");
    const status = form.querySelector("[data-connection-status]");
    const eye = form.querySelector("[data-password-toggle]");
    const refresh = form.querySelector("[data-refresh-supplier]");
    const card = form.closest("[data-supplier-details]");
    const sourceId = section.dataset.sourceId;
    const enabled = section.dataset.sourceEnabled === "yes";
    const adl = section.hasAttribute("data-adl");
    const managedRefresh = section.matches("[data-ldrf], [data-cnp], [data-ridan], [data-metallservis], [data-kipa]");
    const registryCheck = form.querySelector("[data-ridan-check], [data-metallservis-check], [data-kipa-check]");
    if (managedRefresh && card && location.hash === "#" + card.id) card.open = true;
    const initial = JSON.stringify(connectionData(form));
    const initialOrigin = origin(fields.price_url.value);
    let scheduled;
    let sequence = 0;
    let savedOnline = enabled && section.dataset.connectionState === "ready";
    section.dataset.savedOnline = savedOnline ? "yes" : "no";

    const changed = () => JSON.stringify(connectionData(form)) !== initial;
    const storedCredentials = () => section.dataset.passwordSaved === "yes"
        && initialOrigin === origin(fields.price_url.value);

    function show(state, text) {
        section.dataset.connectionState = state;
        indicator.firstElementChild.textContent = {idle: "•", loading: "", ready: "✓", error: "!"}[state];
        indicator.setAttribute("aria-busy", String(state === "loading"));
        status.textContent = text;
    }

    fields.refresh_interval_hours.addEventListener("change", () => scheduleFields(form));

    function readiness() {
        fields.refresh_interval_hours.disabled = !fields.price_url.value.trim();
        scheduleFields(form);
        if (managedRefresh) return false;
        if (!flag) {
            indicator.disabled = !enabled;
            if (refresh) refresh.disabled = !enabled;
            return enabled;
        }
        auth.hidden = !flag.checked;
        auth.disabled = !flag.checked;
        const url = fields.price_url.value.trim();
        const needCredentials = Boolean(url && flag.checked && !storedCredentials());
        fields.auth_username.required = needCredentials;
        fields.auth_password.required = needCredentials;
        fields.auth_username.placeholder = storedCredentials() ? "Логин сохранён" : "Введите логин";
        fields.auth_password.placeholder = storedCredentials() ? "Пароль сохранён" : "Введите пароль";
        const ready = Boolean(url && fields.price_url.validity.valid
            && (!needCredentials || fields.auth_username.value.trim() && fields.auth_password.value));
        indicator.disabled = !ready;
        if (refresh) refresh.disabled = !enabled || !url || changed();
        return ready;
    }

    async function check() {
        if (!readiness()) return;
        clearTimeout(scheduled);
        const attempt = ++sequence;
        const data = adl ? {} : connectionData(form);
        if (sourceId) data.source_id = sourceId;
        show("loading", "Проверяем подключение…");
        try {
            const result = await api("/api/v1/sources/check", "POST", data);
            if (attempt !== sequence) return;
            if (!changed() && sourceId) {
                savedOnline = enabled && result.ok;
                section.dataset.savedOnline = savedOnline ? "yes" : "no";
                updateBadge(card);
            }
            const details = ["Подключение доступно", "HTTP " + result.http_status, result.filename];
            if (result.published_on) details.push(result.published_on.split("-").reverse().join("."));
            show(result.ok ? "ready" : "error", result.ok ? details.filter(Boolean).join(" · ") : result.error);
        } catch (error) {
            if (attempt !== sequence) return;
            show("error", error.message);
        } finally {
            if (attempt === sequence) readiness();
        }
    }

    function invalidate() {
        sequence++;
        clearTimeout(scheduled);
        show("idle", "");
        if (readiness()) scheduled = setTimeout(check, delayMs);
    }

    function showPassword(visible) {
        fields.auth_password.type = visible ? "text" : "password";
        eye.setAttribute("aria-pressed", String(visible));
        eye.setAttribute("aria-label", visible ? "Скрыть пароль" : "Показать пароль");
        eye.title = eye.getAttribute("aria-label");
    }

    if (!managedRefresh) {
        section.addEventListener("input", invalidate);
        indicator.addEventListener("click", check);
    }
    registryCheck?.addEventListener("click", () => withFeedback(registryCheck, form, async () => {
        const submit = form.querySelector('[type="submit"]');
        const discovered = section.querySelector("[data-kipa-discovered]");
        discovered?.replaceChildren();
        refresh.disabled = submit.disabled = true;
        section.dataset.connectionState = "loading";
        status.textContent = "Проверяем страницу прайсов…";
        try {
            const result = await api("/api/v1/sources/check", "POST", {source_id: sourceId});
            if (result.ok && result.kipa && discovered) showKipaFiles(discovered, result.kipa);
            section.dataset.connectionState = result.ok ? "ready" : "error";
            const http = result.http_status ? "HTTP " + result.http_status : "";
            const detail = result.ok ? result.message || result.filename : result.error;
            status.textContent = [result.ok ? "Страница доступна" : "Ошибка проверки", http, detail]
                .filter(Boolean).join(" · ");
        } catch (error) {
            section.dataset.connectionState = "error";
            status.textContent = error.message;
        } finally {
            refresh.disabled = submit.disabled = false;
        }
    }));
    eye?.addEventListener("click", () => showPassword(fields.auth_password.type === "password"));
    flag?.addEventListener("change", () => { if (!flag.checked) showPassword(false); });
    if (card && sourceId && !adl && !managedRefresh && section.dataset.openapi !== "yes" && section.dataset.connectionState === "idle") {
        card.addEventListener("toggle", () => {
            if (card.open && section.dataset.connectionState === "idle" && readiness()) {
                clearTimeout(scheduled);
                scheduled = setTimeout(check, delayMs);
            }
        });
    }
    refresh?.addEventListener("click", () => withFeedback(refresh, form, async () => {
        await api("/api/v1/sources/" + sourceId + "/refresh", "POST");
        location.assign(managedRefresh ? "/prices?source_id=" + sourceId : "/prices");
    }));

    form.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(event.submitter, form, async () => {
            if (adl || managedRefresh) {
                await api(form.dataset.supplierEndpoint, form.dataset.method, scheduleData(fields));
                if (managedRefresh && card && location.hash !== "#" + card.id) {
                    history.replaceState(null, "", "#" + card.id);
                }
                location.reload();
                return;
            }
            const connection = connectionData(form);
            Object.assign(connection, connection.url ? scheduleData(fields) : {refresh_interval_hours: 0});
            let data;
            if (form.hasAttribute("data-supplier-editor")) {
                data = {connection};
                for (const field of ["name", "inn", "kpp", "website_url", "legal_name", "email", "phone", "notes"]) {
                    data[field] = fields[field].value.trim() || null;
                }
            } else {
                data = {...connection, enabled: Boolean(connection.url)};
                if (fields.source_name) data.name = fields.source_name.value.trim() || "Дополнительный прайс";
            }
            await api(form.dataset.supplierEndpoint, form.dataset.method, data);
            location.reload();
        });
    });

    form.closest("[data-supplier-dialog]")?.addEventListener("close", () => {
        sequence++;
        clearTimeout(scheduled);
        form.reset();
        showPassword(false);
        show("idle", "");
        readiness();
        message(form, "");
    });
    readiness();
}

function initializeFiztech(panel) {
    const card = panel.closest("[data-supplier-details]");
    const badge = card.querySelector("[data-supplier-connection-badge]");
    const series = [...panel.querySelectorAll("[data-fiztech-source]")];
    const controls = panel.querySelectorAll("[data-fiztech-action]");
    const refresh = panel.querySelector('[data-fiztech-action="refresh"]');
    const mark = "#fiztech-" + panel.dataset.fiztech;
    const active = () => series.filter(section => section.dataset.activeJob);
    let timer;
    let dirty = false;
    if (location.hash === mark) card.open = true;
    if (!refresh) return;
    document.addEventListener("input", () => { dirty = true; });

    function reload() {
        history.replaceState(null, "", mark);
        location.reload();
    }

    function show(section, selector, text, failed) {
        const output = section.querySelector(selector);
        output.textContent = text;
        output.classList.toggle("supplier-form__error", failed);
    }

    function track(section, jobId, text, failed = false) {
        section.dataset.activeJob = jobId || "";
        const button = section.querySelector("[data-series-refresh]");
        if (button) button.disabled = Boolean(jobId);
        refresh.disabled = active().length > 0;
        show(section, "[data-series-status]", text, failed);
    }

    async function poll() {
        clearTimeout(timer);
        if (!active().length) return;
        if (!document.hidden && card.open) {
            try {
                for (const section of active()) {
                    const job = await api("/api/v1/jobs/" + section.dataset.activeJob);
                    if (["running", "queued"].includes(job.status)) {
                        show(section, "[data-series-status]", job.progress.stage || "В очереди", false);
                        continue;
                    }
                    section.dataset.activeJob = "";
                    const retry = section.querySelector("[data-series-refresh]");
                    if (retry) retry.disabled = false;
                    const ok = job.status === "succeeded";
                    const result = job.progress.unchanged_file || job.progress.not_modified
                        ? "Проверено без изменений" : "Прайс принят";
                    show(section, "[data-series-status]", ok ? result : job.error || "Не обработано", !ok);
                }
                if (!active().length) {
                    refresh.disabled = false;
                    if (!dirty) reload();
                    else message(panel, "Обработка завершена. После сохранения изменений обновите страницу для сверки итогов.");
                    return;
                }
            } catch (error) {
                message(panel, error.message, true);
            }
        }
        timer = setTimeout(poll, 5000);
    }

    for (const button of controls) {
        button.addEventListener("click", () => withFeedback(button, panel, async () => {
            const action = button.dataset.fiztechAction;
            const check = action === "check";
            controls.forEach(other => { other.disabled = true; });
            message(panel, check ? "Проверяем публикации…" : "Ставим серии в очередь…");
            try {
                const data = await api("/api/v1/suppliers/" + panel.dataset.fiztech + "/fiztech/" + action, "POST");
                for (const item of data.results) {
                    const section = series.find(s => s.dataset.fiztechSource === item.source_id);
                    if (!section) continue;
                    if (check) show(section, "[data-series-check]", item.message, !item.ok);
                    else track(section, item.job_id, item.message, !item.ok);
                }
                const ok = data.results.filter(item => item.ok).length;
                if (check) {
                    badge.textContent = "Подключено серий · " + ok + " из " + series.length;
                    badge.classList.toggle("badge--succeeded", ok === series.length);
                } else {
                    clearTimeout(timer);
                    timer = setTimeout(poll, 2000);
                }
                message(panel, data.message, ok !== series.length);
            } finally {
                controls.forEach(other => { other.disabled = false; });
            }
        }).finally(() => { refresh.disabled = active().length > 0; }));
    }
    for (const section of series) {
        const form = section.querySelector("[data-fiztech-schedule]");
        if (!form) continue;
        const endpoint = "/api/v1/sources/" + section.dataset.fiztechSource;
        scheduleFields(form);
        form.elements.refresh_interval_hours.addEventListener("change", () => scheduleFields(form));
        form.addEventListener("submit", event => {
            event.preventDefault();
            withFeedback(event.submitter, form, async () => {
                await api(endpoint, "PATCH", scheduleData(form.elements));
                reload();
            });
        });
        const button = section.querySelector("[data-series-refresh]");
        button?.addEventListener("click", () => withFeedback(button, form, async () => {
            const job = await api(endpoint + "/refresh", "POST");
            track(section, job.id, "В очереди");
            clearTimeout(timer);
            timer = setTimeout(poll, 2000);
        }).finally(() => { button.disabled = Boolean(section.dataset.activeJob); }));
    }
    poll();
}

function initializeListing(section) {
    const card = section.closest("[data-supplier-details]");
    const id = section.dataset.activeJob;
    const mark = "listing-" + section.dataset.listing;
    if (location.hash === "#" + mark) card.open = true;
    const controls = section.querySelectorAll("[data-listing-action]");
    const retry = section.querySelector("[data-listing-retry]");
    if (!id && retry && controls.length) {
        const deadline = Date.parse(retry.dateTime);
        const checkWait = () => {
            const remaining = deadline - Date.now();
            controls.forEach(button => { button.disabled = remaining > 0; });
            if (remaining > 0) setTimeout(checkWait, Math.min(remaining, 3600000));
        };
        checkWait();
    }
    controls.forEach(button => {
        button.addEventListener("click", () => withFeedback(button, section, async () => {
            controls.forEach(other => { other.disabled = true; });
            try {
                await api("/api/v1" + button.dataset.listingAction, "POST");
            } catch (error) {
                controls.forEach(other => { other.disabled = false; });
                throw error;
            }
            history.replaceState(null, "", "#" + mark);
            location.reload();
        }));
    });
    if (!id) return;
    const poll = async () => {
        try {
            if (card.open && !document.hidden) {
                const job = await api("/api/v1/jobs/" + id);
                if (!["running", "queued"].includes(job.status)) {
                    history.replaceState(null, "", "#" + mark);
                    location.reload();
                    return;
                }
                const p = job.progress;
                section.querySelector("[data-listing-progress]").textContent = p.stage;
                section.querySelector("[data-listing-count]").textContent =
                    "Категорий пройдено " + (p.completed || 0) + " из " + (p.categories || "—");
                for (const metric of section.querySelectorAll("[data-listing-metric]")) {
                    const key = metric.dataset.listingMetric;
                    if (p[key] != null) metric.textContent = p[key];
                }
                for (const stamp of section.querySelectorAll("[data-listing-date]")) {
                    const value = job[stamp.dataset.listingDate];
                    if (value) stamp.textContent = new Date(value).toLocaleString("ru-RU", {
                        timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "medium",
                    });
                }
                const estimate = section.querySelector("[data-listing-estimate]");
                estimate.hidden = !p.estimated_seconds_left || Boolean(p.error || p.incomplete);
                if (!estimate.hidden) {
                    estimate.querySelector("span").textContent = Math.ceil(p.estimated_seconds_left / 60);
                }
            }
        } catch (error) {
            message(section, error.message, true);
        }
        setTimeout(poll, 5000);
    };
    poll();
}

export function initializeSuppliers() {
    document.querySelectorAll("[data-listing]").forEach(initializeListing);
    document.querySelectorAll("[data-fiztech]").forEach(initializeFiztech);
    const dialog = document.querySelector("[data-supplier-dialog]");
    document.querySelector("[data-add-supplier]")?.addEventListener("click", () => dialog.showModal());
    dialog?.querySelector("[data-cancel-new-supplier]").addEventListener("click", () => dialog.close());
    document.querySelectorAll("[data-supplier-editor], [data-source-editor]").forEach(initializeEditor);
}
