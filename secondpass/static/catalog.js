import {
  api,
  box,
  date,
  disclosure,
  el,
  heading,
  label,
  link,
  metrics,
  ms,
  nice,
  num,
  pairs,
  percent,
  route,
  section,
  shortId,
  submitForm,
  table,
} from "./ui.js";

export async function datasets(id) {
  if (!id) {
    const rows = await api("datasets");
    return [
      heading(
        "Datasets",
        "Immutable snapshots with group-separated evaluation partitions.",
      ),
      table(
        [
          "Snapshot",
          "Workload",
          "Training",
          "Development",
          "Held-out",
          "Final check",
          "Created",
        ],
        rows.map((s) => [
          link(shortId(s.id), route("datasets", s.id)),
          s.workload,
          num(s.partitions.train),
          num(s.partitions.dev),
          num(s.partitions.test),
          s.final_unavailable_reason ?? "Available",
          date(s.created),
        ]),
        "Import a reviewed dataset with the secondpass dataset command.",
      ),
    ];
  }
  const report = await api(route("datasets", id) + "/detectors");
  const overall = report.overall;
  return [
    link("All datasets", "datasets"),
    heading("Detector evaluation", id),
    el(
      "p",
      { class: "section-note" },
      [
        report.workload + " workload",
        report.mode,
        report.evaluator,
        report.partitions.map(nice).join(" + ") + " partitions",
      ].join(" · "),
    ),
    metrics([
      ["Cases", num(report.n)],
      ["Unlabeled", num(report.unlabeled)],
      ["Abstained", num(overall.abstained)],
      ["Coverage", percent(overall.coverage)],
    ]),
    section("Scored labels"),
    box(
      pairs([
        ["Precision", percent(overall.precision)],
        ["Recall on scored cases", percent(overall.recall_on_scored)],
        ["Recall on all positives", percent(overall.recall_all_positives)],
        ["True positives", num(overall.true_positive)],
        ["False positives", num(overall.false_positive)],
        ["True negatives", num(overall.true_negative)],
        ["False negatives", num(overall.false_negative)],
      ]),
    ),
    section("Detections by category"),
    table(
      ["Failure category", "Labeled positives", "Detected", "Missed"],
      report.categories.map((c) => [
        nice(c.category),
        c.positives,
        c.detected,
        c.missed,
      ]),
      "No labeled failure categories were found.",
    ),
  ];
}

function registrationForm(refresh) {
  const textInput = (name, length, required = false) =>
    el("input", { name, maxlength: length, required });
  const form = el(
    "form",
    { class: "disclosure-form narrow" },
    label("Model ID", textInput("id", 160, true)),
    label("Model provenance", textInput("provenance", 160, true)),
    label("Model license", textInput("license", 160, true)),
    label("Artifact reference", textInput("artifact", 1024, true)),
    label("Training dataset (optional)", textInput("training_dataset", 160)),
    label(
      "Training configuration (optional)",
      el("textarea", { name: "training_config", rows: 3, maxlength: 4000 }),
    ),
    el(
      "div",
      { class: "form-row" },
      label(
        "Parameter count (optional)",
        el("input", { name: "parameters", type: "number", min: 1, max: 1e15 }),
      ),
      label(
        "Memory in GiB (optional)",
        el("input", {
          name: "memory_gib",
          type: "number",
          min: 0,
          step: "any",
        }),
      ),
    ),
    el("button", { type: "submit" }, "Register model"),
  );
  return submitForm(form, async (fields) => {
    const record = {};
    for (const [key, raw] of fields) {
      const value = raw.trim();
      if (value)
        record[key] = ["parameters", "memory_gib"].includes(key)
          ? Number(value)
          : value;
    }
    await api("model-registry", "POST", record);
    await refresh("Model registered.");
  });
}

export async function models(refresh, canRegister) {
  const [observed, registry] = await Promise.all([
    api("models"),
    api("model-registry"),
  ]);
  return [
    heading("Models"),
    section("Observed versions"),
    table(
      [
        "Model",
        "Agent",
        "Agent version",
        "Prompt version",
        "Traces",
        "Mean latency",
        "Reported successes / outcomes",
      ],
      observed.map((r) => [
        r.model,
        r.agent,
        r.agent_version,
        r.prompt_version,
        r.traces,
        ms(r.mean_latency_ms),
        num(r.successes) + " / " + num(r.measured),
      ]),
      "No model or prompt versions have been recorded.",
    ),
    section("Model registry"),
    table(
      ["Model ID", "Provenance", "License", "Artifact and training details"],
      registry.map((r) => [
        r.id,
        r.provenance,
        r.license,
        disclosure(
          "Model details",
          pairs([
            ["Artifact", r.artifact],
            ["Training dataset", r.training_dataset],
            ["Configuration", r.training_config],
            ["Parameters", num(r.parameters)],
            ["Memory (GiB)", num(r.memory_gib)],
            ["Registered", date(r.created)],
          ]),
        ),
      ]),
      "No specialized models have been registered.",
    ),
    canRegister ? box(disclosure("Add model to registry", registrationForm(refresh))) : null,
  ];
}
