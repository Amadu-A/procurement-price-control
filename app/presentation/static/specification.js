// app/presentation/static/specification.js
import { api, message } from "./api.js";
import { characteristicsPanel } from "./specification_characteristics.js";

const root = "/api/v1/specification-pricing";
const form = document.querySelector("#spec-upload");
const settings = document.querySelector("#product-index");
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function indexStatus() {
    const status = await api(root + "/index");
    if (form) document.querySelector("#spec-index-hint").textContent = status.complete ? "" : status.state + ". Точный поиск доступен.";
    if (settings) {
        const values = {...status, last_sync: status.last_sync ? new Date(status.last_sync).toLocaleString("ru-RU") : "—"};
        for (const field of settings.querySelectorAll("[data-index]")) field.textContent = values[field.dataset.index];
        const running = ["running", "queued"].includes(status.job_status);
        settings.querySelector("button").disabled = running;
        const job = status.job || {};
        settings.querySelector("output").textContent = running ? (job.stage + " · " + job.processed + " из " + job.total) : status.last_error || "";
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
    const facts = characteristicsPanel(document.querySelector("#spec-characteristics"));
    const file = form.elements.file;
    const start = form.querySelector("[type=submit]");
    const count = document.querySelector("#spec-count");
    const filename = document.querySelector("#spec-filename");
    const remove = form.querySelector("[data-remove]");
    remove.addEventListener("click", () => { file.value = ""; file.dispatchEvent(new Event("change")); file.focus(); });
    let ready = false, busy = false, job = null, generation = 0;
    function lock(value) {
        busy = value;
        for (const input of form.querySelectorAll("input")) input.disabled = value;
        start.disabled = value || !ready;
        remove.disabled = value;
    }
    file.addEventListener("change", async () => {
        const seq = ++generation;
        facts.clear(); sessionStorage.removeItem("spec-pricing-job");
        ready = false; start.disabled = true; result.hidden = true; message(form, ""); count.textContent = "";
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
                progress.querySelector("progress").max = p.total || 1;
                progress.querySelector("progress").value = p.processed || 0;
                if (data.status === "succeeded") {
                    for (const stat of result.querySelectorAll("[data-stat]")) stat.textContent = p[stat.dataset.stat];
                    result.querySelector("[data-ratio]").max = p.total || 1;
                    result.querySelector("[data-ratio]").value = p.priced;
                    result.querySelector("[data-summary]").textContent = p.priced + " из " + p.total;
                    const estimates = result.querySelector("[data-estimates]");
                    estimates.hidden = p.preliminary_priced == null;
                    estimates.textContent = estimates.hidden ? "" : "По предварительному соответствию — " + p.preliminary_priced + " · С неподтверждённым НДС — " + p.unknown_vat_priced;
                    const totals = result.querySelector("[data-totals]");
                    totals.hidden = p.main_total == null;
                    if (!totals.hidden) {
                        const money = amount => Number(amount).toLocaleString("ru-RU", {minimumFractionDigits: 2}) + " " + p.currency;
                        const extra = p.reference_count ? " · Ориентиры (" + p.reference_count + ") " + money(p.reference_total) : "";
                        totals.textContent = "Основная оценка " + money(p.main_total) + extra +
                            (p.budget ? " · Бюджет " + money(p.budget_total) : extra ? " · В сумму не включены" : "");
                    }
                    filename.textContent = data.filename;
                    count.textContent = "Номенклатурных позиций: " + p.total;
                    result.querySelector("[data-warning]").textContent = [p.warning,p.quote_errors ? "Ошибок уточнения цен: " + p.quote_errors : ""].filter(Boolean).join(". ");
                    result.querySelector("[data-excel]").href = root + "/" + id + "/result.xlsx";
                    result.querySelector("[data-json]").href = root + "/" + id + "/result.json";
                    result.hidden = false;
                    await facts.load(root + "/" + id + "/characteristics.json");
                    break;
                }
                if (["failed","cancelled"].includes(data.status)) {
                    sessionStorage.removeItem("spec-pricing-job");
                    message(form, data.error || "Задание отменено", data.status === "failed"); break;
                }
                await wait(900);
            }
        } catch (error) { message(form,error.message,true); }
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
        for (const name of ["articles","names","refresh","budget"]) params.set(name, form.elements[name].checked);
        facts.clear(); sessionStorage.removeItem("spec-pricing-job");
        lock(true); message(form,""); result.hidden = true;
        try {
            const data = await api(root + "?" + params, "POST", body, {"Idempotency-Key":crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-")});
            sessionStorage.setItem("spec-pricing-job",data.job_id);
            await monitor(data.job_id);
        } catch (error) { message(form,error.message,true); lock(false); }
    });
    const previous = sessionStorage.getItem("spec-pricing-job");
    if (previous) monitor(previous);
}
