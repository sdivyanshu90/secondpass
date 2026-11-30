import {
  api,
  badge,
  box,
  button,
  confirmAction,
  date,
  disclosure,
  download,
  el,
  empty,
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
  shortId,
  submitForm,
  table,
  usd,
} from "./ui.js";

const statusTone = (status) =>
  ({ approved: "good", failed: "attention", interrupted: "attention" })[
    status
  ] || "";

function statusMessage(experiment) {
  const report = experiment.report;
  switch (experiment.status) {
    case "running":
      return "The development study is running. Refresh to check for recorded results.";
    case "final-running":
      return "The candidate is locked. The held-out study is running.";
    case "locked":
      return "The development gate passed. The candidate is locked for the held-out check.";
    case "pending":
      return "The held-out gate passed. A reviewer can now approve or reject this candidate.";
    case "approved":
      return report.approved_version
        ? "Approved as artifact version " + report.approved_version + "."
        : "The reviewer approved this candidate.";
    case "rejected":
      return "The reviewer rejected this candidate.";
    case "failed":
      return (
        "The " +
        (report.final ? "held-out" : "development") +
        " gate failed. Review the paired results below."
      );
    case "interrupted":
      if (report.interruption === "process_exit")
        return report.history?.some(({ status }) => status === "final-running")
          ? "The study process exited during the final check. The held-out cases remain consumed."
          : "The study process exited during development.";
      return "The study stopped before it finished. Check the operator’s study log for the cause.";
    default:
      return nice(experiment.status);
  }
}

function caseResults(baseline, candidate) {
  const baseByCase = new Map(baseline.map((r) => [r.case, r]));
  const result = (row) =>
    row?.passed == null ? "Unscored" : row.passed ? "Passed" : "Failed";
  return table(
    ["Case", "Baseline", "Candidate", "Candidate checks"],
    candidate.map((r) => {
      const base = baseByCase.get(r.case);
      const checks = Object.entries(r.checks || {})
        .map(([key, ok]) => nice(key) + " " + (ok ? "passed" : "failed"))
        .join(" · ");
      return [
        r.case,
        result(base),
        badge(
          result(r),
          r.passed === true ? "good" : r.passed === false ? "attention" : "",
        ),
        checks,
      ];
    }),
  );
}

export async function experimentDetail(id, refresh) {
  const path = route("experiments", id);
  const experiment = await api(path);
  const report = experiment.report;
  const active = ["running", "final-running"].includes(experiment.status);
  const decide = async (action) => {
    if (
      action === "final" &&
      !(await confirmAction(
        "Run the final check?",
        "This consumes the held-out partition for this snapshot.",
      ))
    )
      return;
    if (
      action === "reject" &&
      !(await confirmAction(
        "Reject this candidate?",
        "The experiment will close and retain its evidence.",
      ))
    )
      return;
    await api(path, "POST", { action });
    await refresh();
  };
  const controls = el(
    "div",
    { class: "actions" },
    experiment.status === "locked" && report.mode === "simulated fixture replay"
      ? button("Run final check", () => decide("final"))
      : null,
    experiment.status === "pending"
      ? button("Approve version", () => decide("approve"))
      : null,
    ["pending", "locked"].includes(experiment.status)
      ? button("Reject candidate", () => decide("reject"), true)
      : null,
    active ? button("Refresh results", () => refresh()) : null,
    report.diff
      ? button(
          "Download patch",
          () => download(path + "/patch", "agent.patch"),
          true,
        )
      : null,
  );
  const stages = [
    ["Development", report.development],
    ["Held-out", report.final],
  ].filter(([, values]) => values);
  const usage = stages.flatMap(([stage, values]) =>
    ["baseline", "candidate"].flatMap((name) => {
      const counts = values[name + "_usage"];
      return counts
        ? [
            [
              stage,
              name,
              counts.calls,
              num(counts.input_tokens),
              num(counts.output_tokens),
              ms(counts.mean_latency_ms),
              usd(counts.estimated_cost_usd),
            ],
          ]
        : [];
    }),
  );
  const selectedTrial =
    report.trials?.[report.selected_trial] ??
    report.trials?.find(
      (trial) =>
        JSON.stringify(trial.config) === JSON.stringify(report.candidate),
    );
  const perCase = [
    [
      "Development cases",
      report.development_baseline ?? report.baseline_dev,
      report.development_candidate ?? selectedTrial?.dev,
    ],
    ["Held-out cases", report.final_baseline, report.final_candidate],
  ].filter(([, baseline, candidate]) => baseline && candidate);
  return [
    link("All evaluations", "evaluations"),
    heading(
      "Candidate review",
      report.workload +
        " workload · " +
        report.mode +
        " · baseline v" +
        experiment.baseline,
    ),
    box(
      el(
        "div",
        { class: "review-state" },
        badge(experiment.status, statusTone(experiment.status)),
        el("p", {}, statusMessage(experiment)),
      ),
      controls,
    ),
    section("Paired evaluation"),
    (report.final || experiment.status === "locked") &&
    report.final?.independent_oracle !== true
      ? el("p", { class: "section-note" }, "The final check uses held-out cases with the development scorer.")
      : null,
    table(
      [
        "Partition",
        "Cases",
        "Baseline passed",
        "Candidate passed",
        "Regressions",
        "Policy regressions",
        "Gate",
      ],
      stages.map(([name, m]) => [
        name,
        m.n,
        m.baseline_pass,
        m.candidate_pass,
        m.regressions,
        m.policy_regressions,
        badge(
          m.passes_gate ? "Passed" : "Failed",
          m.passes_gate ? "good" : "attention",
        ),
      ]),
      "No completed partition has recorded results yet.",
    ),
    ...stages
      .filter(([, m]) => m.gate_reasons?.length)
      .map(([name, m]) =>
        box(
          el("h3", {}, name + " gate findings"),
          el("ul", {}, ...m.gate_reasons.map((reason) => el("li", {}, reason))),
        ),
      ),
    ...(usage.length
      ? [
          box(
            disclosure(
              "Model usage",
              table(
                [
                  "Partition",
                  "Version",
                  "Calls",
                  "Input tokens",
                  "Output tokens",
                  "Mean latency",
                  "Estimated USD",
                ],
                usage,
              ),
            ),
          ),
        ]
      : []),
    ...(stages.length
      ? [
          box(
            disclosure(
              "Quality, latency and cost",
              table(
                [
                  "Partition",
                  "Success rate",
                  "Candidate 95% interval",
                  "Mean latency change",
                  "Inference cost",
                ],
                stages.map(([name, m]) => [
                  name,
                  percent(m.task_success),
                  m.candidate_wilson95?.map(percent).join(" – "),
                  ms(m.latency_delta_ms),
                  usd(m.inference_cost_usd),
                ]),
              ),
            ),
          ),
        ]
      : []),
    ...perCase.map(([title, baseline, candidate]) =>
      box(disclosure(title, caseResults(baseline, candidate))),
    ),
    section(
      "Proposed change",
      link("Underlying issue", route("failures", experiment.cluster)),
    ),
    report.diff
      ? box(pre(report.diff))
      : empty("The candidate has no recorded artifact changes."),
    section("Interpretation"),
    box(
      el("p", {}, report.hypothesis),
      el("p", { class: "muted" }, report.limitations),
    ),
    section("Reproducibility"),
    box(
      pairs([
        ["Optimizer", report.optimizer],
        ["Runner", report.runner],
        ...(report.models
          ? [
              ["Baseline model", report.models.baseline.id],
              ["Candidate model", report.models.candidate.id],
            ]
          : []),
        ["Evaluator", report.evaluator],
        [
          "Dataset snapshot",
          link(experiment.dataset, route("datasets", experiment.dataset)),
        ],
        ["Execution budget", num(report.budget)],
        ...(report.planned_calls != null
          ? [
              ["Planned calls", num(report.planned_calls)],
              ["Attempted calls", num(report.attempted_calls)],
              ["Completed calls", num(report.completed_calls)],
            ]
          : []),
        ...(report.interruption ? [["Interruption", report.interruption]] : []),
      ]),
      disclosure("Full report and per-case results", pre(report)),
    ),
  ];
}

function intervalLabel(seconds) {
  if (seconds % 86400 === 0) return num(seconds / 86400) + " d";
  if (seconds % 3600 === 0) return num(seconds / 3600) + " h";
  if (seconds % 60 === 0) return num(seconds / 60) + " min";
  return num(seconds) + " s";
}
function scheduleActions(job, refresh) {
  const path = route("schedules", job.id);
  const form = el(
    "form",
    { class: "disclosure-form" },
    label(
      "Interval (seconds)",
      el("input", {
        name: "seconds",
        type: "number",
        required: true,
        min: 60,
        max: 31536000,
        value: job.interval_seconds,
      }),
    ),
    el("button", { type: "submit" }, "Save interval"),
  );
  submitForm(form, async (fields) => {
    await api(path, "PUT", { interval_seconds: Number(fields.get("seconds")) });
    await refresh("Schedule interval updated.");
  });
  return disclosure(
    "Manage schedule",
    form,
    button(
      "Cancel schedule",
      async () => {
        if (
          !(await confirmAction(
            "Cancel this schedule?",
            "This stops future runs of this schedule. Previous experiments remain available.",
          ))
        )
          return;
        await api(path, "DELETE");
        await refresh("Schedule canceled.");
      },
      true,
    ),
  );
}

export async function experiments(page, refresh) {
  const evaluations = page === "evaluations";
  const [rows, issues, schedules] = await Promise.all([
    api("experiments"),
    api("issues"),
    evaluations ? api("schedules") : [],
  ]);
  const issueById = new Map(issues.map((r) => [r.id, r]));
  function issueName(id) {
    return nice(issueById.get(id)?.category ?? id);
  }
  const listing = table(
    [
      evaluations ? "Experiment" : "Candidate",
      "Failure pattern",
      "Execution mode",
      "Baseline",
      "Status",
      "Created",
    ],
    rows.map((r) => [
      link(shortId(r.id), route(page, r.id)),
      link(issueName(r.cluster), route("failures", r.cluster)),
      r.mode,
      "v" + r.baseline,
      badge(r.status, statusTone(r.status)),
      date(r.created),
    ]),
    "Review a failure and launch an experiment to compare a candidate.",
  );
  return [
    heading(evaluations ? "Evaluations" : "Improvements"),
    section(
      evaluations ? "Experiments" : "Candidate changes",
      link("Inspect failures", "failures"),
    ),
    listing,
    ...(evaluations
      ? [
          section("Scheduled evaluations"),
          el(
            "p",
            { class: "section-note" },
            "The local evaluation worker runs these development checks. Create a schedule from a reviewed failure.",
          ),
          table(
            [
              "Failure pattern",
              "Snapshot",
              "Interval",
              "Execution budget",
              "Next due",
              "Last result",
              "Actions",
            ],
            schedules.map((s) => [
              link(issueName(s.cluster), route("failures", s.cluster)),
              link(shortId(s.dataset), route("datasets", s.dataset)),
              intervalLabel(s.interval_seconds),
              num(s.budget),
              date(s.due),
              s.last_error
                ? el("span", { class: "attention" }, s.last_error)
                : s.last_run
                  ? link("View experiment", route("evaluations", s.last_run))
                  : "Awaiting first run",
              scheduleActions(s, refresh),
            ]),
            "No recurring evaluations are scheduled.",
          ),
        ]
      : []),
  ];
}
