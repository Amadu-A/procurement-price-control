// app/presentation/static/specification_balance.js
// Баланс относится к аккаунту Kimi, а не к документу. Его сбои не задерживают расчёт.
import {api} from "./api.js";

const minute = 60000;

function usd(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    const amount = Number(value);
    if (amount > 0 && amount < 0.00000001) return "< 0,00000001 USD";
    return amount.toLocaleString("ru-RU", {
        minimumFractionDigits:2,
        maximumFractionDigits:Math.abs(amount) < 0.01 ? 8 : 2
    }) + " USD";
}

export function kimiBalance(form, onAccess) {
    const balance = form.querySelector("[data-balance]");
    const details = form.querySelector("[data-balance-details]");
    const refresh = form.querySelector("[data-balance-refresh]");
    const error = form.querySelector("[data-balance-error]");
    let last, loading = false, running = false, next = 0, timer, blocked = "";

    function render(data) {
        const missing = data.configured === false;
        if (missing) last = null;
        else if (data.available_balance != null && Number.isFinite(Number(data.available_balance))) last = data;
        const stale = last && (data.stale || data.available_balance == null);
        const empty = last && Number(last.available_balance) <= 0;
        const checked = last?.checked_at && new Date(last.checked_at);
        const timed = checked && Number.isFinite(checked.getTime());
        const title = missing ? "Kimi не настроен" : !last ? "Kimi · Баланс недоступен" :
            ["Kimi", "Доступно " + usd(last.available_balance), stale && "данные устарели",
                timed && "обновлено " + checked.toLocaleTimeString("ru-RU",{timeStyle:"short"})].filter(Boolean).join(" · ");
        const note = last ? ["Денежный остаток " + usd(last.cash_balance),
            "Бонусы " + usd(last.voucher_balance),
            timed && "Последняя проверка " + checked.toLocaleString("ru-RU")].filter(Boolean).join(" · ") : "";
        balance.textContent = title;
        const warning = missing ? "" : empty ? "Пополните счёт Kimi и обновите баланс." : data.error || "";
        error.hidden = !warning;
        error.textContent = warning;
        details.textContent = note || warning || title;
        balance.closest("summary").title = details.textContent;
        if (missing) blocked=title;
        else if (last && !stale) blocked=empty ? warning : "";
        onAccess(blocked);
    }

    async function load() {
        if (loading) return;
        loading = true;
        next = Date.now() + minute;
        refresh.disabled = true;
        balance.setAttribute("aria-busy","true");
        try {
            render(await api("/api/v1/specification-pricing/kimi/balance"));
        } catch {
            render({stale:true});
        } finally {
            loading = false;
            balance.removeAttribute("aria-busy");
            setTimeout(() => { refresh.disabled = false; }, 2000);
            schedule();
        }
    }
    function schedule() {
        clearTimeout(timer);
        if (running) timer = setTimeout(load, Math.max(0, next - Date.now()));
    }
    refresh.addEventListener("click",load);
    load();
    return {
        progress(web) {
            const active = web?.status === "running";
            if (running === active) return;
            running = active;
            schedule();
            if (!running && web) load();
        }
    };
}
