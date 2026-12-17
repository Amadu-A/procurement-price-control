// app/presentation/static/terms.js
import {api, element} from "./api.js";

const endpoint = "/api/v1/characteristics";
const panel = document.querySelector("#terms");
const $ = selector => panel.querySelector(selector);
const dialog = $("dialog"), inputs = $("#term-inputs"), form = $("dialog form");
const search = $("#term-search"), rows = $("#term-rows"), pages = $("#term-pages");
const kinds = {alias:"Новый алиас", definition:"Новая характеристика", ambiguous:"Неоднозначно"};
const types = {literal:"Текст", string:"Строка", integer:"Целое", number:"Число", measurement:"Величина", range:"Диапазон", designation:"Обозначение"};
const authors = {import:"Импорт",operator:"Оператор",worker:"Обработчик"};
const sources = {json:"Справочник",v22:"Проверено в v22",operator:"Оператор", observation:"Наблюдение", semantic:"Модель", general:"Группировка", abbreviation:"Сокращение"};
const date = value => new Date(value).toLocaleString("ru-RU");
const area = value => value || "Все изделия";
const join = (...items) => items.filter(Boolean).join(" · ");
let tab = "definitions", page = 0, revision, sequence = 0, pending;
const selected = new Set();

function message(output, text, failed = false) {
    output.textContent = text;
    output.classList.toggle("fault", failed);
}
function button(title, action, disabled = false) {
    const b = element("button", title);
    b.type = "button";
    b.disabled = disabled;
    b.addEventListener("click", async () => {
        try { await action(); } catch (e) { message($("output"),e.message,true); }
    });
    return b;
}
function line(...children) {
    const div = element("div");
    div.className = "term-line";
    div.append(...children);
    return div;
}
function details(label, info) {
    const item = element("details"), summary = element("summary");
    if (info) summary.append(element("span",info));
    summary.append(document.createTextNode(label));
    item.append(summary);
    return item;
}
function field(name, label, value = "", choices, required = false) {
    const wrap = element("label",label);
    const input = element(choices ? "select" : "input");
    if (choices) for (const [id,title] of Object.entries(choices)) input.add(new Option(title,id));
    input.name = name;
    input.value = value || "";
    input.required = required;
    wrap.append(input);
    inputs.append(wrap);
    return input;
}
function promptDecision(title, explain, command) {
    pending = {...command, revision};
    $("#term-caption").textContent = title;
    inputs.replaceChildren(element("p",explain));
    message($("dialog output"),"");
    dialog.showModal();
}
function pickTarget(row) {
    const query = field("query","Найти по названию",row.target);
    const options = row.definition_id ? {[row.definition_id]:row.target} : {};
    const select = field("target","Основная характеристика",row.definition_id, options,true);
    let version = 0;
    async function update() {
        const current = ++version;
        select.replaceChildren();
        try {
            const result = await api(endpoint+"?q="+encodeURIComponent(query.value));
            if (version !== current) return;
            for (const r of result.rows) select.add(new Option(join(r.name,area(r.area)),r.id));
            if (row.definition_id && result.rows.some(r => r.id === row.definition_id)) select.value = row.definition_id;
            message($("dialog output"),select.length ? "" : "Уточните название");
        } catch(e) { message($("dialog output"),e.message,true); }
    }
    let timer;
    query.addEventListener("input",() => {
        select.replaceChildren();
        clearTimeout(timer);
        timer = setTimeout(update,300);
    });
    if (!row.definition_id) update();
}
function edit(row, action, target = null) {
    const isAlias = action === "bind";
    promptDecision(target ? "Добавить алиас" : isAlias ? "Привязать к существующей" : "Создать характеристику",
        (target ? target.name : row.name)+" · Для следующих расчётов и пересмотра действующих карточек",
        {action,id:row.id,table:row.table,target:target?.id});
    field("name", isAlias ? "Написание" : "Название", row.name, null,true);
    if (isAlias && !target) pickTarget(row);
    const context = field("area","Область применения",row.area || target?.area || "");
    context.placeholder = "Вид изделия, например шкаф";
    const general = field("global","Границы действия",row.area || target?.area ? "local" : "",
        {"":"Выберите область",local:"Только указанный вид изделия",all:"Все изделия"},true);
    general.addEventListener("change",()=>{context.disabled = general.value==="all";});
    if (isAlias) field("relation","Связь",row.relation || "alias",{alias:"То же свойство",general:"Группировка по роли"});
    field("role","Роль",row.role);
    field("scope","Объект",row.scope);
    if (!isAlias) {
        field("value_type","Тип значения","literal",types);
        field("units","Единицы через запятую",row.examples?.[0]?.unit);
        field("unit","Базовая единица",row.examples?.[0]?.unit);
    }
}
$("[data-close]").addEventListener("click",()=>dialog.close());
form.addEventListener("submit",async event=>{
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form));
    const submit = $("dialog [type=submit]");
    if (data.global==="all") data.area = "";
    if (data.global==="local" && !data.area.trim()) return message($("dialog output"),"Укажите вид изделия",true);
    delete data.global;
    delete data.query;
    if ("units" in data) data.units = data.units.split(",").map(unit=>unit.trim()).filter(Boolean);
    submit.disabled = true;
    try {
        await api(endpoint,"POST",{...pending,...data});
        dialog.close();
        await load();
        message($("output"),"Решение сохранено. Проверить и отменить его можно в журнале.");
    } catch (e) { message($("dialog output"),e.message,true); }
    finally { submit.disabled = false; }
});
function definition(r) {
    const item = details(r.name,join(types[r.spec.value_type], r.spec.units.join(", "), area(r.area), "Связей "+r.links.length));
    item.append(element("p",join(sources[r.source] || r.source, r.spec.role, r.spec.scope, r.spec.canonical_unit)));
    for (const link of r.links) {
        const label = element("div");
        label.append(element("strong",link.name),element("p",join(area(link.area),
            link.relation==="general" ? "Группировка" : "",link.role,link.scope, sources[link.source] || link.source,
            authors[link.actor] || link.actor,date(link.updated_at))));
        const entry = line(label);
        if (link.relation!=="redirect") entry.append(button("Отключить",()=>promptDecision("Отключить алиас",
            link.name+" → "+r.name,{action:"disable",id:link.id})));
        item.append(entry);
    }
    item.append(button("Добавить алиас",()=>edit({},"bind",r)));
    return item;
}
function review(r) {
    r.table = r.source==="observation" ? "observations" : r.kind==="alias" ? "aliases" : "definitions";
    const item = details(join(r.name,r.target && "→ "+r.target),join(kinds[r.kind],area(r.area),r.hits && "Встречено "+r.hits));
    item.append(element("p",join(sources[r.source] || r.source,r.role,r.scope,r.decision.reason)));
    for (const e of r.examples) item.append(element("p",join(e.source,e.evidence,e.operator+" "+e.value,e.unit)));
    for (const c of r.decision.candidates || []) item.append(element("p",join(c.name,c.score.toFixed(3),c.role,c.scope,c.reject)));
    const block = element("div");
    block.className = "term-tools";
    if (r.table==="aliases") {
        const label = element("label"), box = element("input");
        box.type = "checkbox";
        box.addEventListener("change",()=>{
            if (box.checked) selected.add(r.id); else selected.delete(r.id);
            $("#term-batch").disabled = !selected.size;
        });
        label.append(box," В группу");
        block.append(label);
    }
    block.append(button("Привязать к существующей",()=>edit(r,"bind")),button("Создать характеристику",()=>edit(r,"create")));
    for (const [action,title] of [["defer","Отложить"],["reject","Отклонить"]]) {
        block.append(button(title,()=>promptDecision(title,r.name+" · Исходный факт сохранится. Вернуть предложение можно в журнале.",{action,id:r.id,table:r.table})));
    }
    item.append(block);
    return item;
}
function history(r) {
    const info = element("div");
    const names = {bind:"Привязка",batch:"Группа",merge:"Объединение",disable:"Отключение",undo:"Отмена",reject:"Отклонение",create:"Создание",defer:"Отложено",import:"Импорт"};
    info.append(element("strong",join("Рев. "+r.revision,names[r.action],authors[r.actor] || r.actor,date(r.created_at))),element("p",r.summary));
    const item = line(info);
    if (!["undo","import"].includes(r.action)) item.append(button("Отменить решение",()=>
        promptDecision("Вернуть прежние связи",r.summary,{action:"undo",undo_of:r.revision})));
    return item;
}
$("#term-batch").addEventListener("click",async()=>{
    const command={action:"batch",revision,ids:[...selected]};
    try {
        const result=await api(endpoint,"POST",{...command,preview:true});
        if (revision!==command.revision) return;
        promptDecision("Подтвердить группу · "+result.count,result.names.join(", "),command);
    } catch(e){message($("output"),e.message,true);}
});
function duplicates(items) {
    const block = $("#term-duplicates");
    block.replaceChildren();
    if (tab!=="definitions" || !items.length) return;
    const group = details("Возможные дубли",String(items.length));
    for (const r of items) {
        const choice = line(element("strong",r.name+" / "+r.other));
        for (const main of [true,false]) choice.append(button("Оставить «"+(main?r.name:r.other)+"»",()=>
            promptDecision("Объединить определения",(main?r.other:r.name)+" → "+(main?r.name:r.other)+" · Старый ID получит перенаправление",
                {action:"merge",id:main?r.other_id:r.id,target:main?r.id:r.other_id})));
        group.append(choice);
    }
    block.append(group);
}
async function load(number = page) {
    const request = ++sequence;
    const params = new URLSearchParams({tab,page:number,q:$("input").value,kind:tab==="review"?$("select").value:""});
    search.hidden = tab==="history";
    $("select").hidden = $("#term-batch").hidden = tab!=="review";
    selected.clear();
    $("#term-batch").disabled = true;
    message($("output"),"Загрузка…");
    rows.replaceChildren();
    pages.replaceChildren();
    try {
        const data = await api(endpoint+"?"+params);
        if (request!==sequence) return;
        page = number;
        revision = data.revision;
        $("#terms-version").textContent = "Ревизия "+revision;
        duplicates(data.duplicates);
        const render = {definitions:definition,review,history}[tab];
        rows.replaceChildren(...data.rows.map(render));
        rows.scrollTop = 0;
        message($("output"),rows.childElementCount ? "" : "Записей не найдено");
        pages.append(button("Назад",()=>load(page-1),!page),element("small","Страница "+(page+1)),button("Далее",()=>load(page+1),!data.more));
    } catch(e) {message($("output"),e.message,true);}
}
for (const b of panel.querySelectorAll("[data-tab]")) b.addEventListener("click",()=>{
    tab=b.dataset.tab;
    for (const other of panel.querySelectorAll("[data-tab]")) other.setAttribute("aria-pressed",String(other===b));
    load(0);
});
search.addEventListener("submit",event=>{event.preventDefault();load(0);});
$("select").addEventListener("change",()=>load(0));
load();
