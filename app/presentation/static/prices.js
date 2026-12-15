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
        const online = () => { download.disabled = source.selectedOptions[0]?.dataset.online !== "yes"; };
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
                    if (["succeeded", "failed"].includes(job.status)) {
                        location.reload();
                        return;
                    }
                    const counts = job.progress.product_rows;
                    const scanned = job.progress.processed_rows;
                    const total = job.progress.total_rows;
                    card.querySelector("[data-progress]").textContent = [
                        job.progress.stage || "Ожидает обработки",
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
