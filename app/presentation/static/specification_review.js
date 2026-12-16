// app/presentation/static/specification_review.js
// Интерфейс хранит только снимок сервера. Ответы от предыдущего файла не меняют текущий документ.
import {api, element} from "./api.js";
import {characteristicsPanel} from "./specification_characteristics.js";
import {money, offerMenu, reviewRow} from "./specification_menu.js";

const labels = {
    purchase_price:"Цена", total:"Сумма", price_date:"Дата", discount_percent:"Скидка",
    supplier_quantity:"Партия", supplier_unit:"Единица", currency:"Валюта", vat_basis:"База НДС",
    vat_rate:"Ставка НДС", contract_price:"Договорная цена",retail_price:"Розничная цена",
    offer_version_id:"Версия предложения", price_type:"Тариф", source_type:"Источник",
    discount_rule_ids:"Правила скидки",pack_size:"Фасовка",actual_quantity:"К закупке",
    excess_quantity:"Излишек", source_field:"Поле цены", source_vat_mode:"НДС поставщика",
    is_estimated:"Ориентировочная цена"
};

function visible(row, filter) {
    if (filter==="modified") return row.selection_source!=="automatic";
    if (filter==="unpriced") return !row.priced;
    return filter==="total" || row[filter];
}

export function reviewPanel(form,result) {
    const panel=document.querySelector("#spec-review");
    const body=panel.querySelector("tbody");
    const list=panel.querySelector(".spec-review__list");
    const filters=panel.querySelectorAll("[data-filter]");
    const approve=panel.querySelector("[data-approve]");
    const json=panel.querySelector("[data-json]");
    const notice=panel.querySelector("[data-notice]");
    const differences=panel.querySelector("[data-changes]");
    const menu=offerMenu(document.querySelector("#spec-menu"),request => change(request));
    const facts=characteristicsPanel(document.querySelector("#spec-characteristics"),focusRow);
    let path, revision, status, filter, active, busy, pending, epoch=0;
    const rows=new Map();
    const nodes=new Map();

    function clear() {
        epoch++; busy=false; pending=null; active=null; status=null; filter="total";
        menu.close(); facts.clear(); rows.clear(); nodes.clear(); body.replaceChildren();
        differences.hidden=true; result.hidden=true; panel.hidden=true;
        panel.closest(".spec-work").classList.remove("is-reviewed");
        notice.textContent=""; list.scrollTop=0;
    }
    function focusRow(key) {
        if (!visible(rows.get(key),filter)) setFilter("total");
        highlight(key);
        const node = nodes.get(key);
        const distance = node.getBoundingClientRect().top-list.getBoundingClientRect().top;
        list.scrollTop += distance - panel.querySelector("thead").offsetHeight - 2;
        if (matchMedia("(max-width: 72rem)").matches) panel.scrollIntoView({block:"start"});
    }
    function highlight(key) {
        nodes.get(active)?.classList.remove("is-active");
        active=key;
        nodes.get(key)?.classList.add("is-active");
    }
    function inspect(key) {
        highlight(key);
        facts.focus(key);
    }
    function setFilter(key, keepScroll=false) {
        menu.close();
        filter=key;
        let any=false;
        for (const button of filters) button.setAttribute("aria-pressed",String(button.dataset.filter===key));
        for (const [id,row] of rows) {
            const node=nodes.get(id);
            node.hidden=!visible(row,filter);
            if (!node.hidden) any=true;
        }
        panel.querySelector("[data-empty]").hidden=any;
        if (!keepScroll) list.scrollTop=0;
    }
    for (const button of filters) button.addEventListener("click",()=>setFilter(button.dataset.filter));

    function stats(s, progress={}) {
        for (const button of filters) button.querySelector("span").textContent=s[button.dataset.filter];
        for (const field of result.querySelectorAll("[data-stat]")) {
            const key=field.dataset.stat;
            if ((s[key] ?? progress[key])!=null) field.textContent=s[key] ?? progress[key];
        }
        result.querySelector("[data-summary]").textContent=s.priced + " из " + s.total;
        result.querySelector("[data-ratio]").max=s.total||1;
        result.querySelector("[data-ratio]").value=s.priced;
        result.querySelector("[data-percent]").textContent=Math.round(s.priced*100/(s.total||1))+"%";
        const estimates=result.querySelector("[data-estimates]");
        estimates.hidden=false;
        estimates.textContent="Предварительных — "+s.preliminary_priced+" · НДС не подтверждён — "+s.unknown_vat_priced;
        for (const output of panel.querySelectorAll("[data-total]")) output.textContent=money(s[output.dataset.total],s.currency);
        const note=panel.querySelector("[data-budget-note]");
        const notes=[];
        if (s.reference_count>s.included_reference_count) notes.push("Не включено ориентиров — "+(s.reference_count-s.included_reference_count)+".");
        if (!s.budget && s.included_reference_count) notes.push("Вручную добавлено в бюджет "+money(s.included_reference_total,s.currency)+".");
        note.textContent=notes.join(" "); note.hidden=!notes.length;
    }
    function update(data,progress) {
        revision=data.revision; status=data.status;
        const fragment=document.createDocumentFragment();
        for (const row of data.rows) {
            const key=row.row_id;
            rows.set(key,row);
            const node=reviewRow(row,inspect,(button,r) => {
                if (!busy) { highlight(key); menu.open(button,r); }
            });
            node.classList.toggle("is-active",active===key);
            if (nodes.has(key)) nodes.get(key).replaceWith(node);
            else fragment.append(node);
            nodes.set(key,node);
        }
        body.append(fragment);
        stats(data.summary,progress);
        setFilter(filter,true);
        facts.update();
        json.href=path+"/result.json?revision="+revision;
        json.title={approved:"Утверждённый результат",draft:"Текущий расчёт до утверждения",automatic:"Автоматический результат"}[status];
        approve.textContent=status==="approved" ? "Скачать утверждённый Excel" : "Утвердить и скачать Excel";
        json.textContent=status==="draft" ? "Скачать JSON черновика" : "Скачать JSON";
    }
    function lock(value,key) {
        busy=value;
        panel.setAttribute("aria-busy",String(value));
        approve.disabled=value || Boolean(pending);
        differences.querySelector("[data-confirm]").disabled=value;
        for (const control of form.querySelectorAll("input,button")) {
            control.disabled=value || (control.type==="submit" && !form.elements.file.files.length);
        }
        nodes.get(key)?.classList.toggle("is-pending",value);
        list.inert=value;
        if (value) json.removeAttribute("href");
        else json.href=path+"/result.json?revision="+revision;
    }
    function showChanges(payload, data) {
        pending={...payload,confirmation:data.confirmation};
        differences.hidden=false;
        const diff=differences.querySelector("[data-differences]");
        diff.replaceChildren();
        for (const item of data.changes) {
            const fields=Object.entries(item.fields).map(([key,[old,value]]) =>
                (labels[key]||key)+" "+(old??"—")+" → "+(value??"—"));
            diff.append(element("p","Строка "+item.excel_row+" · "+fields.join(", ")));
        }
        diff.append(element("strong","Новый итог "+money(data.summary.budget_total,data.summary.currency)));
    }
    function download() {
        const a=element("a");
        a.href=path+"/result.xlsx?revision="+revision;
        a.download="";
        a.click();
    }
    async function change(payload) {
        if (busy) return;
        const generation=epoch, approval=!payload.action;
        menu.close(); pending=null; differences.hidden=true;
        if (approval && status==="approved") { download(); return; }
        lock(true,payload.row_id);
        notice.classList.remove("message--error");
        notice.textContent=approval ? "Проверяем условия и формируем файлы…" : "Пересчитываем цены…";
        try {
            const data=await api(path+(approval ? "/approve" : "/selection"),approval ? "POST" : "PATCH",{...payload,revision});
            if (generation!==epoch) return;
            update(data);
            notice.textContent=approval ? "Расчёт утверждён. Версия "+revision+"." : "Изменения сохранены";
            if (approval) download();
        } catch (e) {
            if (generation!==epoch) return;
            notice.classList.add("message--error");
            notice.textContent=e.message;
            if (e.data?.code==="stale") update(e.data.review);
            if (e.data?.code==="terms") showChanges(payload,e.data);
        } finally {
            if (generation===epoch) {
                lock(false,payload.row_id);
                const next=nodes.get(payload.row_id);
                if (next && !next.hidden) next.querySelector("[data-select]")?.focus({preventScroll:true});
            }
        }
    }
    approve.addEventListener("click",()=>change({}));
    panel.querySelector("[data-confirm]").addEventListener("click",()=>{ if (pending) change(pending); });
    panel.querySelector("[data-dismiss]").addEventListener("click",()=>{
        pending=null; differences.hidden=true; notice.textContent="Сохранён прежний расчёт."; approve.disabled=false;
    });

    async function load(url,progress) {
        clear(); path=url;
        const generation=epoch;
        let data;
        try {data=await api(path+"/review");}
        catch(e) {
            if (e.data?.code==="legacy") {
                const hint=form.querySelector("[data-message]");
                hint.textContent=e.message+" ";
                for (const ext of ["xlsx","json"]) {
                    const link=element("a",ext.toUpperCase()+" ");
                    link.href=path+"/result."+ext;
                    hint.append(link);
                }
                return;
            }
            throw e;
        }
        if (generation!==epoch) return;
        for (const [name,value] of Object.entries(data.options)) form.elements[name].checked=value;
        update(data,progress);
        panel.closest(".spec-work").classList.add("is-reviewed");
        panel.hidden=false; result.hidden=false; approve.disabled=false;
        if (status==="approved") notice.textContent="Расчёт утверждён. Версия "+revision+".";
        facts.load(path+"/characteristics.json",rows);
    }
    return {clear,load};
}
