// app/presentation/static/onec/help.js
const help = document.querySelector("#onec-help");
const status = help.querySelector("[role=status]");
document.querySelector(".onec-open").addEventListener("click", () => {
    status.textContent = "";
    help.showModal();
});
for (const node of help.querySelectorAll("[data-path]")) {
    const url = (help.dataset.origin || location.origin) + node.dataset.path;
    node.textContent = url;
    node.nextElementSibling.addEventListener("click", async () => {
        try {
            if (navigator.clipboard) await navigator.clipboard.writeText(url);
            else {
                const range = document.createRange();
                range.selectNodeContents(node);
                const selection = window.getSelection();
                selection.removeAllRanges();
                selection.addRange(range);
                if (!document.execCommand("copy")) throw new Error();
                selection.removeAllRanges();
            }
            status.textContent = "Адрес скопирован";
        } catch {
            status.textContent = "Выделите адрес и скопируйте вручную";
        }
    });
}
