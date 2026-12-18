// app/presentation/static/specification_review.js
// Интерфейс хранит только снимок сервера. Ответы от предыдущего файла не меняют текущий документ.
import {api, element} from "./api.js";
import {characteristicsPanel} from "./specification_characteristics.js";
import {money, offerMenu, reviewRow} from "./specification_menu.js";
import {kimiBalance} from "./specification_balance.js";

const labels = {
    budget_conflict:"Расхождение", saved_price:"Сохранённый тариф",
    purchase_price:"Цена", total:"Сумма", price_date:"Дата", discount_percent:"Скидка",
    supplier_quantity:"Партия", supplier_unit:"Единица", currency:"Валюта", vat_basis:"База НДС",
    vat_rate:"Ставка НДС", contract_price:"Договорная цена",retail_price:"Розничная цена",
    offer_version_id:"Версия предложения", price_type:"Тариф", source_type:"Источник",
    discount_rule_ids:"Правила скидки",pack_size:"Фасовка",actual_quantity:"К закупке",
    excess_quantity:"Излишек", source_field:"Поле цены", source_vat_mode:"НДС поставщика",
    is_estimated:"Ориентировочная цена", region:"Регион", availability:"Наличие", pricing_eligibility:"Применимость",match_status:"Соответствие",differences:"Отличия"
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
    const excel=panel.querySelector("[data-excel]");
    const notice=panel.querySelector("[data-notice]");
    const differences=panel.querySelector("[data-changes]");
    const menu=offerMenu(document.querySelector("#spec-menu"),request => change(request));
    const facts=characteristicsPanel(document.querySelector("#spec-characteristics"),focusRow);
    let path, revision, status, filter, active, busy, pending, epoch=0;
    const rows=new Map();
    const nodes=new Map();
    const stage=panel.querySelector(".spec-online-status");
    const running=stage.querySelector("progress");
    const stop=stage.querySelector("[data-online-cancel]");
    const resume=stage.querySelector("[data-online-resume]");
    const confirmSources=panel.querySelector("[data-source-confirm]");
    const sidebar=panel.closest(".spec-work");
    const collapse=panel.querySelector("[data-collapse]");
    const enable=form.elements.web;
    const empty=form.elements.web_empty;
    const searchMode=()=>enable.checked && empty.checked ? "no_local_offers" : "all";
    function resetSearch() {
        enable.checked=false;
        empty.checked=false;
        options();
    }
    const start=form.querySelector("[data-online-start]");
    const submit=form.querySelector("[type=submit]");
    const hint=form.querySelector("#spec-web-hint");
    let timer, online=null, polling=false, dual=false, blocked="", uploading=false;
    const balance=kimiBalance(form,reason=>{
        blocked=reason;
        options();
        for (const button of panel.querySelectorAll(".spec-web-link")) {
            button.disabled=Boolean(blocked) || button.dataset.running==="true";
        }
    });
    function fold(hidden) {
        sidebar.classList.toggle("is-folded",hidden);
        collapse.textContent=hidden ? "Показать панель" : "Свернуть панель";
        collapse.setAttribute("aria-expanded",String(!hidden));
    }
    collapse.addEventListener("click",()=>fold(!sidebar.classList.contains("is-folded")));
    function options() {
        enable.disabled=Boolean(blocked || busy || uploading);
        empty.disabled=enable.disabled || !enable.checked;
        const onlyEmpty=searchMode()==="no_local_offers";
        start.textContent=onlyEmpty ? "Сравнить позиции без предложений" : "Сравнить все позиции в интернете";
        start.title=onlyEmpty ? "Запустить платный поиск только для строк без местных предложений" : "Запустить платный поиск для всех позиций текущей спецификации";
        submit.textContent=!enable.checked || blocked ? "Заполнить цены" :
            onlyEmpty ? "Заполнить цены · интернет для позиций без предложений" : "Заполнить цены · интернет для всех позиций";
        submit.title=!enable.checked || blocked ? "Использовать только местные предложения" : start.title;
        hint.hidden=!enable.checked;
        start.hidden=!enable.checked || !status || ["running","paused"].includes(online?.status) || status==="approved";
        start.disabled=enable.disabled;
        resume.disabled=enable.disabled;
    }
    function lockSearch(value) { uploading=value; options(); }
    // Только явное включение задаёт исходный режим. Опрос и перерисовка его не меняют.
    enable.addEventListener("change",()=>{
        empty.checked=enable.checked;
        options();
    });
    empty.addEventListener("change",options);
    resetSearch();
    start.addEventListener("click",()=>internet("start"));
    stop.addEventListener("click",()=>internet("cancel"));
    resume.addEventListener("click",()=>internet("resume"));
    async function internet(action,row_id) {
        if (busy || status==="approved" || (blocked && action!=="cancel")) return;
        const generation=epoch;
        lock(true,row_id);
        try {
            const data=await api(path+"/internet","POST",{action,row_id,revision,mode:searchMode(),web:action==="start" && enable.checked});
            if (generation!==epoch) return;
            notice.classList.remove("message--error");
            notice.textContent=action==="cancel" ? "Поиск остановлен. Полученные предложения сохранены." : "";
            update(data);
        } catch(e) {
            if (generation!==epoch) return;
            notice.textContent=e.message;
            notice.classList.add("message--error");
            if (e.data?.review) update(e.data.review);
        } finally { if (generation===epoch) lock(false,row_id); }
    }
    function poll() {
        clearTimeout(timer);
        if (online?.status!=="running" || status==="approved") return;
        const generation=epoch;
        timer=setTimeout(async()=>{
            if (generation!==epoch) return;
            if (busy || pending || polling || !confirmSources.hidden || !document.querySelector("#spec-menu").hidden) { poll(); return; }
            polling=true;
            const before=revision;
            try {
                const data=await api(path+"/review");
                if (generation===epoch && !busy && before===revision && !pending && confirmSources.hidden && document.querySelector("#spec-menu").hidden) {
                    update(data);
                }
            } catch(e) { if (generation===epoch) notice.textContent=e.message; }
            finally { polling=false; if (generation===epoch) poll(); }
        },3500);
    }
    function onlineStatus(data) {
        online=data.web;
        dual=Boolean(online);
        balance.progress(online);
        sidebar.classList.toggle("is-comparing",dual);
        panel.querySelector("[data-local-heading]").textContent=dual ? "Из нашей базы" : "Найденный товар";
        panel.querySelector("[data-cost-heading]").textContent=dual ? "Цена из базы" : "Цена";
        for (const cell of panel.querySelectorAll("[data-side]")) cell.hidden=!dual;
        stage.hidden=!dual;
        if (!dual) return;
        const working=online.status==="running";
        const paused=online.status==="paused";
        stop.hidden=!working && !paused;
        resume.hidden=!paused;
        running.hidden=!working;
        running.max=online.total || 1;
        running.value=online.processed || 0;
        const title=working ? "Поиск в интернете" : paused ? "Пауза" :
            online.status==="cancelled" ? "Остановлено" : "Проверено в интернете";
        const info=stage.querySelector("[data-web-progress]");
        const metrics=online.metrics || {};
        info.textContent=[title,(online.processed || 0)+" из "+online.total,
            online.skipped!=null && "пропущено "+online.skipped,
            metrics.unique_queries!=null && "уникальных запросов "+metrics.unique_queries,
            "из кеша "+(metrics.cache_hits || 0),
            metrics.verified!=null && "подтверждено цен "+metrics.verified,
            online.errors && "с ограничениями "+online.errors,online.paused].filter(Boolean).join(" · ");
        info.title=[metrics.unique_queries!=null && "Уникальных позиций "+metrics.unique_queries,
            metrics.attempts!=null && "обращений к Kimi "+metrics.attempts,
            metrics.cache_hits!=null && "из кеша "+metrics.cache_hits,
            online.search_mode==="search_basic" ? "платных ответов Basic "+(metrics.basic_search || 0) : metrics.web_search_call!=null && "вызовов поиска "+metrics.web_search_call,
            metrics.found!=null && "найдено "+metrics.found].filter(Boolean).join(" · ");
        poll();
    }

    function clear() {
        clearTimeout(timer);
        balance.progress(null);
        confirmSources.hidden=true;
        online=null; dual=false; fold(false);
        sidebar.classList.remove("is-comparing");
        start.hidden=true;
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
        fold(false); facts.focus(key);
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
        panel.querySelector("[data-unconfirmed]").hidden=s.unconfirmed==null;
        panel.querySelector("[data-unpriced-count]").textContent=s.unconfirmed_unpriced_count ?? "—";
        const note=panel.querySelector("[data-budget-note]");
        const notes=[];
        if (s.reference_count>s.included_reference_count) notes.push("Не включено ориентиров — "+(s.reference_count-s.included_reference_count)+".");
        if (!s.budget && s.included_reference_count) notes.push("Вручную добавлено в бюджет "+money(s.included_reference_total,s.currency)+".");
        note.textContent=notes.join(" "); note.hidden=!notes.length;
    }
    function update(data,progress) {
        const was=status, paused=data.web?.status==="paused";
        const full=dual!==Boolean(data.web) || paused!==(online?.status==="paused") ||
            data.status==="approved" && status!=="approved";
        onlineStatus(data);
        revision=data.revision; status=data.status;
        options();
        if (full || !was) {
            for (const row of data.rows) rows.set(row.row_id,row);
        }
        const controls={dual, frozen:status==="approved", choose:change, blocked, paused,
            search:status!=="approved" ? key=>internet("start",key) : null};
        const fragment=document.createDocumentFragment();
        for (const row of full ? rows.values() : data.rows) {
            const key=row.row_id;
            if (!full && nodes.has(key) && JSON.stringify(rows.get(key))===JSON.stringify(row)) continue;
            rows.set(key,row);
            const node=reviewRow(row,inspect,(button,r) => {
                if (!busy) { highlight(key); menu.open(button,r); }
            },controls);
            node.classList.toggle("is-active",active===key);
            if (nodes.has(key)) nodes.get(key).replaceWith(node);
            else fragment.append(node);
            nodes.set(key,node);
        }
        body.append(fragment);
        stats(data.summary,progress);
        setFilter(filter,true);

        downloads();
        excel.hidden=status==="approved";
        json.title={approved:"Утверждённый результат",draft:"Текущий расчёт до утверждения",automatic:"Автоматический результат"}[status];
        approve.textContent=status==="approved" ? "Скачать утверждённый Excel" : "Утвердить и скачать Excel";
        json.textContent=status==="draft" ? "Скачать JSON черновика" : "Скачать JSON";
    }
    // Оба файла должны соответствовать одной видимой ревизии, без утверждения при скачивании.
    function downloads() {
        for (const [link,ext] of [[json,"json"],[excel,"xlsx"]]) {
            if (busy) link.removeAttribute("href");
            else link.href=path+"/result."+ext+"?revision="+revision;
        }
    }
    function lock(value,key) {
        busy=value;
        stop.disabled=value;
        panel.setAttribute("aria-busy",String(value));
        approve.disabled=value || Boolean(pending);
        differences.querySelector("[data-confirm]").disabled=value;
        for (const control of form.querySelectorAll("input[type=file],select,[data-remove],[type=submit]")) {
            control.disabled=value || (control.type==="submit" && !form.elements.file.files.length);
        }
        options();
        nodes.get(key)?.classList.toggle("is-pending",value);
        list.inert=value;
        downloads();
    }
    function showChanges(payload, data) {
        pending={...payload,confirmation:data.confirmation};
        differences.hidden=false;
        const budget = data.changes.some(item => item.fields.budget_conflict || item.fields.saved_price);
        differences.querySelector("[data-confirm]").textContent=budget ? "Использовать только для бюджета" : "Подтвердить новые условия";
        const diff=differences.querySelector("[data-differences]");
        diff.replaceChildren();
        for (const item of data.changes) {
            const fields=Object.entries(item.fields).map(([key,[old,value]]) =>
                (labels[key]||key)+" "+(old??"—")+" → "+(value??"—"));
            diff.append(element("p","Строка "+item.excel_row+" · "+fields.join(", ")));
        }
        diff.append(element("strong","Новый итог "+money(data.summary.budget_total,data.summary.currency)));
        differences.scrollIntoView({block:"nearest"});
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
        menu.close(); pending=null; differences.hidden=true; confirmSources.hidden=true;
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
    confirmSources.querySelector("[data-keep]").addEventListener("click",()=>{
        change({keep_suggested:true,finish_web:["running","paused"].includes(online?.status)});
    });
    confirmSources.querySelector("[data-decide]").addEventListener("click",()=>{
        confirmSources.hidden=true;
        const first=[...rows.values()].find(row=>row.needs_source);
        if (first) focusRow(first.row_id);
    });
    approve.addEventListener("click",()=>{
        const unresolved=[...rows.values()].filter(row=>row.needs_source);
        const waiting=["running","paused"].includes(online?.status);
        if (status==="approved" || (!unresolved.length && !waiting)) { change({}); return; }
        confirmSources.hidden=false;
        confirmSources.querySelector("[data-source-hint]").textContent=[
            online?.status==="paused" ? "Поиск на паузе. Можно продолжить его или утвердить текущий результат." :
                waiting ? "Идёт поиск. Можно дождаться завершения или утвердить текущий результат." : "",
            unresolved.length ? "Нужно подтвердить источник для "+unresolved.length+" позиций. Проверьте предложенные варианты." : ""
        ].join(" ");
        const keep=confirmSources.querySelector("[data-keep]");
        keep.textContent=unresolved.length ? "Оставить предложенные варианты ("+unresolved.length+")" : "Завершить с текущими результатами";
        if (unresolved.length && waiting) keep.textContent+=" и остановить поиск";
        const decide=confirmSources.querySelector("[data-decide]");
        decide.textContent=unresolved.length ? "Перейти к выбору" : "Вернуться к расчёту";
        decide.focus();
    });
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
        enable.checked=Boolean(data.web && !data.web.single);
        empty.checked=enable.checked && data.web.mode==="no_local_offers";
        options();
        update(data,progress);
        panel.closest(".spec-work").classList.add("is-reviewed");
        panel.hidden=false; result.hidden=false; approve.disabled=false;
        if (status==="approved") notice.textContent="Расчёт утверждён. Версия "+revision+".";
        facts.load(path+"/characteristics.json");
    }
    return {clear,load,lockSearch,resetSearch,searchMode};
}
