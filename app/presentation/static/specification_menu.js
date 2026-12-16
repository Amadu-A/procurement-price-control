// app/presentation/static/specification_menu.js
// Коммерческие данные приходят с сервера. Здесь только форматирование и клавиатурное управление.
import {element} from "./api.js";

export function money(value, currency) {
    if (value == null) return "—";
    return Number(value).toLocaleString("ru-RU", {minimumFractionDigits:2,maximumFractionDigits:12})
        + " " + (currency === "RUB" ? "₽" : currency);
}

function flag(value) {
    if (value?.pricing_eligibility === "reference_only") return "reference";
    return value?.match_status || "empty";
}

function hint(value) {
    return [...new Set([...(value?.reasons || []), ...(value?.warnings || [])].filter(Boolean))].join(" ");
}

function label(value) {
    const title = {reference:"Ценовой ориентир. Требуется подтверждение до заказа",
        preliminary:"Предварительное соответствие", exact:"Точное соответствие",
        empty:"Без цены"}[flag(value)];
    return [title, hint(value)].filter(Boolean).join(". ");
}

function link(v) {
    const a = element("a","↗");
    a.className = "spec-choice__link";
    a.href = "/?product=" + encodeURIComponent(v.product_id);
    a.target = "_blank";
    a.rel = "noopener";
    a.title = "Открыть карточку товара в новой вкладке";
    a.setAttribute("aria-label", a.title + " — " + v.product_name);
    return a;
}

function tariff(v) {
    const unit = (v.supplier_unit || "ед.").replace(/\s*\([^)]+\)$/, "");
    return money(v.purchase_price,v.currency) + "/" + unit;
}

function lot(v, withTotal = true) {
    const detail = (v.supplier_unit || "ед.").replace(/\s*\(([^)]+)\)$/," × $1");
    return v.supplier_quantity + " " + detail + (withTotal ? " · " + money(v.total,v.currency) : "");
}

function action(text, cls) {
    const b = element("button",text);
    b.type = "button";
    b.className = cls;
    return b;
}

// Строка сохраняет исходное количество даже при продаже только целыми упаковками.
export function reviewRow(row, navigate, open) {
    const tr = element("tr");
    tr.dataset.rowId = row.row_id;
    const source = element("th");
    source.scope = "row";
    const name = action(row.name,"spec-table__name");
    name.title = "Проверить характеристики и расхождения. " + row.name;
    name.addEventListener("click", () => navigate(row.row_id));
    source.append(name,element("small","Количество " + [row.quantity, row.unit].filter(Boolean).join(" ")));
    const product = element("td");
    const price = element("td");
    const v = row.selected_offer_id ? row.choices[0] : null;
    const manual = row.selection_source !== "automatic";
    const wrapper = element("div");
    wrapper.className = "spec-choice";
    const available = row.choices.length || manual;
    const trigger = available ? action("", "spec-choice__trigger") : element("span");
    const desc = element("span");
    const text = v?.product_name || (available ? "Без цены" : "Предложения не найдены");
    const detail = v?.supplier_name || row.reason || "Выберите предложение для оценки";
    desc.append(element(v ? "strong" : "span",text), element("small",detail));
    trigger.dataset.quality = flag(v);
    trigger.title = [text, v ? label(v) : detail, manual ? "Изменено вручную" : ""].filter(Boolean).join(". ");
    if (available) {
        trigger.setAttribute("aria-controls","spec-menu");
        trigger.setAttribute("aria-expanded","false");
        trigger.setAttribute("aria-label",trigger.title);
        trigger.dataset.select = row.row_id;
        trigger.addEventListener("click", () => open(trigger,row));
    } else {
        trigger.className = "spec-choice__empty";
    }
    trigger.append(desc);
    if (manual) {
        const icon = element("span","✎");
        icon.title = "Изменено вручную";
        icon.className = "spec-choice__manual";
        trigger.append(icon);
    }
    wrapper.append(trigger);
    if (v) wrapper.append(link(v));
    product.append(wrapper);
    if (v) price.append(element("strong",tariff(v)),element("small",lot(v)));
    else price.append("—");
    tr.append(source,product,price);
    return tr;
}

// Меню находится за пределами области прокрутки, поэтому доступно и в нижней строке.
export function offerMenu(box, commit) {
    let anchor = null, rect;
    function close(focus = false) {
        if (!anchor) return;
        box.hidden = true;
        anchor.setAttribute("aria-expanded","false");
        if (focus) anchor.focus({preventScroll:true});
        anchor = null;
        box.replaceChildren();
    }
    function position() {
        const r = anchor.getBoundingClientRect();
        rect = r;
        const width = Math.min(Math.max(465,r.width),innerWidth - 20);
        box.style.width = width + "px";
        box.style.left = Math.max(10,Math.min(r.left,innerWidth - width - 10)) + "px";
        const above = r.top - 14, below = innerHeight - r.bottom - 14;
        const up = below < box.scrollHeight && above > below;
        box.style.maxHeight = Math.max(100,up ? above : below) + "px";
        box.style.top = (up ? Math.max(8,r.top - box.offsetHeight - 5) : r.bottom + 5) + "px";
    }
    function open(button,row) {
        const same = anchor === button;
        close();
        if (same) return;
        anchor = button;
        anchor.setAttribute("aria-expanded","true");
        function option(text, kind, id = null) {
            const b = action(text,"spec-menu__" + (id ? "product" : "action"));
            b.addEventListener("click", () => {
                close(true);
                commit({row_id:row.row_id,action:kind,...(id ? {offer_id:id} : {})});
            });
            return b;
        }
        for (const v of row.choices) {
            const group = element("div");
            group.className = "spec-menu__entry";
            const selected = row.selected_offer_id === v.offer_id;
            group.classList.toggle("is-current",selected);
            const pick = option("", "select", v.offer_id);
            pick.setAttribute("aria-pressed",String(selected));
            pick.title = label(v);
            const prefix = !selected && flag(v)==="reference" ? "В бюджет +" : "";
            const cost = element("strong",prefix + money(v.total,v.currency));
            const title = element("strong",(selected ? "✓ " : "") + v.product_name);
            const context = element("small",v.supplier_name + " · " + (v.product_article || v.supplier_sku || v.supplier_unit));
            const status = element("small",label(v));
            status.className = "spec-menu__status";
            pick.append(title,cost,context,element("small",tariff(v)+" · "+lot(v,false)),status);
            group.append(pick,link(v));
            box.append(group);
        }
        if (row.selection_source !== "cleared") box.append(option("Оставить без цены","clear"));
        if (row.selection_source !== "automatic") box.append(option("Вернуть автоматический выбор","reset"));
        box.hidden=false;
        position();
        box.scrollTop=0;
        box.querySelector("button").focus({preventScroll:true});
    }
    box.addEventListener("keydown", e => {
        const items = [...box.querySelectorAll("button")];
        const k = items.indexOf(document.activeElement);
        const to = {Home:0, End:items.length-1,ArrowDown:(k+1)%items.length,ArrowUp:(k+items.length-1)%items.length};
        if (e.key in to) {
            e.preventDefault();
            items[to[e.key]].focus();
        }
    });
    document.addEventListener("keydown", e => { if (e.key==="Escape" && anchor) close(true); });
    for (const event of ["pointerdown","focusin"]) document.addEventListener(event,e => {
        if (anchor && !anchor.contains(e.target) && !box.contains(e.target)) close();
    });
    window.addEventListener("resize",() => { if (anchor) position(); });
    document.addEventListener("scroll", e => {
        if (!anchor || box.contains(e.target)) return;
        const r = anchor.getBoundingClientRect();
        if (r.top !== rect.top || r.left !== rect.left) close();
    },true);
    return {open,close};
}
