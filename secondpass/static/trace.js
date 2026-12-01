import {
  api,
  badge,
  box,
  button,
  byId,
  confirmAction,
  date,
  disclosure,
  download,
  el,
  empty,
  findingWeight,
  heading,
  label,
  link,
  ms,
  nice,
  num,
  pairs,
  percent,
  pre,
  route,
  section,
  submitForm,
  table,
  usd,
} from "./ui.js";

function waterfall(trace) {
  if (!trace.spans.length) return empty("This trace has no recorded spans.");
  const children = new Map();
  const ordered = [...trace.spans].sort((a, b) => a.offset_ms - b.offset_ms);
  for (const span of ordered) {
    if (!children.has(span.parent)) children.set(span.parent, []);
    children.get(span.parent).push(span);
  }
  const end = Math.max(
    trace.duration_ms || 0,
    ...ordered.map((s) => s.offset_ms + s.duration_ms),
  );
  function branch(parent, depth) {
    const siblings = children.get(parent);
    if (!siblings) return null;
    return el(
      "ul",
      { class: "span-list" },
      ...siblings.map((span) => {
        const start = span.offset_ms;
        const bar = el("span", { class: "span-bar " + span.status });
        bar.style.left =
          "min(" + (end ? (100 * start) / end : 0) + "%, calc(100% - 2px))";
        bar.style.width = (end ? (100 * span.duration_ms) / end : 0) + "%";
        const name = el(
          "span",
          { class: "span-name" },
          el("span", { class: "chevron", "aria-hidden": "true" }),
          span.name,
        );
        name.style.setProperty("--depth", depth);
        const timing =
          "Starts at " +
          ms(start) +
          ", ends at " +
          ms(start + span.duration_ms);
        const row = el(
          "details",
          { id: "span-" + span.id, class: "span-detail" },
          el(
            "summary",
            { class: "span-summary", title: timing },
            name,
            el("span", { class: "span-track", "aria-hidden": "true" }, bar),
            el(
              "span",
              { class: "timing" },
              el("span", { class: "sr-only" }, "Start "),
              ms(start),
            ),
            el(
              "span",
              { class: "timing" },
              el("span", { class: "sr-only" }, "Duration "),
              ms(span.duration_ms),
            ),
          ),
          el(
            "div",
            { class: "span-body" },
            pairs([
              ["Span ID", span.id],
              ["Parent", span.parent],
              ["Kind", span.kind],
              [
                "Status",
                badge(
                  span.status,
                  ["error", "timeout"].includes(span.status) ? "attention" : "",
                ),
              ],
              ["Retries", span.retry],
            ]),
            el(
              "div",
              { class: "io" },
              el("div", {}, el("h3", {}, "Input"), pre(span.input)),
              el("div", {}, el("h3", {}, "Output"), pre(span.output)),
            ),
          ),
        );
        return el("li", {}, row, branch(span.id, depth + 1));
      }),
    );
  }
  return el(
    "div",
    { class: "waterfall" },
    el(
      "div",
      { class: "waterfall-head", "aria-hidden": "true" },
      el("span", {}, "Span"),
      el(
        "div",
        { class: "axis" },
        el("span", {}, "0 ms"),
        el("span", {}, ms(end)),
      ),
      el("span", {}, "Start"),
      el("span", {}, "Duration"),
    ),
    branch(null, 0),
  );
}

function spanReference(id) {
  if (!id) return "—";
  return el(
    "button",
    {
      type: "button",
      class: "text-button",
      onclick: () => {
        const details = byId("span-" + id);
        if (details) {
          details.open = true;
          details.querySelector("summary").focus();
        }
      },
    },
    id,
  );
}

function judgmentTable(trace) {
  // The judge indexes only the user and assistant turns in its redacted transcript.
  const turns = trace.messages.flatMap((m, index) =>
    ["user", "assistant"].includes(m.role) ? [index] : [],
  );
  return table(
    [
      "Inferred verdict",
      "Judge model",
      "Rubric version",
      "Model estimate",
      "Quoted evidence",
      "Reason",
    ],
    trace.judgments.map((j) => {
      const index = turns[j.message_index];
      const reference =
        index == null
          ? null
          : el(
              "button",
              {
                type: "button",
                class: "text-button",
                title: "Judge transcript index " + j.message_index,
                onclick: () => byId("message-" + index).focus(),
              },
              "Message " + (index + 1),
            );
      const verdict =
        { pass: "Pass", fail: "Fail", abstain: "Abstained" }[j.verdict] ??
        j.verdict;
      return [
        badge(verdict, j.verdict === "fail" ? "attention" : ""),
        j.model,
        j.rubric_version,
        percent(j.confidence),
        j.evidence
          ? el(
              "div",
              {},
              el("q", {}, j.evidence),
              reference ? el("p", {}, reference) : null,
            )
          : null,
        nice(j.reason),
      ];
    }),
  );
}

function annotationForm(trace, rules, reviewer, refresh) {
  const form = el(
    "form",
    { class: "narrow disclosure-form" },
    label(
      "Failure category",
      el(
        "select",
        { name: "category", required: true },
        el("option", { value: "" }, "Choose a category"),
        ...[...rules]
          .sort()
          .map((name) => el("option", { value: name }, nice(name))),
      ),
    ),
    label(
      "Related span",
      el(
        "select",
        { name: "span" },
        el("option", { value: "" }, "Whole trace"),
        ...trace.spans.map((span) =>
          el("option", { value: span.id }, span.name + " · " + span.id),
        ),
      ),
    ),
    label(
      "Observed evidence",
      el("textarea", {
        name: "evidence",
        rows: 3,
        required: true,
        maxlength: 4000,
      }),
    ),
    reviewer
      ? el("p", { class: "muted" }, "Reviewing as " + reviewer)
      : label(
          "Reviewer name",
          el("input", { name: "reviewer", required: true, maxlength: 160 }),
        ),
    el("button", { type: "submit" }, "Save annotation"),
  );
  return submitForm(form, async (fields) => {
    if (
      trace.training &&
      !(await confirmAction(
        "Record this new finding?",
        "Adding a finding withdraws the current training approval for this trace.",
      ))
    )
      return;
    await api(route("traces", trace.id) + "/annotations", "POST", {
      category: fields.get("category"),
      span: fields.get("span") || null,
      evidence: fields.get("evidence").trim(),
      reviewer: fields.get("reviewer")?.trim() || null,
    });
    await refresh("Annotation saved.");
  });
}

function trainingReview(trace, refresh) {
  const last = trace.messages.at(-1);
  if (
    !trace.messages.some((m) => m.role === "user" && m.content.trim()) ||
    last?.role !== "assistant"
  ) {
    return empty(
      "Training requires a user request followed by a final assistant response.",
    );
  }
  const approval = trace.training;
  const needsCorrection = trace.requires_training_correction;
  const form = el(
    "form",
    { class: "narrow" },
    el(
      "p",
      { id: "target-help", class: "muted" },
      needsCorrection
        ? "Enter a different, reviewed response to use as the training target for this trace."
        : "Review the recorded final response and edit the training target if needed.",
    ),
    label(
      "Reviewed target",
      el(
        "textarea",
        {
          name: "correction",
          rows: 3,
          required: true,
          maxlength: 16000,
          "aria-describedby": "target-help",
        },
        approval?.target ?? (needsCorrection ? "" : last.content),
      ),
    ),
    label(
      "Data-use license",
      el("input", {
        name: "license",
        required: true,
        maxlength: 160,
        value: approval?.license || "",
      }),
    ),
    el(
      "label",
      {},
      el("input", { type: "checkbox", required: true }),
      "I reviewed this target and authorize its use for training.",
    ),
    el(
      "button",
      { type: "submit" },
      approval ? "Update approved example" : "Approve example",
    ),
  );
  submitForm(form, async (fields) => {
    await api(route("traces", trace.id) + "/training", "POST", {
      authorized: true,
      license: fields.get("license").trim(),
      correction: fields.get("correction").trim(),
    });
    location.hash = "training";
  });
  const revoke = approval
    ? button(
        "Withdraw training approval",
        async () => {
          if (
            !(await confirmAction(
              "Withdraw training approval?",
              "Future training exports will exclude this trace.",
            ))
          )
            return;
          await api(route("traces", trace.id) + "/training", "DELETE");
          await refresh("Training approval withdrawn.");
        },
        true,
      )
    : null;
  return box(
    approval
      ? el(
          "p",
          { class: "approval-status" },
          badge("Approved for training", "good"),
        )
      : null,
    form,
    revoke,
  );
}

export async function traceDetail(id, rules, access, refresh) {
  const trace = await api(route("traces", id));
  return [
    link("All traces", "traces"),
    heading(trace.id, [trace.agent, trace.mode, trace.model].join(" · ")),
    section(
      "Conversation",
      link(
        trace.session,
        "traces?session=" + encodeURIComponent(trace.session),
      ),
    ),
    trace.messages.length
      ? el(
          "div",
          { class: "chat" },
          ...trace.messages.map((m, index) =>
            el(
              "div",
              { class: "message", id: "message-" + index, tabindex: -1 },
              el("span", { class: "tag" }, m.role),
              el("p", {}, m.content),
            ),
          ),
        )
      : empty("This trace has no recorded messages."),
    section("Reported outcome"),
    trace.outcome
      ? box(
          badge(
            trace.outcome.success ? "Success" : "Failure",
            trace.outcome.success ? "good" : "attention",
          ),
          " " + trace.outcome.source,
          trace.outcome.detail ? el("p", {}, trace.outcome.detail) : null,
        )
      : empty("No external outcome was recorded."),
    ...(trace.judgments?.length
      ? [section("Inferred model judgments"), judgmentTable(trace)]
      : []),
    section("Span waterfall"),
    waterfall(trace),
    section("Findings"),
    table(
      ["Failure pattern", "Evidence", "Span", "Source", "Policy weight"],
      trace.findings.map((f) => [
        link(nice(f.category), route("failures", f.cluster)),
        f.evidence,
        spanReference(f.span),
        disclosure(
          f.method === "model-judge"
            ? "Model judgment (inferred)"
            : nice(f.method),
          el("p", {}, f.evaluator),
          el("p", {}, date(f.timestamp)),
        ),
        findingWeight(f),
      ]),
      "No findings have been recorded for this trace.",
    ),
    box(
      trace.annotations?.length
        ? disclosure(
            "Recent human annotations",
            table(
              ["Reviewer", "Reviewer ID", "Failure pattern", "Evidence", "Recorded"],
              trace.annotations.map((a) => [
                a.reviewer, a.actor || "Unverified", nice(a.category), a.evidence, date(a.created),
              ]),
            ),
          )
        : null,
      disclosure("Add human annotation", annotationForm(trace, rules, access.reviewer, refresh)),
    ),
    section("Trace details"),
    box(
      pairs([
        ["Agent version", trace.version],
        ["Prompt version", trace.prompt_version],
        ["Intent", trace.intent],
        ["Conversation", trace.conversation],
        ["User", trace.user],
        ["Feedback", trace.feedback],
        ["Trace duration", ms(trace.duration_ms)],
        [
          "Input / output tokens",
          num(trace.input_tokens) + " / " + num(trace.output_tokens),
        ],
        [
          "Inference cost",
          trace.cost_kind
            ? usd(trace.cost_usd) + " (" + trace.cost_kind + ")"
            : null,
        ],
      ]),
    ),
    section("Training eligibility"),
    trainingReview(trace, refresh),
    access.role === "owner" ? section("Data retention") : null,
    access.role === "owner" ? button(
      "Delete trace",
      async () => {
        if (
          await confirmAction(
            "Delete this trace?",
            "This removes its spans, findings and training approval.",
          )
        ) {
          await api(route("traces", id), "DELETE");
          location.hash = "traces";
        }
      },
      true,
    ) : null,
  ];
}

export async function training() {
  const rows = await api("training");
  return [
    heading("Training", "Human-approved targets for supervised training."),
    section("Approved examples", link("Review traces", "traces")),
    table(
      ["Source trace", "Data-use license"],
      rows.map((r) => [link(r.trace, route("traces", r.trace)), r.license]),
      "No examples are approved. Open a trace to review its target and grant permission.",
    ),
    ...(rows.length
      ? [
          section("Conversational JSONL"),
          button("Export approved examples", () =>
            download("training/export", "training.jsonl"),
          ),
        ]
      : []),
  ];
}
