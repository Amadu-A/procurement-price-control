// app/presentation/static/procurement.js
import {api, element, formValues, message, withFeedback} from "./api.js";

function candidateRow(candidate) {
    const row = element("tr");
    row.dataset.candidate = candidate.id;
    row.dataset.supplier = candidate.supplier_id ?? "";
    row.append(element("td", candidate.supplier_name + " · " + candidate.name));
    row.append(element("td", [candidate.price_with_vat ?? "Цена не указана", candidate.currency,
        candidate.price_unit, candidate.pack_quantity ? "упаковка " + candidate.pack_quantity : ""].filter(Boolean).join(" ")));
    for (const [field, label, type] of [["quantity", "Распределённое количество", "number"],
        ["excess", "Подтверждаю излишек", "checkbox"], ["delivery", "Доставка поставщика", "number"]]) {
        const cell = element("td");
        const input = element("input");
        input.type = type;
        input.name = field;
        if (type === "number") {
            input.min = "0";
            input.step = "any";
        }
        input.setAttribute("aria-label", label);
        cell.append(input);
        row.append(cell);
    }
    return row;
}

export function initializeProcurement() {
    const need = document.querySelector("[data-need]");
    if (!need) return;
    const allocate = document.querySelector("[data-allocate]");
    const preview = document.querySelector("[data-preview]");
    const mapper = document.querySelector("[data-mapper-job]");
    const mapperButton = need.querySelector("[data-need-mapper]");
    let path, revision, hash;
    let mapperStatus;
    need.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(event.submitter, need, async () => {
            preview.hidden = allocate.hidden = true;
            if (mapper) mapper.hidden = mapperButton.disabled = true;
            const values = formValues(need);
            const item = Object.fromEntries(["name", "article", "manufacturer", "onec_guid", "quantity", "unit"].map(field => {
                const value = values[field];
                delete values[field];
                return [field, value];
            }));
            values.items = [{external_line_id: "1", ...item}];
            const session = await api("/api/v1/procurements", "POST", values);
            path = "/api/v1/procurements/" + session.id;
            if (mapperButton) mapperButton.disabled = false;
            const match = await api(path + "/match", "POST");
            revision = match.revision;
            const rows = match.items.flatMap(item => item.candidates);
            allocate.querySelector("[data-candidates]").replaceChildren(...rows.map(candidateRow));
            allocate.hidden = !rows.length;
            if (!rows.length) message(need, "Подходящих предложений не найдено.");
        });
    });
    const readMapper = async () => {
        const status = await api(mapperStatus);
        message(mapper, "Состояние Mapper: " + status.status);
        if (!["complete", "ready_for_review", "approved"].includes(status.status)) return;
        const data = await api(mapperStatus + "/result");
        const list = element("ul");
        for (const row of data.items) {
            const chosen = row.selection;
            list.append(element("li", [row.external_line_id, row.source?.Caption,
                chosen?.name, chosen?.onec_guid, row.confirmed ? "Подтверждено в Mapper" : "Кандидат"].filter(Boolean).join(" · ")));
        }
        mapper.querySelector("[data-mapper-results]").replaceChildren(list);
    };
    mapperButton?.addEventListener("click", event => withFeedback(event.currentTarget, need, async () => {
        const job = await api(path + "/mapper", "POST");
        mapperStatus = job.status_url;
        mapper.hidden = false;
        await readMapper();
    }));
    mapper?.querySelector("[data-mapper-status]").addEventListener("click", event =>
        withFeedback(event.currentTarget, mapper, readMapper));
    allocate.addEventListener("submit", event => {
        event.preventDefault();
        withFeedback(event.submitter, allocate, async () => {
            preview.hidden = true;
            const rows = [...allocate.querySelectorAll("[data-candidate]")];
            const selections = rows.filter(row => Number(row.querySelector("[name=quantity]").value) > 0);
            const items = selections.map(row => ({
                candidate_id: row.dataset.candidate,
                quantity: row.querySelector("[name=quantity]").value,
                excess_confirmed: row.querySelector("[name=excess]").checked,
            }));
            if (!items.length) throw new Error("Введите количество для выбранных предложений.");
            const delivery = {};
            for (const row of selections) {
                const amount = row.querySelector("[name=delivery]").value;
                if (amount === "" || !row.dataset.supplier) continue;
                if (row.dataset.supplier in delivery && delivery[row.dataset.supplier] !== amount) {
                    throw new Error("Для одного поставщика укажите одну общую сумму доставки.");
                }
                delivery[row.dataset.supplier] = amount;
            }
            const saved = await api(path + "/allocations", "PUT", {revision, items});
            revision = saved.revision;
            const data = await api(path + "/preview", "POST", {
                revision, delivery, delivery_rule: "proportional_goods",
                contract_guid: allocate.elements.contract_guid.value || null,
                rates: JSON.parse(allocate.elements.rates.value || "{}"),
            });
            hash = data.hash;
            const blocks = data.plans.map(plan => {
                const block = element("article");
                block.append(element("h3", plan.supplier_name));
                for (const line of plan.lines) {
                    block.append(element("p", "Закупка " + line.purchase_quantity + " · " +
                        "излишек " + line.excess_quantity + " · товар " + (line.goods_total ?? "—") +
                        " " + (line.currency ?? "") + " · сопоставимая стоимость " + (line.comparison_total ?? "—")));
                    if (line.missing.length) block.append(element("p", line.missing.join(". ")));
                }
                if (plan.missing_onec_fields.length) block.append(element("p", "Для 1С: " + plan.missing_onec_fields.join(", ")));
                return block;
            });
            preview.querySelector("[data-preview-lines]").replaceChildren(...blocks);
            preview.hidden = false;
        });
    });
    preview.querySelector("[data-confirm]").addEventListener("click", event => {
        withFeedback(event.currentTarget, preview, async () => {
            const response = await api(path + "/confirm", "POST", {revision, preview_hash: hash});
            message(preview, "Зафиксировано планов: " + response.plans.length + ". Потребность: " + response.id);
        });
    });
}
