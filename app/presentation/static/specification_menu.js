// app/presentation/static/specification_menu.js
// Коммерческие данные приходят с сервера. Здесь только форматирование и клавиатурное управление.
import {element} from "./api.js";

export function money(value, currency) {
    if (value == null) return "—";
    return Number(value).toLocaleString("ru-RU", {minimumFractionDigits:2,maximumFractionDigits:12})
        + " " + (currency === "RUB" ? "₽" : currency || "валюта не указана");
}

function flag(value) {
    if (value?.verified===false) return "empty";
    if (value?.manual_reference) return "reference";
    if (value?.manual_only) return "empty";
    if (value?.pricing_eligibility === "reference_only") return "reference";
    return value?.match_status || "empty";
}

function hint(value) {
    return [...new Set([value?.reason, ...(value?.reasons || []), ...(value?.warnings || [])].filter(Boolean))].join(" · ");
}

function label(value) {
    const title = {reference:"Ценовой ориентир. Требуется подтверждение до заказа",
        preliminary:"Предварительное соответствие", exact:"Точное соответствие",
        empty:value?.verified===false ? "Не подтверждено" : value?.manual_only ? "Только ручной выбор для бюджета" : "Без цены"}[flag(value)];
    return [title, hint(value)].filter(Boolean).join(". ");
}

function link(v) {
    const a = element("a","↗");
    a.className = "spec-choice__link";
    const local = v.product_id && v.source_type!=="web";
    if (local) {
        const query = new URLSearchParams({product:v.product_id});
        if (v.offer_id && v.offer_version_id) {
            query.set("offer",v.offer_id);
            query.set("version",v.offer_version_id);
        }
        a.href = "/?"+query;
    } else {
        const address = v.web_offer_url || v.source_url;
        let url;
        try { url = new URL(address); }
        catch { return document.createDocumentFragment(); }
        if (!["http:","https:"].includes(url.protocol) || url.username || url.password) return document.createDocumentFragment();
        a.href = url.href;
    }
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.title = local ? "Открыть карточку товара в новой вкладке" : "Открыть страницу продавца";
    a.setAttribute("aria-label", a.title + " — " + v.product_name);
    return a;
}

function tariff(v) {
    if (v.tariff_decision?.status==="ambiguous") return "Несколько тарифов";
    if (v.tariff_decision?.status==="unknown") return "Тариф не установлен";
    const value=v.raw_price ?? v.purchase_price;
    if (value==null) return "Цена не указана";
    return money(value,v.currency) + " / " + (v.raw_unit || v.supplier_unit || "единица не подтверждена");
}

function lot(v) {
    return v.supplier_quantity==null ? "" : [v.supplier_quantity,v.supplier_unit].filter(Boolean).join(" ");
}

function amounts(v, row) {
    const source=v.source_unit_price!=null && (v.source_unit || row.unit) ?
        money(v.source_unit_price,v.currency) + " / " + (v.source_unit || row.unit) : "";
    const vendor=tariff(v);
    return [source || vendor, source && vendor!==source && "У продавца " + vendor, v.total!=null && lot(v)].filter(Boolean);
}

function freshness(v) {
    const source = {saved:"Сохранённая цена", file:"Прайс",updated:"Проверено",failed:"Обновить не удалось",withdrawn:"Тариф отозван"};
    const date=v.price_date ? v.price_date.split("-").reverse().join(".") : "";
    const web=v.source_type==="web";
    const checked=v.checked_at && (web || v.refresh_status==="updated") ? new Date(v.checked_at).toLocaleString("ru-RU",{dateStyle:"short",timeStyle:"short"}) : "";
    if (web) return [v.region || "Регион не подтверждён",checked ? "Проверка "+checked : date].filter(Boolean).join(" · ");
    return [v.quote_warning ? "Обновить не удалось" : source[v.refresh_status], checked, date && "Цена от "+date].filter(Boolean).join(" · ");
}

function differences(v) {
    const tags=new Set();
    const lines=[];
    function append(text, prefix="") {
        if (!text || tags.has(text)) return;
        tags.add(text);
        lines.push(element("li",prefix+text));
    }
    for (const text of v.conflicts||[]) append(text,"Несовпадение · ");
    for (const text of v.missing_details||[]) append(text,"Нет подтверждения · ");
    for (const f of v.unconfirmed_characteristics||[]) {
        if (typeof f==="string") append(f);
        else if (f.name) append([f.name, f.required_value, f.candidate_value||"нет данных"].filter(Boolean).join(" · "));
    }
    for (const text of [...(v.source_conflicts||[]), ...(v.conflicting_characteristics||[]), ...(v.differences||[]),
        ...(v.reasons||[]), ...(v.warnings||[]),v.reason,v.technical_comment,v.calculation_error,v.quantity_note]) append(text);
    if (!lines.length) return null;
    const details=element("details"), list=element("ul");
    details.className="spec-menu__notes";
    list.append(...lines);
    // Условия каждого тарифа приходят в warnings вместе с теми же подписями, что в Excel.
    const title=v.tariff_options?.length ? "Тарифы и условия" : "Расхождения и условия";
    details.append(element("summary",title+" ("+lines.length+")"),list);
    return details;
}

function action(text, cls) {
    const b = element("button",text);
    b.type = "button";
    b.className = cls;
    return b;
}

// Строка сохраняет исходное количество даже при продаже только целыми упаковками.
export function reviewRow(row, navigate, open, controls) {
    const tr = element("tr");
    tr.dataset.rowId = row.row_id;
    const source = element("th");
    source.scope = "row";
    const name = action(row.name,"spec-table__name");
    name.title = "Показать характеристики из исходного наименования. " + row.name;
    name.addEventListener("click", () => navigate(row.row_id));
    source.append(name,element("small","Количество " + [row.quantity, row.unit].filter(Boolean).join(" ")));
    tr.append(source);
    const pending=["running","paused"].includes(row.web_status);
    const progress=controls?.paused ? "Поиск на паузе" : "Идёт проверка…";
    if (controls?.search) {
        const run=action(pending ? progress : row.web_status ? "Повторить поиск" : "Сравнить в интернете","spec-web-link");
        run.title="Платный поиск в Kimi передаст полное наименование этой позиции, артикул, бренд, регион, количество и единицу измерения при наличии";
        run.dataset.running=String(pending);
        run.disabled=Boolean(controls.blocked) || pending;
        run.addEventListener("click",()=>controls.search(row.row_id));
        source.append(run);
    }
    const dual=controls?.dual;
    if (dual && row.needs_source) source.append(element("small","Выберите источник"));
    if (dual && row.selection_source==="cleared") source.append(element("small","Оставлено без цены"));
    const cleared=row.selection_source==="cleared";
    if (dual && !cleared && row.comparison.status!=="single") {
        const info=element("small", (row.comparison.status==="equal" ? "Одинаковая сумма · " : "") + row.comparison.reason);
        info.className="spec-comparison";
        source.append(info);
    }
    for (const side of dual ? ["local","web"] : ["local"]) {
        const product = element("td"), price = element("td");
        const web=side==="web";
        const selected=row.selected_source===side;
        const values=web ? row.web_choices : row.choices.filter(item => item.source_type!=="web");
        // В том числе null после явного снятия. Порядок меню не определяет результат выгрузки.
        const v=row.display_by_source[side];
        const suggested=row.unconfirmed && v && (row.display_offer?.source_type==="web")===web;
        const manual=row.selection_source!=="automatic";
        const wrapper = element("div");
        wrapper.className = "spec-choice";
        const available = values.length || (!controls?.frozen && !web && (manual || v));
        const trigger = available ? action("", "spec-choice__trigger") : element("span");
        const desc = element("span");
        const emptyLocal = row.search_warning ? "Поиск ограничен" : "Нет предложений";
        const text = v?.product_name || (cleared ? "Без цены" : !web ? emptyLocal :
            pending ? progress : !row.web_status ? "Не проверялось" : "Подходящих предложений нет");
        const detail = v ? [v.supplier_name, v.product_article || v.product_mpn || v.supplier_sku,
            !values.length && v.reason].filter(Boolean).join(" · ") :
            cleared ? "" : web ? row.web_reason?.replace(/^Подходящих предложений нет\.?\s*/, "") :
                row.search_warning ? row.reason || row.search_warning : row.legacy_hint || row.reason;
        desc.append(element(v ? "strong" : "span", text));
        if (detail && detail!==text) desc.append(element("small",detail));
        trigger.dataset.quality=flag(v);
        trigger.title=[text, v ? label(v) : detail, manual && selected ? "Изменено вручную" : ""].filter(Boolean).join(". ");
        if (available) {
            trigger.setAttribute("aria-controls","spec-menu");
            trigger.setAttribute("aria-expanded","false");
            trigger.setAttribute("aria-label",trigger.title);
            trigger.dataset.select = row.row_id;
            trigger.addEventListener("click", () => open(trigger,{...row,choices:values,frozen:controls.frozen}));
        } else trigger.className="spec-choice__empty";
        trigger.append(desc);
        if (manual && selected) {
            const icon = element("span","✎");
            icon.title = "Изменено вручную";
            icon.className = "spec-choice__manual";
            trigger.append(icon);
        }
        wrapper.append(trigger);
        if (v) wrapper.append(link(v));
        product.dataset.sideName=side;
        if (v && dual) {
            const mark=element("label");
            mark.className="spec-web-mark";
            const pick=element("input");
            pick.type="radio";
            pick.name="source-"+row.row_id;
            pick.value=side;
            pick.checked=selected && !row.needs_source;
            const rates=v.tariff_decision?.provider==="metallservis" && v.tariff_decision.manual;
            pick.disabled=controls.frozen || !v.offer_id || v.selectable===false || v.verified===false || rates;
            pick.setAttribute("aria-label",(web ? "Интернет" : "База")+" · "+row.name);
            pick.addEventListener("change",()=>{
                for (const input of tr.querySelectorAll("input[type=radio]")) input.checked=input.value===row.selected_source && !row.needs_source;
                controls.choose({row_id:row.row_id,action:"select",offer_id:v.offer_id});
            });
            mark.append(pick,element("span", (selected ? (row.needs_source ? "Предложено · " : "Выбрано · ") : "")+
                (v.verified===false ? "Не подтверждено" : v.manual_only ? "Только для бюджета" :
                    v.relation==="analogue" ? "Аналог" : v.match_status==="exact" ? "То же изделие" : "Проверить соответствие")));
            product.append(mark);
            product.classList.toggle("is-chosen",selected);
        }
        product.append(wrapper);
        if (!web && row.article_note) product.append(element("small", row.article_note));
        if (!web && v?.search_note && (!row.article_note || v.found_by?.includes("name"))) {
            product.append(element("small",v.search_note));
        }
        if (web && v) {
            product.append(element("small",freshness(v)));
            if (v.reason && v.reason!==v.calculation_error) product.append(element("small",v.reason));
        }
        if (selected && row.manual_reference) {
            const badge=element("small","Выбрано вручную · ориентир");
            badge.className="spec-choice__budget";
            product.append(badge);
        } else if (suggested) {
            product.append(element("small","Без подтверждения · не включено в итог"));
        } else if (v && (v.pricing_eligibility==="reference_only" || v.relation==="analogue" || v.match_status==="preliminary")) {
            const caption=v.pricing_eligibility==="reference_only" ? "Ориентир" : "Предварительно";
            product.append(element("small",[caption,!dual && v.relation==="analogue" ? "Аналог" : "",...(v.differences||[])].filter(Boolean).join(" · ")));
        }
        if (v) {
            if (web && v.verified===false) {
                const note=element("small","Цена не подтверждена");
                note.className="spec-unverified";
                price.append(note);
            }
            const [unit,...details]=amounts(v,row);
            price.append(element("strong",unit));
            for (const note of details) price.append(element("small",note));
            if (v.total!=null) price.append(element("b",money(v.total,v.currency)));
            else price.append(element("small",v.calculation_error || (!web && row.reason) || "Нет цены партии"));
            if (!web && freshness(v)) price.append(element("small",freshness(v)));
            if (Number(v.excess_quantity)>0) price.append(element("small","Излишек "+v.excess_quantity+" "+row.unit));
            if (v.split_delivery) price.append(element("small","Составная поставка. Уточнить раскрой"));
            if (dual && row.comparison.winner===side && row.display_by_source.web?.verified!==false) {
                price.className="spec-cheaper";
                price.append(element("small","Дешевле на "+money(row.comparison.difference,row.comparison.currency)+(row.comparison.estimated ? " · оценка" : "")));
            }
        } else price.append("—");
        tr.append(product,price);
    }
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
        function option(text, kind, id = null, rate = null) {
            const b = action(text,"spec-menu__" + (id ? "product" : "action"));
            b.addEventListener("click", () => {
                close(true);
                commit({row_id:row.row_id,action:kind,...(id ? {offer_id:id} : {}),...(rate ? {tariff_id:rate} : {})});
            });
            return b;
        }
        for (const v of row.choices) {
            const group = element("div");
            group.className = "spec-menu__entry";
            const selected = row.selected_offer_id === v.offer_id;
            group.classList.toggle("is-current",selected);
            const pick = option("", "select", v.offer_id);
            const rates=v.tariff_decision?.provider==="metallservis" && v.tariff_decision.manual;
            pick.disabled = row.frozen || v.selectable === false || v.verified === false || rates;
            pick.setAttribute("aria-pressed",String(selected));
            pick.title = label(v);
            const prefix = !pick.disabled && !selected && v.total!=null && flag(v)==="reference" ? "В бюджет +" : "";
            const cost = element("strong",prefix + money(v.total,v.currency));
            const title = element("strong",(selected ? "✓ " : "") + v.product_name);
            const context = element("small",[v.supplier_name,v.search_note || (v.product_article && "Арт. "+v.product_article),v.supplier_sku && "SKU "+v.supplier_sku].filter(Boolean).join(" · "));
            const issue = v.calculation_error || v.conflicts?.[0] || v.missing_details?.[0];
            const status = element("small",v.verified===false ?
                ["Цена не подтверждена",issue || hint(v)].filter(Boolean).join(" · ") : issue || label(v));
            status.className = "spec-menu__status";
            const info=v.total==null ? "Исходный тариф · "+tariff(v) : amounts(v,row).join(" · ");
            pick.append(title,cost,context,element("small",info),status);
            if (freshness(v)) pick.append(element("small",freshness(v)));
            group.append(pick,link(v));
            if (rates && v.tariff_options?.length) {
                const list=element("div");
                list.className="spec-menu__notes";
                for (const t of v.tariff_options) {
                    const active=selected && v.tariff_decision.tariff_id===t.id;
                    const amount=money(t.amount,t.currency)+" / "+t.unit;
                    const button=option((active ? "✓ " : "")+amount+(t.total ? " · в бюджет "+money(t.total,t.currency) : ""), "select",v.offer_id,t.id);
                    button.className="spec-menu__action";
                    button.disabled=row.frozen || !t.total || v.selectable===false;
                    button.title=[t.label,t.basis].filter(Boolean).join(" · ");
                    button.setAttribute("aria-pressed",String(active));
                    list.append(button);
                }
                group.append(list);
            }
            const explanation=differences(v);
            if (explanation) {
                explanation.addEventListener("toggle",()=>{if(anchor)position();});
                group.append(explanation);
            }
            box.append(group);
        }
        if (!row.frozen && row.selection_source !== "cleared") box.append(option("Оставить без цены","clear"));
        if (!row.frozen && row.selection_source !== "automatic") box.append(option("Вернуть автоматический выбор","reset"));
        box.hidden=false;
        position();
        box.scrollTop=0;
        box.querySelector("button:enabled, a, summary")?.focus({preventScroll:true});
    }
    box.addEventListener("keydown", e => {
        const items = [...box.querySelectorAll("button:enabled")];
        if (!items.length) return;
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
