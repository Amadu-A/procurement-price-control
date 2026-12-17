// app/presentation/static/specification_characteristics.js
import {api, element} from "./api.js";

const pageSize = 32;
const fields = {Caption:"Наименование", Brand:"Бренд", Article:"Артикул", Note:"Примечание"};
const origins = {profile:"профиль", field:"поле документа", rule:"разбор строки", technical:"технический разбор",
    literal:"наименование", designation:"обозначение", vlm:"модель"};

function describe(quote, fact) {
    if (!fact.usage) return;
    const source = fields[fact.source] || fact.source;
    const method = (fact.origins || [fact.origin]).map(k => origins[k] || k).join(", ");
    const use = fact.usage.includes("comparison") ?
        (fact.usage.includes("search") ? "Поиск и сравнение" : "Сравнение") : "Поиск";
    quote.append(element("small",source + " · " + method), element("small",use));
    if (fact.original_name && fact.name !== fact.original_name) {
        quote.append(element("small","Исходное название — " + fact.original_name));
    }
    if (fact.resolution_source) {
        const methods = {general:"Группировка", canonical:"Точное имя", alias:"Алиас", redirect:"Перенаправление", original:"Исходное поле"};
        const sources = {json:"справочник",v22:"проверено в v22",operator:"оператор", source:"источник", general:"правило роли", abbreviation:"сокращение"};
        quote.append(element("small", [methods[fact.resolution], sources[fact.resolution_source] || fact.resolution_source,
            fact.scope, fact.role, fact.dictionary_revision && "рев. " + fact.dictionary_revision].filter(Boolean).join(" · ")));
    }
    if (fact.review === "deferred") quote.append(element("small","Уточнение имени отложено"));
    if (fact.suggestion) quote.append(element("small",(fact.search_hint ? "Подсказка поиска — " : "На проверке — ") + fact.suggestion));
    if (fact.compared_value) quote.append(element("small","Для сравнения — " + fact.compared_value));
    if (fact.limitation) quote.append(element("small",fact.limitation));
}

export function characteristicsPanel(panel, navigate) {
    const tabs = Array.from(panel.querySelectorAll("[role=tab]"));
    const facts = panel.querySelector("#spec-facts");
    const json = panel.querySelector("pre");
    const pager = panel.querySelector("[data-pages]");
    const feedback = panel.querySelector("output");
    let data = null, page = 0, revision = 0, opened = null;
    const serialize = () => JSON.stringify({items:data.items.map(({row_id,excel_row,name,characteristics}) =>
        ({row_id,excel_row,name,characteristics}))}, null, 2);

    function card(item) {
        const details = element("details");
        const key = String(item.row_id);
        details.dataset.fact = key;
        details.open = opened === key;
        const title = element("summary");
        title.append(element("small", "Позиция " + (item.row_id + 1) + (item.excel_row ? " · Строка " + item.excel_row : "")), element("strong", item.name));
        if (item.status === "error") title.append(element("small","Ошибка извлечения. Показаны только проверяемые данные исходной строки."));
        else if (item.status === "not_required") title.append(element("small","Извлечение отключено"));
        else if (!item.characteristics.length) title.append(element("small","Явные характеристики не найдены"));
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

        if (item.characteristics.length) {
            const table = element("dl");
            for (const fact of item.characteristics) {
                const value = element("dd");
                const text = fact.display_value || [fact.value, fact.unit].filter(Boolean).join(" ");
                if (fact.evidence) {
                    const quote = element("details");
                    quote.className = "spec-evidence";
                    quote.title = fact.evidence;
                    quote.append(element("summary",text),element("small","«" + fact.evidence + "»"));
                    describe(quote, fact);
                    value.append(quote);
                } else value.textContent = text;
                table.append(element("dt",fact.name),value);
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

    return {clear,focus,async load(path) {
        clear();
        const current = revision;
        try {
            const saved = await api(path);
            if (current !== revision) return;
            data = saved;
            panel.hidden = false;
            if (opened) focus(opened); else select(0);
        } catch (error) {
            if (current !== revision) return;
            feedback.textContent = error.message; panel.hidden = false; copy.disabled = true;
        } finally {if (current === revision) copy.disabled = !data;}
    }};
}
