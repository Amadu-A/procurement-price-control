// app/presentation/static/actions.js
import {api, element, formValues, message, withFeedback} from "./api.js";
import {initializeCatalog} from "./catalog.js";
import {initializePrices} from "./prices.js";
import {initializeProcurement} from "./procurement.js";
import {initializeSuppliers} from "./suppliers.js";

document.querySelectorAll("form[data-json]").forEach(form => {
    form.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(event.submitter, form, async () => {
            await api(form.dataset.json, form.dataset.method || "POST", formValues(form));
            if (form.closest("[data-match-search]") || form.dataset.json.includes("product-mappings")) {
                message(form, "Связь подтверждена.");
            } else {
                location.reload();
            }
        });
    });
});

document.querySelector("[data-logout]")?.addEventListener("click", async event => {
    await withFeedback(event.currentTarget, document.body, async () => {
        await api("/api/v1/operator/logout", "POST");
        location.assign("/");
    });
});

const historyMoney = new Intl.NumberFormat("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const historyDate = new Intl.DateTimeFormat("ru-RU");

document.addEventListener("toggle", async event => {
    const details = event.target;
    if (!details.matches("details[data-history]") || !details.open || details.dataset.loaded) return;
    details.dataset.loaded = "loading";
    const target = details.querySelector("[data-history-content]");
    try {
        const batches = await Promise.all(Array.from(details.querySelectorAll("[data-history-offer]"), async source => {
            const rows = await api("/api/v1/offers/" + source.dataset.historyOffer + "/history");
            return rows.map(row => {
                const name = row.source_name || source.dataset.sourceName;
                const sku = name === source.dataset.sourceName ? source.dataset.sku : "";
                return {...row, series: [name, sku].filter(Boolean).join(" · ")};
            });
        }));
        const rows = batches.flat().sort((a,b) => new Date(b.created_at) - new Date(a.created_at));
        const list = element("ul");
        for (const row of rows) {
            const quote = row.quote;
            const date = historyDate.format(new Date(row.created_at));
            const currency = quote.currency === "RUB" ? "₽" : (quote.currency || "");
            const price = quote.amount == null ? quote.label : [quote.label, historyMoney.format(quote.amount), currency].filter(Boolean).join(" ");
            const parts = [date, row.series, price];
            if (row.source_terms?.price_date) {
                parts.push("Цена на " + historyDate.format(new Date(row.source_terms.price_date + "T12:00:00")));
            }
            const terms = row.source_terms;
            if (terms?.newinex || terms?.oem_confirmed === false) {
                if (terms.file_date) parts.push("Дата файла " + historyDate.format(new Date(terms.file_date + "T12:00:00")));
                else if (terms.source_period) parts.push("Год файла " + terms.source_period);
                if (terms.oem_price != null) {
                    const unit = terms.oem_currency ?? row.currency;
                    parts.push(["OEM", historyMoney.format(terms.oem_price), unit === "RUB" ? "₽" : unit].filter(Boolean).join(" "));
                    parts.push("Условия применения не подтверждены");
                } else parts.push("OEM не указана");
            }
            const first = row.source_terms?.metallservis && quote.amount == null ? 0 : 1;
            for (const other of (row.prices || []).slice(first)) {
                if (other.field === "price_without_vat" && quote.secondary != null) continue;
                parts.push(other.label + " " + historyMoney.format(other.amount) + (other.currency ? " " + (other.currency === "RUB" ? "₽" : other.currency) : ""));
            }
            if (quote.secondary != null) parts.push("Без НДС " + historyMoney.format(quote.secondary) + (currency ? " " + currency : ""));
            if (quote.note) parts.push(quote.note);
            if (row.source_terms?.ldrf) {
                if (row.source_terms.unconfirmed_price_unit) parts.push("Единица цены не подтверждена");
                const stocks = row.source_terms.warehouseStocks;
                if (!stocks.length) parts.push("Нет в наличии");
                for (const stock of stocks) {
                    parts.push(stock.warehouseName + " — " + String(stock.availableQuantity).replace(".", ","));
                }
            }
            if (row.source_type === "purchase_history") parts.push("История закупок 1С");
            list.append(element("li", parts.join(" · ")));
        }
        target.replaceChildren(list);
        details.dataset.loaded = "true";
    } catch (error) {
        delete details.dataset.loaded;
        target.textContent = error.message;
    }
}, true);

const agreementForm = document.querySelector("[data-agreement-form]");
document.querySelector("[data-agreement-new]")?.addEventListener("click", () => {
    agreementForm.reset();
    delete agreementForm.dataset.id;
    agreementForm.hidden = false;
    agreementForm.elements.name.focus();
});
document.querySelectorAll("[data-agreement-edit]").forEach(button => {
    button.addEventListener("click", () => withFeedback(button, agreementForm, async () => {
        const rows = await api("/api/v1/agreements" + location.search);
        const data = rows.find(row => row.id === button.dataset.agreementEdit);
        if (!data) throw new Error("Соглашение не найдено.");
        agreementForm.reset();
        agreementForm.dataset.id = data.id;
        const ruleFields = ["discount_type", "discount_value", "currency", "min_quantity", "min_amount",
            "amount_basis", "priority", "stacking_mode", "enabled", "whole_supplier", "scopes"];
        for (const input of agreementForm.elements) {
            if (!input.name || input.type === "file" || !(input.name in data)) continue;
            if (input.type === "checkbox") input.checked = data[input.name];
            else if (input.name === "rules") input.value = JSON.stringify(data.rules.map(
                rule => Object.fromEntries(ruleFields.map(key => [key, rule[key]]))), null, 2);
            else input.value = data[input.name] ?? "";
        }
        agreementForm.hidden = false;
        agreementForm.elements.name.focus();
    }));
});
agreementForm?.addEventListener("submit", event => {
    event.preventDefault();
    withFeedback(event.submitter, agreementForm, async () => {
        const values = formValues(agreementForm);
        values.rules = values.rules ? JSON.parse(values.rules) : [];
        if (values.percentage !== null) {
            values.rules.push({discount_type: "percentage", discount_value: values.percentage, whole_supplier: true});
        }
        delete values.percentage;
        const ident = agreementForm.dataset.id;
        const file = agreementForm.elements.file.files[0];
        if (file) {
            const body = new FormData();
            body.append("metadata", JSON.stringify(values));
            body.append("file", file);
            if (ident) body.append("agreement_id", ident);
            await api("/api/v1/agreements/import", "POST", body);
        } else {
            await api("/api/v1/agreements" + (ident ? "/" + ident : ""), ident ? "PATCH" : "POST", values);
        }
        location.reload();
    });
});

const search = document.querySelector("[data-match-search]");
async function find(mapper, button) {
    await withFeedback(button, search, async () => {
        const query = search.elements.q.value.trim();
        if (!query) throw new Error("Введите название или артикул.");
        const results = await api((mapper ? "/api/v1/mapper/catalog" : "/api/v1/products") + "?q=" + encodeURIComponent(query));
        message(search, results.status === "disabled" ? "Mapper не настроен." : "Найдено: " + (results.total ?? results.items.length));
        const target = search.querySelector("[data-match-results]");
        target.replaceChildren(...results.items.map(row => {
            const item = element("li", [row.name, row.article ?? row.code, row.id ?? row.guid,
                row.onec_guid ? "GUID 1С: " + row.onec_guid : ""].filter(Boolean).join(" · "));
            if (!mapper) {
                const link = element("a", "Предложения");
                link.href = "/?product=" + encodeURIComponent(row.id) + "#offers";
                item.append(" ", link);
            }
            return item;
        }));
    });
}
search?.addEventListener("submit", event => {
    event.preventDefault();
    find(false, event.submitter);
});
document.querySelector("[data-mapper-search]")?.addEventListener("click", event => find(true, event.currentTarget));
initializeCatalog();
initializeSuppliers();
initializePrices();
initializeProcurement();
