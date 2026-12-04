// app/presentation/static/actions.js
import {api, element, formValues, message, withFeedback} from "./api.js";
import {initializePrices} from "./prices.js";
import {initializeProcurement} from "./procurement.js";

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

document.querySelectorAll("[data-history]").forEach(details => {
    details.addEventListener("toggle", async () => {
        if (!details.open || details.dataset.loaded) return;
        const target = details.querySelector("[data-history-content]");
        try {
            const rows = await api("/api/v1/offers/" + details.dataset.history + "/history");
            const list = element("ul");
            for (const row of rows) {
                const date = new Intl.DateTimeFormat("ru-RU").format(new Date(row.created_at));
                list.append(element("li", date + " · " +
                    (row.price_with_vat ?? row.price_without_vat ?? row.listed_price ?? "Цена не указана") +
                    " " + (row.currency ?? "") + " · " +
                    (row.source_type === "purchase_history" ? "История закупок 1С" : "Прайс")));
            }
            target.replaceChildren(list);
            details.dataset.loaded = "true";
        } catch (error) {
            target.textContent = error.message;
        }
    });
});

document.querySelectorAll("[data-supplier-details]").forEach(details => {
    details.addEventListener("toggle", async () => {
        const holder = details.querySelector("[data-sources]");
        if (!details.open || !holder || holder.dataset.loaded) return;
        try {
            const sources = await api("/api/v1/suppliers/" + details.dataset.id + "/sources");
            holder.replaceChildren(...sources.map(makeSource));
            holder.dataset.loaded = "true";
        } catch (error) {
            holder.textContent = error.message;
        }
    });
});

function makeSource(source) {
    const form = element("form");
    form.className = "form";
    form.append(element("strong", source.name));
    for (const [name, label] of [["name", "Название"], ["url", "Адрес источника"], ["config", "Параметры формата (JSON)"], ["enabled", "Интернет-обновление"], ["full_catalog", "Полный каталог серии"]]) {
        const field = element("label", label);
        const control = element(name === "config" ? "textarea" : "input");
        control.name = name;
        if (typeof source[name] === "boolean") {
            control.type = "checkbox";
            control.checked = source[name];
        } else {
            control.value = name === "config" ? JSON.stringify(source.config, null, 2) : source[name] ?? "";
        }
        if (name === "config") control.dataset.parse = "json";
        field.append(control);
        form.append(field);
    }
    const save = element("button", "Сохранить источник");
    save.className = "button";
    save.title = "Обновить адрес, формат и доступность ручного импорта";
    const refresh = element("button", "Получить прайс");
    refresh.type = "button";
    refresh.className = "button";
    refresh.title = "Скачать прайс и обработать новые цены";
    refresh.disabled = !source.enabled || !source.url;
    refresh.addEventListener("click", () => withFeedback(refresh, form, async () => {
        await api("/api/v1/sources/" + source.id + "/refresh", "POST");
        location.assign("/prices");
    }));
    const output = element("output");
    output.dataset.message = "";
    output.setAttribute("aria-live", "polite");
    form.append(save, refresh, output);
    form.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(save, form, async () => {
            await api("/api/v1/sources/" + source.id, "PATCH", formValues(form));
            location.reload();
        });
    });
    return form;
}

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
initializePrices();
initializeProcurement();
