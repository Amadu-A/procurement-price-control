// app/presentation/static/specification_characteristics.js
import {api, element} from "./api.js";

const statuses = {empty: "В исходной строке нет подтверждённых характеристик", not_required: "Извлечение не требовалось", error: "Ошибка извлечения характеристик"};
const pageSize = 32;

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
        title.append(element("small", "Позиция " + (item.row_id + 1)), element("strong", item.name),
            element("small", statuses[item.status] || "Характеристик: " + item.characteristics.length));
        details.append(title);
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
