// app/infrastructure/sources/browser_download.js
// Экспорт, созданный в памяти страницы, сохраняется только при выборе кнопки прайса.
(() => {
    const objects = new Map();
    const create = URL.createObjectURL.bind(URL);
    URL.createObjectURL = value => {
        const url = create(value);
        if (value instanceof Blob) {
            if (objects.size >= 32) objects.delete(objects.keys().next().value);
            objects.set(url, value);
        }
        return url;
    };
    const capture = anchor => {
        if (!window.ppcCaptureDownload || !anchor || !objects.has(anchor.href)) return false;
        window.ppcDownloaded = {blob: objects.get(anchor.href), name: anchor.download};
        return true;
    };
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function() {
        if (!capture(this)) return click.call(this);
    };
    document.addEventListener("click", event => {
        if (capture(event.target.closest?.("a"))) event.preventDefault();
    }, true);
})();
