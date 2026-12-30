// app/presentation/static/prices.js
import {api, message, withFeedback} from "./api.js";


export function initializePrices() {
    const form = document.querySelector("[data-upload]");
    if (form) {
        const source = form.querySelector("[data-source]");
        const supplier = form.querySelector("[data-supplier]");
        const download = form.querySelector("[data-download]");
        const file = form.querySelector("[data-file]");
        const drop = form.querySelector("[data-drop]");
        const hint = form.querySelector("[data-file-date]");
        const formats = file.accept;
        const formatHint = drop.querySelector("[data-file-formats]");
        const defaultHint = formatHint.textContent;
        function fileDate() {
            const parser = source.selectedOptions[0]?.dataset.parser;
            const adl = parser === "adl";
            const kipa = parser === "kipa_xlsx";
            file.accept = adl ? ".xlsx,.pdf" : kipa ? ".xlsx" : formats;
            formatHint.textContent = adl ? "XLSX или PDF" : kipa ? "Сводная книга XLSX" : defaultHint;
            hint.hidden = parser !== "lotar_xlsx" && !adl && !kipa;
            if (hint.hidden) return;
            if (kipa) {
                hint.textContent = "Для ручной загрузки выберите одну книгу с листами ЦНК, МНВ, ИНК и ИНЛ. Кнопка «Обновить прайс» загружает комплект с сайта КИПА.";
                return;
            }
            if (adl) {
                hint.textContent = "Сохраните исходное имя файла АДЛ. Сервис сверит серию и дату публикации на сайте.";
                return;
            }
            const stamp = file.files[0]?.name.match(/(?:^|\D)(\d\d)(\d\d)(\d\d)\.xlsx$/i);
            hint.textContent = stamp
                ? 'Проверьте дату прайса Лотара в имени файла — ' + stamp[1] + '.' + stamp[2] + '.20' + stamp[3]
                : "В конце имени прайса Лотара должна быть дата в формате ДДММГГ.xlsx.";
        }
        file.addEventListener("change", fileDate);
        const online = () => {
            fileDate();
            const option = source.selectedOptions[0];
            const catalog = option?.dataset.kind === "openapi";
            download.disabled = option?.dataset.online !== "yes";
            download.textContent = catalog ? "Обновить каталог" : "Обновить прайс";
            download.title = catalog ? "Обновить XML и дополнить каталог по рубрикам и оставшимся кодам" :
                "Скачать и обработать прайс выбранного источника";
            drop.hidden = catalog;
            file.disabled = catalog;
            form.querySelector("[type=submit]").disabled = catalog;
        };
        supplier.addEventListener("change", () => {
            source.value = "";
            const matches = [...source.options].filter(option => option.dataset.owner);
            for (const option of matches) {
                option.hidden = option.dataset.owner !== supplier.value;
                option.disabled = option.hidden;
            }
            const usable = matches.filter(option => !option.hidden);
            if (usable.length === 1) source.value = usable[0].value;
            online();
        });
        source.addEventListener("change", online);
        for (const event of ["dragenter", "dragover"]) drop.addEventListener(event, e => {
            e.preventDefault();
            drop.classList.add("drop-zone--over");
        });
        for (const event of ["dragleave", "drop"]) drop.addEventListener(event, e => {
            e.preventDefault();
            drop.classList.remove("drop-zone--over");
        });
        drop.addEventListener("drop", event => {
            if (event.dataTransfer.files.length === 1) file.files = event.dataTransfer.files;
            fileDate();
        });
        form.addEventListener("submit", event => {
            event.preventDefault();
            withFeedback(event.submitter, form, async () => {
                if (!file.files.length) throw new Error("Выберите прайс XLSX, XLSM, XLS, CSV, PDF или DOC.");
                await api("/api/v1/price-lists/upload", "POST", new FormData(form));
                location.reload();
            });
        });
        download.addEventListener("click", () => withFeedback(download, form, async () => {
            await api("/api/v1/sources/" + source.value + "/refresh", "POST");
            location.reload();
        }));
        online();
    }
    const active = [...document.querySelectorAll("[data-job]")].filter(
        card => ["queued", "running"].includes(card.dataset.status));
    if (active.length) {
        const poll = async () => {
            try {
                for (const card of active) {
                    const job = await api("/api/v1/jobs/" + card.dataset.job);
                    const vi = job.progress.vi;
                    if (vi && ["queued", "running"].includes(vi.work_status)) {
                        const label = card.querySelector("[data-vi-status]");
                        if (!label) {
                            location.reload();
                            return;
                        }
                        label.textContent = [
                            vi.stage, "HTTP " + (vi.requests || 0),
                            "Фразы " + (vi.done?.category || 0) + " из " + (vi.planned?.category || 0),
                            "Ожидают " + (vi.remaining ?? "—"),
                            "Неполных " + (vi.incomplete || 0),
                        ].join(" · ");
                        continue;
                    }
                    if (["succeeded", "failed", "cancelled"].includes(job.status)) {
                        location.reload();
                        return;
                    }
                    const retry = job.progress.retry_at;
                    const counts = job.progress.product_rows;
                    const scanned = job.progress.processed_rows;
                    const total = job.progress.total_rows;
                    card.querySelector("[data-progress]").textContent = [
                        job.progress.message || job.progress.stage || "Ожидает обработки",
                        retry ? new Date(retry).toLocaleString("ru-RU", {
                            timeZone: card.closest("[data-timezone]").dataset.timezone,
                        }) : "",
                        job.progress.reason || "",
                        counts ? counts + " строк" : scanned ? scanned + (total ? " из " + total : "") : "",
                    ].filter(Boolean).join(" · ");
                }
            } catch (error) {
                if (form) message(form, error.message, true);
            }
            setTimeout(poll, 3000);
        };
        setTimeout(poll, 1500);
    }
}
