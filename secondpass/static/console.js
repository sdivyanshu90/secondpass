import { datasets, models } from "./catalog.js";
import { experimentDetail, experiments } from "./evaluations.js";
import { issueDetail, issuesTable } from "./issues.js";
import { traceDetail, training } from "./trace.js";
import {
  api,
  badge,
  box,
  button,
  byId,
  confirmAction,
  date,
  disclosure,
  el,
  heading,
  label,
  link,
  metrics,
  ms,
  nice,
  notice,
  num,
  pairs,
  route,
  section,
  setCredential,
  showError,
  submitForm,
  table,
  usd,
} from "./ui.js";

const navigation = [
  ["Monitor", ["Overview", "Conversations", "Traces", "Failures"]],
  ["Improve", ["Evaluations", "Improvements", "Datasets"]],
  ["Manage", ["Training", "Models", "Settings"]],
];
const pages = navigation.flatMap(([, entries]) => entries);
const view = byId("view");
const menu = byId("menu-toggle");
let project;
let generation = 0;

async function overview() {
  const data = await api("overview");
  const executionModes = Object.entries(data.modes || {}).map(
    ([mode, count]) => [nice(mode), num(count)],
  );
  const workload =
    project.workload === "booking" ? "Room booking" : "Commerce support";
  return [
    heading("Overview", workload + " workload"),
    metrics([
      ["Traces", num(data.traces)],
      ["Sessions", num(data.sessions)],
      ["Findings", num(data.findings)],
      ["Mean latency", ms(data.mean_latency_ms)],
    ]),
    el(
      "div",
      { class: "overview-grid" },
      el(
        "section",
        {},
        section("Priority failures", link("All failures", "failures")),
        issuesTable(data.issues, { summary: true }),
      ),
      el(
        "section",
        { class: "overview-context" },
        section("Usage"),
        box(
          pairs([
            ["Input tokens", num(data.input_tokens)],
            ["Output tokens", num(data.output_tokens)],
            ["Recorded cost", usd(data.recorded_usd)],
            ["Estimated cost", usd(data.estimated_usd)],
          ]),
        ),
        ...(executionModes.length
          ? [section("Execution modes"), box(pairs(executionModes))]
          : []),
      ),
    ),
    section("Recent activity"),
    table(
      ["Event", "Subject", "Reviewer", "Time"],
      data.activity.map((r) => [nice(r.action), r.subject, r.reviewer, date(r.at)]),
    ),
  ];
}
function filterForm(page, params, fields) {
  const form = el(
    "form",
    { class: "toolbar" },
    ...fields.map(([name, title, type]) =>
      label(
        title,
        el("input", {
          name,
          type: type || "search",
          value: params.get(name) || "",
        }),
      ),
    ),
    el("button", { type: "submit" }, "Filter"),
  );
  form.onsubmit = (event) => {
    event.preventDefault();
    const values = new URLSearchParams();
    for (const [name, value] of new FormData(form))
      if (value) values.set(name, value);
    location.hash = page + (values.size ? "?" + values : "");
  };
  return form;
}
function pagination(page, params, more) {
  const offset = Number(params.get("offset") || 0);
  if (!offset && !more) return null;
  function target(next) {
    const query = new URLSearchParams(params);
    query.set("offset", next);
    return page + "?" + query;
  }
  return el(
    "div",
    { class: "pages" },
    offset > 0 ? link("Previous", target(Math.max(0, offset - 25))) : null,
    "Page " + (1 + Math.floor(offset / 25)),
    more ? link("Next", target(offset + 25)) : null,
  );
}
async function traces(params) {
  const query = new URLSearchParams(params);
  for (const name of ["since", "until"]) {
    const value = query.get(name);
    if (value) {
      const start = Date.parse(value + "T00:00:00Z") / 1000;
      if (!Number.isFinite(start))
        throw Error("Use a valid UTC date for the trace filter.");
      query.set(name, start + (name === "until" ? 86399 : 0));
    } else query.delete(name);
  }
  const data = await api("traces?" + query);
  return [
    heading("Traces", num(data.total) + " matching executions"),
    filterForm("traces", params, [
      ["q", "Search"],
      ["agent", "Agent"],
      ["session", "Session"],
      ["since", "From (UTC)", "date"],
      ["until", "Through (UTC)", "date"],
    ]),
    table(
      ["Trace", "Agent", "Intent", "Mode", "Latency", "Received"],
      data.items.map((r) => [
        link(r.id, route("traces", r.id)),
        r.agent,
        r.intent,
        badge(r.mode),
        ms(r.duration_ms),
        date(r.recorded),
      ]),
      "No traces match these filters.",
    ),
    pagination(
      "traces",
      params,
      Number(params.get("offset") || 0) + data.items.length < data.total,
    ),
  ];
}
async function conversations(params) {
  const rows = await api("conversations?" + params);
  return [
    heading("Conversations"),
    filterForm("conversations", params, [["q", "Session search"]]),
    table(
      [
        "Session",
        "Stored executions",
        "Agents",
        "Reported successes",
        "Last received",
      ],
      rows.map((r) => [
        link(r.session, "traces?session=" + encodeURIComponent(r.session)),
        r.turns,
        r.agents,
        r.reported_successes,
        date(r.last_seen),
      ]),
    ),
    pagination("conversations", params, rows.length === 25),
  ];
}
async function failures(params) {
  const rows = await api("issues");
  const query = (params.get("q") || "").toLowerCase();
  const matches = rows.filter((r) =>
    [nice(r.category), r.agent, r.intent, r.status]
      .join(" ")
      .toLowerCase()
      .includes(query),
  );
  return [
    heading(
      "Failures",
      "Recurring patterns ranked by severity, frequency and evidence.",
    ),
    filterForm("failures", params, [
      ["q", "Filter by pattern, agent, intent or status"],
    ]),
    issuesTable(matches),
  ];
}
async function settings(refresh) {
  const data = await api("project");
  if (data.access.role !== "owner") {
    return [heading("Settings", "A project owner can change these settings.")];
  }
  const options = data.settings;
  const form = el(
    "form",
    { class: "narrow" },
    label(
      "Project name",
      el("input", {
        name: "name",
        value: data.name,
        required: true,
        maxlength: 160,
      }),
    ),
    label(
      "Trace retention (days)",
      el("input", {
        name: "retention_days",
        type: "number",
        min: 1,
        max: 3650,
        required: true,
        value: data.retention_days,
      }),
    ),
    label(
      "Latency threshold (ms)",
      el("input", {
        name: "duration_ms",
        type: "number",
        min: 0,
        step: "any",
        value: options.duration_ms,
      }),
    ),
    label(
      "Cost threshold (USD)",
      el("input", {
        name: "cost_usd",
        type: "number",
        min: 0,
        step: "any",
        value: options.cost_usd,
      }),
    ),
    el(
      "label",
      {},
      el("input", {
        name: "pii",
        type: "checkbox",
        checked: Boolean(data.redact_pii),
      }),
      "Redact email addresses and phone numbers on ingestion",
    ),
    disclosure(
      "Enabled failure detectors",
      el("p", { class: "section-note" }, "Changes apply to new or revised traces. Existing findings stay in the review queue."),
      ...data.rules.map((r) =>
        el(
          "label",
          {},
          el("input", {
            type: "checkbox",
            name: "rule",
            value: r,
            checked: !(options.disabled || []).includes(r),
          }),
          nice(r),
        ),
      ),
    ),
    el("button", { type: "submit" }, "Save settings"),
  );
  submitForm(form, async (f) => {
    if (
      Number(f.get("retention_days")) < data.retention_days &&
      !(await confirmAction(
        "Shorten retention?",
        "Older traces will be deleted immediately.",
      ))
    )
      return;
    await api("project", "PUT", {
      name: f.get("name").trim(),
      retention_days: Number(f.get("retention_days")),
      cost_usd: f.get("cost_usd") ? Number(f.get("cost_usd")) : null,
      duration_ms: f.get("duration_ms") ? Number(f.get("duration_ms")) : null,
      redact_pii: f.has("pii"),
      disabled: data.rules.filter((r) => !f.getAll("rule").includes(r)),
    });
    const updated = await api("project");
    if (project?.id === data.id) {
      project = updated;
      byId("project-name").textContent = project.name;
      await refresh("Settings saved.");
    }
  });
  return [
    heading("Settings", data.id + " · " + data.workload + " workload"),
    box(form),
  ];
}

function contents(page, id, params, refresh) {
  switch (page) {
    case "overview":
      return overview();
    case "conversations":
      return conversations(params);
    case "traces":
      return id ? traceDetail(id, project.rules, project.access, refresh) : traces(params);
    case "failures":
      return id ? issueDetail(id, refresh) : failures(params);
    case "evaluations":
    case "improvements":
      return id ? experimentDetail(id, refresh) : experiments(page, refresh);
    case "datasets":
      return datasets(id);
    case "training":
      return training();
    case "models":
      return models(refresh, project.access.role === "owner");
    case "settings":
      return settings(refresh);
  }
}
async function render(message) {
  if (!project) return;
  const sequence = ++generation;
  const [path, query] = location.hash.slice(1).split("?");
  const [page, id] = (path || "overview").split("/");
  const title = pages.find((name) => name.toLowerCase() === page) || "Overview";
  const sectionName = title.toLowerCase();
  document.title = title + " · Second Pass";
  document.querySelectorAll("nav a").forEach((a) => {
    if (a.hash === "#" + sectionName) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  view.setAttribute("aria-busy", "true");
  view.replaceChildren(el("p", { class: "muted", role: "status" }, "Loading…"));
  // An old form may finish after the operator moves to a different trace or project.
  const refresh = (status) =>
    sequence === generation ? render(status) : Promise.resolve();
  try {
    const nodes = await contents(
      sectionName,
      id ? decodeURIComponent(id) : null,
      new URLSearchParams(query),
      refresh,
    );
    if (sequence !== generation) return;
    view.replaceChildren(...nodes.filter((node) => node != null));
    view.querySelector("h1")?.focus({ preventScroll: true });
    if (message) notice(message);
    window.scrollTo(0, 0);
  } catch (error) {
    if (sequence !== generation) return;
    view.replaceChildren(
      button("Retry loading this page", () => render(), true),
    );
    showError(error);
  } finally {
    if (sequence === generation) view.removeAttribute("aria-busy");
  }
}

byId("login").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button");
  if (submit.disabled) return;
  submit.disabled = true;
  byId("login-error").textContent = "";
  setCredential(new FormData(form).get("key").trim());
  try {
    project = await api("project");
    form.reset();
    byId("project-name").textContent = project.name;
    byId("connect").hidden = true;
    byId("shell").hidden = false;
    await render();
  } catch (error) {
    setCredential("");
    byId("login-error").textContent = error.message;
    form.querySelector("input").focus();
  } finally {
    submit.disabled = false;
  }
};
byId("logout").onclick = () => {
  menu.setAttribute("aria-expanded", "false");
  setCredential("");
  project = null;
  generation++;
  view.replaceChildren();
  byId("shell").hidden = true;
  byId("connect").hidden = false;
  byId("project-name").textContent = "";
  byId("login-error").textContent = "";
  document.title = "Second Pass · Workbench";
  location.hash = "";
  byId("login").querySelector("input").focus();
};
byId("skip").onclick = (event) => {
  event.preventDefault();
  byId("content").focus();
};
const theme =
  localStorage.getItem("sp-theme") ||
  (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
document.documentElement.dataset.theme = theme;
byId("theme").onclick = () => {
  const value =
    document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = value;
  localStorage.setItem("sp-theme", value);
};
menu.onclick = () => {
  const open = menu.getAttribute("aria-expanded") === "true";
  menu.setAttribute("aria-expanded", String(!open));
};
for (const [label, entries] of navigation) {
  byId("navigation").append(
    el(
      "div",
      { class: "nav-group" },
      el("p", {}, label),
      ...entries.map((name) =>
        el(
          "a",
          {
            href: "#" + name.toLowerCase(),
            onclick: () => menu.setAttribute("aria-expanded", "false"),
          },
          name,
        ),
      ),
    ),
  );
}
window.addEventListener("hashchange", () => render());
