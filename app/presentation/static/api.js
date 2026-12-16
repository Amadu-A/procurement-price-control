// app/presentation/static/api.js
export async function api(path, method = "GET", body, extraHeaders = {}) {
    const headers = { ...extraHeaders };
    if (method !== "GET") {
        headers["X-CSRF-Token"] = document.querySelector("[name=csrf-token]").content;
    }
    if (body !== undefined && !(body instanceof FormData)) {
        headers["Content-Type"] = "application/json";
        body = JSON.stringify(body);
    }
    const response = await fetch(path, { method, headers, body });
    const data = await response.json();
    if (!response.ok) {
        const detail = Array.isArray(data.detail)
            ? data.detail.map(entry => entry.loc.join(".") + ": " + entry.msg).join("; ")
            : data.detail;
        const failure = new Error(detail || "Не удалось выполнить операцию.");
        failure.data = data;
        failure.status = response.status;
        throw failure;
    }
    return data;
}

export function formValues(form) {
    const values = {};
    for (const element of form.elements) {
        if (!element.name || element.type === "file") continue;
        const value = element.type === "checkbox" ? element.checked : (element.value.trim() || null);
        values[element.name] = value && element.dataset.parse === "json" ? JSON.parse(value) : value;
    }
    return values;
}

export function message(form, text, error = false) {
    const output = form.querySelector("[data-message]");
    if (!output) return;
    output.textContent = text;
    output.classList.toggle("message--error", error);
}

export async function withFeedback(control, form, work) {
    if (control?.disabled) return;
    if (control) control.disabled = true;
    message(form, "");
    try {
        await work();
    } catch (error) {
        message(form, error.message, true);
    } finally {
        if (control) control.disabled = false;
    }
}

export function element(tag, text) {
    const result = document.createElement(tag);
    if (text !== undefined) result.textContent = text;
    return result;
}
