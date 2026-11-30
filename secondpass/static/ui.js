export const byId = (id) => document.getElementById(id);
export const nice = (value) => String(value ?? "Unknown").replaceAll("_", " ");
export const date = (seconds) => new Date(seconds * 1000).toLocaleString();
export const num = (value) =>
  value == null
    ? "—"
    : value.toLocaleString(undefined, { maximumFractionDigits: 3 });
export const ms = (value) => (value == null ? "—" : num(value) + " ms");
export const usd = (value) =>
  value == null
    ? "—"
    : value.toLocaleString(undefined, {
        style: "currency",
        currency: "USD",
        maximumFractionDigits: 8,
      });
export const percent = (value) =>
  value == null
    ? "—"
    : value.toLocaleString(undefined, {
        style: "percent",
        maximumFractionDigits: 1,
      });
export const route = (page, id) => page + "/" + encodeURIComponent(id);
export const findingWeight = (finding) =>
  num(finding.policy_weight ?? (finding.method === "model-judge" ? 0.7 : finding.confidence));

// Telemetry, evidence and externally supplied labels are always inserted as text.
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== false && value != null)
      node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...children.filter((child) => child != null));
  return node;
}

export const link = (label, path) => el("a", { href: "#" + path }, label);
export const box = (...children) => el("div", { class: "box" }, ...children);
export const empty = (text) => el("p", { class: "empty" }, text);
export const pre = (value) =>
  el(
    "pre",
    {},
    typeof value === "string" ? value : JSON.stringify(value, null, 2),
  );
export const badge = (value, tone = "") =>
  el("span", { class: "badge " + tone }, nice(value));
export const section = (title, action) =>
  el("div", { class: "section-head" }, el("h2", {}, title), action);
export const heading = (title, subtitle) =>
  el(
    "div",
    { class: "heading" },
    el("h1", { tabindex: -1 }, title),
    subtitle ? el("p", {}, subtitle) : null,
  );
export const label = (text, control) => el("label", {}, text, control);
export const disclosure = (title, ...children) =>
  el("details", {}, el("summary", {}, title), ...children);
export const shortId = (id) => el("code", { title: id }, id.slice(0, 12));
export function pairs(entries) {
  return el(
    "dl",
    { class: "pairs" },
    ...entries.flatMap(([key, value]) => [
      el("dt", {}, key),
      el("dd", {}, value ?? "—"),
    ]),
  );
}
export function table(
  headers,
  rows,
  message = "No records in this project yet.",
) {
  if (!rows.length) return empty(message);
  return el(
    "div",
    { class: "table-wrap" },
    el(
      "table",
      {},
      el(
        "thead",
        {},
        el(
          "tr",
          {},
          ...headers.map((name) => el("th", { scope: "col" }, name)),
        ),
      ),
      el(
        "tbody",
        {},
        ...rows.map((row) =>
          el("tr", {}, ...row.map((cell) => el("td", {}, cell ?? "—"))),
        ),
      ),
    ),
  );
}
export function metrics(rows) {
  return el(
    "div",
    { class: "metrics" },
    ...rows.map(([key, value]) =>
      el("div", { class: "metric" }, el("small", {}, key), el("b", {}, value)),
    ),
  );
}

let credential = "";
export function setCredential(value) {
  credential = value;
}
export async function api(path, method = "GET", value = null, raw = false) {
  const requestedWith = credential;
  const headers = { Authorization: "Bearer " + requestedWith };
  if (value != null) headers["Content-Type"] = "application/json";
  const response = await fetch("/api/" + path, {
    method,
    headers,
    body: value == null ? null : JSON.stringify(value),
  });
  if (requestedWith !== credential)
    throw Error("The active workspace changed.");
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const fields = data.fields?.length
      ? " (" + data.fields.join(", ") + ")"
      : "";
    throw Error(
      (data.detail || "Request failed (" + response.status + ")") + fields,
    );
  }
  return raw ? response.blob() : response.json();
}
export async function download(path, filename) {
  const url = URL.createObjectURL(await api(path, "GET", null, true));
  const anchor = el("a", { href: url, download: filename });
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function showError(error, host = byId("view")) {
  host.querySelector(":scope > .error")?.remove();
  const message = el(
    "p",
    { role: "alert", class: "error", tabindex: -1 },
    error.message,
  );
  host.prepend(message);
  message.focus();
}
export function button(text, handler, secondary = false) {
  const control = el(
    "button",
    { type: "button", class: secondary ? "secondary" : "" },
    text,
  );
  control.onclick = async () => {
    control.disabled = true;
    try {
      await handler();
    } catch (error) {
      if (control.isConnected)
        showError(error, control.closest(".box") || byId("view"));
    } finally {
      control.disabled = false;
    }
  };
  return control;
}
export function submitForm(form, handler) {
  const submit = form.querySelector("button[type=submit]");
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    form.setAttribute("aria-busy", "true");
    form.querySelector(":scope > .error")?.remove();
    try {
      await handler(new FormData(form));
    } catch (error) {
      if (form.isConnected) showError(error, form);
    } finally {
      submit.disabled = false;
      form.removeAttribute("aria-busy");
    }
  };
  return form;
}
export function confirmAction(title, message) {
  const dialog = byId("confirmation");
  byId("dialog-title").textContent = title;
  byId("dialog-message").textContent = message;
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise((resolve) =>
    dialog.addEventListener(
      "close",
      () => resolve(dialog.returnValue === "confirm"),
      { once: true },
    ),
  );
}
export function notice(message) {
  byId("view").prepend(el("p", { class: "notice", role: "status" }, message));
}
