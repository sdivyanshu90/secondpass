import {
  api,
  badge,
  box,
  button,
  confirmAction,
  date,
  disclosure,
  el,
  empty,
  findingWeight,
  heading,
  label,
  link,
  metrics,
  nice,
  num,
  pairs,
  route,
  section,
  submitForm,
  table,
} from "./ui.js";

export function issuesTable(rows, { summary = false } = {}) {
  return table(
    [
      "Failure pattern",
      ...(summary ? [] : ["Tool"]),
      "Events",
      "Severity",
      "Review",
    ],
    rows.map((r) => [
      el(
        "div",
        { class: "failure-cell" },
        link(nice(r.category), route("failures", r.id)),
        el("small", {}, r.agent + " / " + r.intent),
      ),
      ...(summary ? [] : [r.tool || null]),
      r.frequency,
      badge(r.severity + " / 5", r.severity >= 4 ? "attention" : ""),
      badge(r.status, r.status === "reviewed" ? "good" : ""),
    ]),
    "No failure patterns match this view.",
  );
}

function snapshotSelect(snapshots) {
  return el(
    "select",
    { name: "dataset" },
    ...snapshots.map((s) =>
      el(
        "option",
        { value: s.id },
        s.workload + " · " + s.id.slice(0, 12) + " · " + date(s.created),
      ),
    ),
  );
}
function evaluationControls(issue) {
  const { workload, supported, snapshots } = issue.evaluation;
  if (!supported)
    return empty(
      "The " +
        workload +
        " runner has no configuration search for this agent and failure pattern.",
    );
  if (issue.status !== "reviewed")
    return empty(
      "Mark this issue reviewed to evaluate a configuration change.",
    );
  if (!snapshots.length)
    return empty(
      "No " +
        workload +
        " snapshot with an available final check has training examples labeled for this failure and intent.",
    );
  const launch = el(
    "form",
    { class: "toolbar" },
    label("Dataset snapshot", snapshotSelect(snapshots)),
    label(
      "Execution budget",
      el("input", {
        type: "number",
        name: "budget",
        min: 1,
        max: 10000,
        value: 100,
        required: true,
      }),
    ),
    el("button", { type: "submit" }, "Launch experiment"),
  );
  submitForm(launch, async (fields) => {
    const result = await api("experiments", "POST", {
      cluster: issue.id,
      dataset: fields.get("dataset"),
      budget: Number(fields.get("budget")),
    });
    location.hash = route("evaluations", result.id);
  });
  const schedule = el(
    "form",
    { class: "disclosure-form narrow" },
    label("Scheduled snapshot", snapshotSelect(snapshots)),
    label(
      "Executions per scheduled run",
      el("input", {
        type: "number",
        name: "budget",
        min: 1,
        max: 10000,
        value: 1000,
        required: true,
      }),
    ),
    label(
      "Repeat every (minutes)",
      el("input", {
        type: "number",
        name: "minutes",
        min: 1,
        max: 525600,
        value: 1440,
        required: true,
      }),
    ),
    el("button", { type: "submit" }, "Create schedule"),
  );
  submitForm(schedule, async (fields) => {
    await api("schedules", "POST", {
      cluster: issue.id,
      dataset: fields.get("dataset"),
      budget: Number(fields.get("budget")),
      interval_seconds: 60 * Number(fields.get("minutes")),
    });
    location.hash = "evaluations";
  });
  return box(launch, disclosure("Schedule recurring evaluation", schedule));
}

function organization(issue, issues) {
  const others = issues.filter(
    (r) =>
      r.id !== issue.id &&
      !r.merged_into &&
      r.agent === issue.agent &&
      r.category === issue.category &&
      r.tool === issue.tool,
  );
  const merge = el(
    "form",
    { class: "narrow disclosure-form" },
    label(
      "Destination issue",
      el(
        "select",
        { name: "target", required: true },
        el("option", { value: "" }, "Choose an issue"),
        ...others.map((r) =>
          el(
            "option",
            { value: r.id },
            nice(r.category) + " · " + r.intent + " · " + r.id.slice(0, 12),
          ),
        ),
      ),
    ),
    label(
      "Reason for merging",
      el("input", { name: "reason", required: true, maxlength: 1000 }),
    ),
    el("button", { type: "submit" }, "Merge issues"),
  );
  submitForm(merge, async (fields) => {
    if (
      !(await confirmAction(
        "Merge these issues?",
        "The source issue’s evidence will move to the destination issue.",
      ))
    )
      return;
    const result = await api(route("issues", issue.id) + "/merge", "POST", {
      target: fields.get("target"),
      reason: fields.get("reason").trim(),
    });
    location.hash = route("failures", result.id);
  });
  const traces = [...new Set(issue.findings.map((f) => f.trace))];
  const split = el(
    "form",
    { class: "narrow disclosure-form" },
    el(
      "fieldset",
      { class: "checklist" },
      el("legend", {}, "Traces to move to the new issue"),
      ...traces.map((trace) =>
        el(
          "label",
          {},
          el("input", { type: "checkbox", name: "traces", value: trace }),
          trace,
        ),
      ),
    ),
    label(
      "Reason for splitting",
      el("input", { name: "reason", required: true, maxlength: 1000 }),
    ),
    el("button", { type: "submit" }, "Split selected traces"),
  );
  submitForm(split, async (fields) => {
    const selected = fields.getAll("traces");
    if (!selected.length) throw Error("Select at least one trace to move.");
    if (
      !(await confirmAction(
        "Split this issue?",
        "Move " + selected.length + " selected source trace(s) to a new issue.",
      ))
    )
      return;
    const result = await api(route("issues", issue.id) + "/split", "POST", {
      traces: selected,
      reason: fields.get("reason").trim(),
    });
    location.hash = route("failures", result.id);
  });
  return box(
    disclosure(
      "Split issue",
      traces.length > 1 || issue.frequency > 1
        ? split
        : el(
            "p",
            { class: "muted" },
            "Splitting requires at least two source traces.",
          ),
    ),
    disclosure(
      "Merge with another issue",
      others.length
        ? merge
        : el(
            "p",
            { class: "muted" },
            "No other issue has the same agent, category and tool.",
          ),
    ),
  );
}

export async function issueDetail(id, refresh) {
  const [issue, allIssues] = await Promise.all([
    api(route("issues", id)),
    api("issues"),
  ]);
  const update = async (status) => {
    await api(route("issues", id), "POST", { status });
    await refresh("Issue marked " + status + ".");
  };
  const title = [
    link("All failures", "failures"),
    heading(
      nice(issue.category),
      issue.agent +
        " · " +
        issue.intent +
        (issue.tool ? " · " + issue.tool : ""),
    ),
  ];
  if (issue.merged_into) {
    return [
      ...title,
      box(
        badge("Merged"),
        el(
          "p",
          {},
          "The evidence from this issue is available in the ",
          link("destination issue", route("failures", issue.merged_into)),
          ".",
        ),
      ),
    ];
  }
  const actions = el(
    "div",
    { class: "actions" },
    badge(issue.status, issue.status === "reviewed" ? "good" : ""),
    issue.status !== "reviewed"
      ? button("Mark reviewed", () => update("reviewed"))
      : null,
    issue.status !== "dismissed"
      ? button(
          "Dismiss",
          async () => {
            if (
              await confirmAction(
                "Dismiss this issue?",
                "Its evidence will stay available for review.",
              )
            )
              await update("dismissed");
          },
          true,
        )
      : button("Reopen", () => update("open"), true),
  );
  const history = issue.frequency_history || [];
  return [
    ...title,
    actions,
    ...(issue.frequency != null
      ? [
          section("Impact", badge(issue.recurrence)),
          metrics([
            ["Occurrences", num(issue.frequency)],
            ["Affected users", num(issue.affected_users)],
            ["Affected sessions", num(issue.affected_sessions)],
            ["Reported failures", num(issue.reported_failures)],
            ["Reported successes", num(issue.reported_successes)],
            ["Priority score", num(issue.priority_score)],
          ]),
        ]
      : []),
    ...(history.length
      ? [
          box(
            disclosure(
              "Frequency history",
              table(
                ["Period", "Occurrences"],
                history.map((r) => [r.day, r.count]),
              ),
            ),
          ),
        ]
      : []),
    section("Supporting evidence"),
    table(
      ["Trace", "Span", "Observed signal", "Source", "Policy weight"],
      issue.findings.map((f) => [
        link(f.trace, route("traces", f.trace)),
        f.span,
        f.evidence,
        nice(f.method),
        findingWeight(f),
      ]),
      "No source traces remain for this issue.",
    ),
    section("Ranked hypotheses"),
    ...issue.hypotheses.map((h) =>
      box(
        el("h3", {}, h.rank + ". " + h.description),
        el("p", {}, h.experiment),
        ...(h.supporting_evidence?.length
          ? [
              disclosure(
                "Supporting observations",
                ...h.supporting_evidence.map((c) =>
                  el(
                    "p",
                    {},
                    c.evidence + " ",
                    link(c.trace, route("traces", c.trace)),
                  ),
                ),
              ),
            ]
          : []),
        ...(h.counterevidence?.length
          ? [
              disclosure(
                "Contradictory observations",
                ...h.counterevidence.map((c) =>
                  el(
                    "p",
                    {},
                    c.evidence + " ",
                    link(c.trace, route("traces", c.trace)),
                  ),
                ),
              ),
            ]
          : []),
      ),
    ),
    section("Affected versions"),
    table(["Agent version", "Model", "Prompt version"], issue.versions),
    section("Interventions"),
    ...issue.interventions.map((i) =>
      box(
        el("h3", {}, (i.rank ? i.rank + ". " : "") + nice(i.type)),
        el("p", {}, i.reason),
        el(
          "p",
          { class: "muted" },
          [i.effort, i.risk, i.uncertainty + " uncertainty"].join(" · "),
        ),
        i.factors
          ? disclosure(
              "Ranking factors",
              pairs([
                ["Policy score", num(i.score)],
                ...Object.entries(i.factors).map(([k, v]) => [nice(k), num(v)]),
              ]),
            )
          : null,
      ),
    ),
    section("Controlled evaluation"),
    evaluationControls(issue),
    section("Issue membership"),
    organization(issue, allIssues),
  ];
}
