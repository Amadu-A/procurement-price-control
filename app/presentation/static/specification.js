// app/presentation/static/specification.js
// При отправке формы используем тот же режим поиска, что и при запуске из готового расчёта.
import { api, message } from "./api.js";
import { reviewPanel } from "./specification_review.js";

const root = "/api/v1/specification-pricing";
const form = document.querySelector("#spec-upload");
const settings = document.querySelector("#product-index");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

function age(seconds) {
    if (seconds == null) return "—";
    const n = Math.max(0, Math.floor(seconds));
    if (n < 60) return n + " с";
    if (n < 3600) return Math.floor(n / 60) + " мин " + n % 60 + " с";
    return Math.floor(n / 3600) + " ч " + Math.floor(n % 3600 / 60) + " мин";
}

function jobProgress(status, job) {
    const labels = {running:"Выполняется", queued:"В очереди", succeeded:"Завершено", failed:"Ошибка", cancelled:"Отменено"};
    const kinds = {full:"Полная сборка", sample:"Тестовая сборка", sync:"Синхронизация"};
    const parts = [kinds[job?.mode], labels[status]];
    if (job?.stage && job.stage !== labels[status]) parts.push(job.stage);
    if (job?.total != null) {
        parts.push("обработано " + (job.processed ?? 0).toLocaleString("ru-RU") + " из " + job.total.toLocaleString("ru-RU"));
    }
    if (job?.embedded != null) parts.push("векторов " + job.embedded.toLocaleString("ru-RU"));
    if (job?.verified != null) parts.push("проверено " + job.verified.toLocaleString("ru-RU"));
    return parts.filter(Boolean).join(" · ") || "—";
}

async function indexStatus() {
    const status = await api(root + "/index");
    if (form) {
        const hint = document.querySelector("#spec-index-hint");
        hint.textContent = status.mode === "local"
            ? ["Поиск по наименованию ограничен локальным каталогом. Поиск по артикулу доступен.", status.reason || status.state].filter(Boolean).join(" ")
            : status.complete ? "" : status.state;
    }
    if (settings) {
        const available = value => value == null ? "Не проверено" : value ? "Доступен" : "Недоступен";
        const values = {
            ...status,
            mode: {semantic:"Семантический и локальный", local:"Локальный каталог"}[status.mode],
            qdrant_available: available(status.qdrant_available),
            embedding_available: available(status.embedding_available),
            compatible: status.compatible == null ? "Не проверена" : status.compatible ? "Совместимы" : "Несовместимы",
            pending_seconds: status.pending === 0 ? "Очередь пуста" : age(status.pending_seconds),
            job: jobProgress(status.job_status, status.job)
        };
        for (const key of ["last_sync", "checked_at", "oldest_pending_at"]) {
            if (status[key]) values[key] = new Date(status[key]).toLocaleString("ru-RU", {timeZone:"UTC"}) + " UTC";
        }
        for (const field of settings.querySelectorAll("[data-index]")) {
            const value = values[field.dataset.index];
            field.textContent = typeof value === "number" ? value.toLocaleString("ru-RU") : value || "—";
        }
        const running = ["running", "queued"].includes(status.job_status);
        settings.querySelector("button").disabled = running;
        message(settings, "");
        if (running) setTimeout(() => indexStatus().catch(e => message(settings,e.message,true)), 3000);
    }
}
indexStatus().catch(error => {
    if (settings) message(settings, error.message, true);
    if (form) document.querySelector("#spec-index-hint").textContent = "Не удалось проверить состояние поиска по наименованию. " + error.message;
});

if (settings) settings.addEventListener("submit", async event => {
    event.preventDefault();
    const button = settings.querySelector("button");
    button.disabled = true;
    try { await api(root + "/index", "POST"); await indexStatus(); }
    catch (error) { message(settings,error.message,true); button.disabled = false; }
});

if (form) {
    const progress = document.querySelector("#spec-progress");
    const result = document.querySelector("#spec-result");
    const review = reviewPanel(form, result);
    const file = form.elements.file;
    const start = form.querySelector("[type=submit]");
    const count = document.querySelector("#spec-count");
    const filename = document.querySelector("#spec-filename");
    const remove = form.querySelector("[data-remove]");
    remove.addEventListener("click", () => { file.value = ""; file.dispatchEvent(new Event("change")); file.focus(); });
    let ready = false, busy = false, job = null, generation = 0;
    function lock(value) {
        busy = value;
        file.disabled = value;
        if (form.elements.organization_guid) form.elements.organization_guid.disabled = value;
        review.lockSearch(value);
        start.disabled = value || !ready;
        remove.disabled = value;
    }
    file.addEventListener("change", async () => {
        const seq = ++generation;
        // Можно задать режим до выбора файла. При удалении или замене начинаем без сети.
        if (!remove.hidden || !file.files.length) review.resetSearch();
        review.clear(); sessionStorage.removeItem("spec-pricing-job");
        job = null; ready = false; start.disabled = true; result.hidden = true; message(form, ""); count.textContent = "";
        remove.hidden = !file.files.length;
        filename.textContent = file.files[0]?.name || "Выберите спецификацию";
        if (!file.files.length) { count.textContent = "Excel или JSON"; return; }
        const body = new FormData(); body.set("file",file.files[0]);
        try {
            const info = await api(root + "/preview", "POST", body);
            if (seq !== generation) return;
            ready = true; start.disabled = busy; count.textContent = "Номенклатурных позиций: " + info.total;
        } catch (error) { if (seq === generation) message(form, error.message, true); }
    });
    async function monitor(id) {
        job = id; lock(true); result.hidden = true; progress.hidden = false;
        try {
            while (job === id) {
                const data = await api(root + "/" + id);
                const p = data.progress;
                progress.querySelector("[data-stage]").textContent = [p.stage, (p.processed || 0) + " из " + (p.total || 0)].join(" · ");
                progress.querySelector("[data-warning]").textContent = p.warning || "";
                progress.querySelector("progress").max = p.total || 1;
                progress.querySelector("progress").value = p.processed || 0;
                if (data.status === "succeeded") {
                    filename.textContent = data.filename;
                    count.textContent = "Номенклатурных позиций: " + p.total;
                    result.querySelector("[data-warning]").textContent = p.warning || "";
                    remove.hidden = false;
                    await review.load(root + "/" + id, p);
                    break;
                }
                if (["failed","cancelled"].includes(data.status)) {
                    sessionStorage.removeItem("spec-pricing-job");
                    message(form, data.error || "Задание отменено", data.status === "failed"); break;
                }
                await wait(900);
            }
        } catch (error) {
            if ([404,410].includes(error.status)) sessionStorage.removeItem("spec-pricing-job");
            message(form,error.message,true);
        }
        finally { job = null; progress.hidden = true; lock(false); }
    }
    progress.querySelector("[data-cancel]").addEventListener("click", async () => {
        if (job) try { await api(root + "/" + job + "/cancel","POST"); } catch (error) { message(form,error.message,true); }
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (busy || !ready) return;
        const body = new FormData(); body.set("file",file.files[0]);
        const params = new URLSearchParams();
        const buyer = form.elements.organization_guid?.value;
        if (buyer) params.set("organization_guid", buyer);
        if (form.elements.web.checked && !form.elements.web.disabled) {
            params.set("web","true");
            params.set("web_mode",review.searchMode());
        }
        review.clear(); sessionStorage.removeItem("spec-pricing-job");
        lock(true); message(form,""); result.hidden = true;
        try {
            const data = await api(params.size ? root + "?" + params : root, "POST", body, {"Idempotency-Key":crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-")});
            sessionStorage.setItem("spec-pricing-job",data.job_id);
            await monitor(data.job_id);
        } catch (error) { message(form,error.message,true); lock(false); }
    });
    const previous = sessionStorage.getItem("spec-pricing-job");
    if (previous) monitor(previous);
}
