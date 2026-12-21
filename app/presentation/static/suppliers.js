// app/presentation/static/suppliers.js
import {api, message, withFeedback} from "./api.js";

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
    if (!badge || detail.querySelector("[data-listing]")) return;
    const online = Boolean(detail.querySelector('[data-connection][data-saved-online="yes"]'));
    badge.classList.toggle("badge--succeeded", online);
    badge.textContent = online ? "Обновление цен подключено" : "Обновление цен не подключено";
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

    function scheduleFields() {
        const period = Number(fields.refresh_interval_hours.value);
        const calendar = !fields.refresh_interval_hours.disabled && [24,168].includes(period);
        form.querySelector("[data-calendar]").hidden = !calendar;
        form.querySelector("[data-weekday]").hidden = period !== 168;
        fields.refresh_time.disabled = !calendar;
        fields.refresh_weekday.disabled = !calendar || period !== 168;
    }
    fields.refresh_interval_hours.addEventListener("change", scheduleFields);

    function readiness() {
        fields.refresh_interval_hours.disabled = !fields.price_url.value.trim();
        scheduleFields();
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
        const data = connectionData(form);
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

    section.addEventListener("input", invalidate);
    indicator.addEventListener("click", check);
    eye?.addEventListener("click", () => showPassword(fields.auth_password.type === "password"));
    flag?.addEventListener("change", () => { if (!flag.checked) showPassword(false); });
    if (card && sourceId && section.dataset.openapi !== "yes" && section.dataset.connectionState === "idle") {
        card.addEventListener("toggle", () => {
            if (card.open && section.dataset.connectionState === "idle" && readiness()) {
                clearTimeout(scheduled);
                scheduled = setTimeout(check, delayMs);
            }
        });
    }
    refresh?.addEventListener("click", () => withFeedback(refresh, form, async () => {
        await api("/api/v1/sources/" + sourceId + "/refresh", "POST");
        location.assign("/prices");
    }));

    form.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(event.submitter, form, async () => {
            const connection = connectionData(form);
            connection.refresh_interval_hours = connection.url ? Number(fields.refresh_interval_hours.value) : 0;
            if (!fields.refresh_time.disabled) connection.refresh_time = fields.refresh_time.value;
            if (!fields.refresh_weekday.disabled) connection.refresh_weekday = Number(fields.refresh_weekday.value);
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

function initializeListing(section) {
    const card = section.closest("[data-supplier-details]");
    const id = section.dataset.activeJob;
    const mark = "listing-" + section.dataset.listing;
    if (location.hash === "#" + mark) card.open = true;
    section.querySelectorAll("[data-listing-action]").forEach(button => {
        button.addEventListener("click", () => withFeedback(button, section, async () => {
            await api("/api/v1" + button.dataset.listingAction, "POST");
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
                estimate.hidden = !p.estimated_seconds_left;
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
    const dialog = document.querySelector("[data-supplier-dialog]");
    document.querySelector("[data-add-supplier]")?.addEventListener("click", () => dialog.showModal());
    dialog?.querySelector("[data-cancel-new-supplier]").addEventListener("click", () => dialog.close());
    document.querySelectorAll("[data-supplier-editor], [data-source-editor]").forEach(initializeEditor);
}
