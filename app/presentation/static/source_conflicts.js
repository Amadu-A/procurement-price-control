// app/presentation/static/source_conflicts.js
import {api, withFeedback} from "./api.js";

export function initializeReviews() {
    for (const form of document.querySelectorAll("[data-review]")) {
        form.addEventListener("submit", event => {
            event.preventDefault();
            const decision = event.submitter.value;
            const selected = form.elements.selected?.value ?? "0";
            withFeedback(event.submitter, form, async () => {
                if (decision !== "defer" && selected === "") throw new Error("Сначала выберите строку прайса.");
                const separate = decision === "different";
                if (separate && !window.confirm("Создать новую карточку? Прежняя привязка будет закрыта. История цен, связи 1С и индивидуальные соглашения останутся у прежнего товара.")) return;
                await api("/api/v1/price-conflicts/" + form.dataset.review + "/decision", "POST", {
                    revision: form.dataset.revision, decision, confirm_separation: separate,
                    selected: decision === "defer" ? null : Number(selected),
                });
                if (decision === "defer") {
                    for (const button of form.querySelectorAll("button")) button.hidden = true;
                    form.querySelector("[data-message]").textContent = "Отложено. Цена остаётся на проверке.";
                } else location.reload();
            });
        });
    }
}
