// app/presentation/static/specification_characteristics.js
import {api, element} from "./api.js";

const statuses = {empty: "В исходной строке нет подтверждённых характеристик", not_required: "Извлечение не требовалось", error: "Ошибка извлечения характеристик"};
const pageSize = 32;

function offerView(v) {
    const section = element("section");
    section.className = "spec-variant";
    const labels = {exact:"Точное", preliminary:"Предварительное", conflict:"Несовместимое", insufficient:"Не подтверждено"};
    const status = v.pricing_eligibility === "reference_only" ? "Ориентир · не для заказа" : labels[v.match_status];
    const link = element("a", v.product_name || "Карточка товара");
    link.href = "/?product=" + encodeURIComponent(v.product_id);
    link.target = "_blank";
    link.rel = "noopener";
    const amount = value => Number(value).toLocaleString("ru-RU", {maximumFractionDigits: 8}) + " " + (v.currency || "");
    const cost = v.purchase_price ? amount(v.purchase_price) + " / " + (v.supplier_unit || "единица не подтверждена") : "Нет доступной цены";
    const order = v.supplier_quantity ? " × " + v.supplier_quantity + " = " + amount(v.total) : " · Партия не рассчитана";
    const codes = [v.supplier_name, v.product_article && "Артикул " + v.product_article,
        v.product_model && v.product_model !== v.product_article && "Модель " + v.product_model,
        v.supplier_sku && "SKU " + v.supplier_sku, v.source];
    section.append(link, element("small",codes.filter(Boolean).join(" · ")),
        element("strong",status + " · " + cost + order));
    const pressure = v.evidence?.["Номинальное давление"];
    if (pressure) {
        const sources = {supplier_title:"Название", supplier:"Поле поставщика", supplier_text:"Поле из текста", manufacturer:"Изготовитель", derived:"Расчёт"};
        section.append(element("small", Object.entries(pressure).map(([k,values]) =>
            (sources[k] || k) + " — PN " + values.join(", ")).join(" · ")));
    }
    const notes = [...new Set([...v.reasons, ...v.warnings, v.quantity_note].filter(Boolean))];
    if (notes.length) {
        const list = element("ul");
        list.append(...notes.map(note => element("li",note)));
        section.append(list);
    }
    return section;
}

export function characteristicsPanel(panel) {
    const tabs = Array.from(panel.querySelectorAll("[role=tab]"));
    const facts = panel.querySelector("#spec-facts");
    const json = panel.querySelector("pre");
    const pager = panel.querySelector("[data-pages]");
    const feedback = panel.querySelector("output");
    let data = null, page = 0, revision = 0;
    const serialize = () => JSON.stringify(data, null, 2);

    function card(item) {
        const details = element("details");
        const title = element("summary");
        title.append(element("small", "Позиция " + (item.row_id + 1) + (item.excel_row ? " · Строка " + item.excel_row : "")), element("strong", item.name),
            element("small", statuses[item.status] || "Характеристик: " + item.characteristics.length));
        const offers = item.pricing?.variants || [];
        if (offers.length) title.append(element("small","Предложений — " + offers.length));
        details.append(title);
        const notes = [item.pricing?.reason, ...(item.pricing?.mapper_conflicts || [])];
        for (const note of notes.filter(Boolean)) {
            const message = element("p", note);
            message.className = "spec-issue";
            details.append(message);
        }
        details.append(...offers.map(offerView));
        if (item.characteristics.length) {
            const table = element("dl");
            for (const fact of item.characteristics) {
                table.append(element("dt", fact.name),element("dd", [fact.value,fact.unit].filter(Boolean).join(" ")));
            }
            details.append(table);
        }
        return details;
    }
    function render() {
        const start = page * pageSize;
        facts.replaceChildren(...data.items.slice(start,start + pageSize).map(card));
        pager.hidden = data.items.length <= pageSize || facts.hidden;
        pager.querySelector("[data-prev]").disabled = page === 0;
        pager.querySelector("[data-next]").disabled = start + pageSize >= data.items.length;
        pager.querySelector("[data-page]").textContent = (start + 1) + "–" + Math.min(start + pageSize,data.items.length) + " из " + data.items.length;
    }
    function select(index) {
        tabs.forEach((tab,i) => {
            tab.setAttribute("aria-selected", String(i === index));
            tab.tabIndex = i === index ? 0 : -1;
        });
        facts.hidden = index !== 0;
        json.hidden = index !== 1;
        if (data) {
            if (index === 1 && !json.textContent) json.textContent = serialize();
            render();
        }
    }
    for (const [i,tab] of tabs.entries()) {
        tab.addEventListener("click", () => select(i));
        tab.addEventListener("keydown", event => {
            if (["ArrowLeft","ArrowRight","Home","End"].includes(event.key)) {
                event.preventDefault();
                const next = event.key === "Home" ? 0 : event.key === "End" ? 1 : 1-i;
                select(next); tabs[next].focus();
            }
        });
    }
    pager.querySelector("[data-prev]").addEventListener("click", () => {page--; render();});
    pager.querySelector("[data-next]").addEventListener("click", () => {page++; render();});
    const copy = panel.querySelector("[data-copy]");
    copy.addEventListener("click", async () => {
        const value = serialize();
        try {
            if (!navigator.clipboard) throw new Error();
            await navigator.clipboard.writeText(value);
        } catch {
            const field = element("textarea");
            field.className = "clipboard-field";
            field.value = value; panel.append(field); field.select();
            const ok = document.execCommand("copy");
            field.remove(); copy.focus();
            if (!ok) {select(1); feedback.textContent = "Выделите и скопируйте JSON во вкладке."; return;}
        }
        feedback.textContent = "JSON скопирован";
    });
    function clear() {
        revision++; data = null; page = 0; panel.hidden = true;
        feedback.textContent = ""; json.textContent = ""; facts.replaceChildren(); select(0);
    }
    return {clear, async load(path) {
        clear();
        const current = revision;
        try {
            const saved = await api(path);
            if (current !== revision) return;
            data = saved; select(0); panel.hidden = false;
        } catch (error) {
            if (current !== revision) return;
            feedback.textContent = error.message; panel.hidden = false; copy.disabled = true;
        } finally {if (current === revision) copy.disabled = !data;}
    }};
}
