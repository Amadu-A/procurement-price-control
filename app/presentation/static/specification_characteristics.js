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
    const hits = (v.confirmed_characteristics || []).map(f => [f.name,f.value,f.unit].filter(Boolean).join(" "));
    if (hits.length) section.append(element("small","Подтверждено — "+hits.join(", ")));
    if (notes.length) {
        const list = element("ul");
        list.append(...notes.map(note => element("li",note)));
        section.append(list);
    }
    return section;
}

export function characteristicsPanel(panel,navigate) {
    const tabs = Array.from(panel.querySelectorAll("[role=tab]"));
    const facts = panel.querySelector("#spec-facts");
    const json = panel.querySelector("pre");
    const pager = panel.querySelector("[data-pages]");
    const feedback = panel.querySelector("output");
    let data = null, page = 0, revision = 0, decisions = null, opened = null;
    function applyChoices() {
        if (!data) return;
        for (const item of data.items) {
            const row = decisions.get(String(item.row_id));
            if (!row) continue;
            const variants = (item.pricing?.variants || []).map(v => {
                const current = row.choices.find(choice => choice.offer_id===v.offer_id);
                return current ? {...v,...current} : v;
            });
            item.pricing = {...item.pricing,variants,selection_source:row.selection_source,
                pricing_eligibility:row.pricing_eligibility,match_status:row.match_status,
                selected_offer_id:row.selected_offer_id,reason:row.reason,warnings:row.warnings};
        }
        json.textContent = json.hidden ? "" : serialize();
    }
    const serialize = () => JSON.stringify(data, null, 2);

    function card(item) {
        const details = element("details");
        const key = String(item.row_id);
        details.dataset.fact = key;
        details.open = opened === key;
        const row = decisions.get(key);
        const title = element("summary");
        title.append(element("small", "Позиция " + (item.row_id + 1) + (item.excel_row ? " · Строка " + item.excel_row : "")), element("strong", item.name),
            element("small", statuses[item.status] || "Характеристик: " + item.characteristics.length));
        const offers = item.pricing?.variants || [];
        if (offers.length) title.append(element("small","Предложений — " + offers.length));
        details.append(title);
        title.addEventListener("click",() => {
            opened = details.open ? null : key;
            if (opened) {
                for (const other of facts.querySelectorAll(":scope > details[open]")) {
                    if (other !== details) other.open=false;
                }
                navigate(key);
            }
        });
        const notes = new Set([item.pricing?.reason, ...(item.pricing?.mapper_conflicts || [])]);
        for (const note of [...notes].filter(Boolean)) {
            const message = element("p", note);
            message.className = "spec-issue";
            details.append(message);
        }

        if (item.characteristics.length) {
            const table = element("dl");
            for (const fact of item.characteristics) {
                table.append(element("dt", fact.name),element("dd", [fact.value,fact.unit].filter(Boolean).join(" ")));
            }
            details.append(table);
        }
        const rejected = [];
        for (const v of offers) {
            const view = offerView(v);
            if (row?.selected_offer_id === v.offer_id) {
                view.prepend(element("strong","Выбранное предложение"));
                details.append(view);
            } else if (!v.selectable) rejected.push(view);
        }
        if (rejected.length) {
            const group=element("details");
            group.className="spec-rejected";
            group.append(element("summary","Отклонённые предложения ("+rejected.length+")"),...rejected);
            details.append(group);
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
        revision++; opened = null; data = null; page = 0; panel.hidden = true;
        feedback.textContent = ""; json.textContent = ""; facts.replaceChildren(); select(0);
    }
    function focus(key) {
        opened = key;
        if (!data) return;
        page = Math.floor(Number(key)/pageSize);
        select(0);
        const picked = facts.querySelector('[data-fact="' + key + '"]');
        if (picked) {
            facts.scrollTop += picked.getBoundingClientRect().top - facts.getBoundingClientRect().top;
            if (matchMedia("(max-width: 72rem)").matches) picked.scrollIntoView({block:"start"});
        }
    }
    return {clear,focus,update() {
        if (!data) return;
        const top = facts.scrollTop;
        applyChoices(); render(); facts.scrollTop = top;
    }, async load(path, rows) {
        clear();
        decisions=rows;
        const current = revision;
        try {
            const saved = await api(path);
            if (current !== revision) return;
            data = saved; applyChoices(); panel.hidden = false;
            if (opened) focus(opened); else select(0);
        } catch (error) {
            if (current !== revision) return;
            feedback.textContent = error.message; panel.hidden = false; copy.disabled = true;
        } finally {if (current === revision) copy.disabled = !data;}
    }};
}
