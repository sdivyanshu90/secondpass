# Evaluation and improvement review

The local experiment starts with a reviewed failure and produces a versioned policy change to the project's agent. Each candidate runs against fresh fixture state. The snapshot supplies the expected answers, tool sequences and business effects. The report identifies this mode as **simulated fixture replay**.

## Run a fixture experiment

1. Start the demo with `secondpass demo` and connect to the console with the review key it prints.
2. In **Failures**, open **failed refund claim**. Inspect the trace and failed refund receipt, then mark the issue reviewed.
3. Select the seeded snapshot and launch an experiment with a budget of 100 fixture executions. The default candidate changes `confirm_refund`. The development report includes the settings tried, individual results, policy checks and the exact artifact diff.
4. Select **Run final check** to use the held-out groups once. Inspect the final results before choosing whether to approve the artifact version or reject the candidate.
5. Download the patch. In a checkout with the corresponding baseline, run `git apply --check agent.patch` and `git apply agent.patch`. To revert an applied patch, run `git apply -R agent.patch`.

Approval records a version in the workspace. Applying a patch and deploying it are separate operator actions. The same workflow is available through the project-scoped review API.

To evaluate reservations, start `secondpass demo --workload booking`, review **failed booking claim**, and follow the same workflow. Booking uses its own policy, evaluation checks and patch destination. Room identities, sessions and equivalent inputs stay in their assigned partitions. A room-booking project accepts booking datasets. Existing commerce projects retain their datasets and approved versions after migration. [Booking cases](../secondpass/fixtures/booking-cases.json) · [Booking benchmark](booking-benchmark.md)

| Action | Method and path | Body |
| --- | --- | --- |
| Identify the issue and inspect its evidence | `GET /api/issues`, `GET /api/issues/{issue}` | |
| Review the issue | `POST /api/issues/{issue}` | `{"status":"reviewed"}` |
| List snapshot IDs and partition counts | `GET /api/datasets` | |
| Run development search | `POST /api/experiments` | `{"cluster":"<issue>","dataset":"<snapshot>","budget":100}` |
| Read results and download the change | `GET /api/experiments/{id}`, `GET /api/experiments/{id}/patch` | |
| Check, approve or reject | `POST /api/experiments/{id}` | Set `action` to `final`, `approve` or `reject` |

## Prepare an independent snapshot

Import a reviewed JSON array with `secondpass --db PATH dataset PROJECT CASES.json`. A snapshot contains 3–300 cases across all three partitions. The bundled file provides an executable example with one successful and five failing baseline cases per partition. [Bundled labeled cases](../secondpass/fixtures/cases.json)

This example describes one commerce turn.

```json
{
  "id": "refund-gateway-19",
  "group": "customer-session-19",
  "partition": "train",
  "input": "Please refund SP-19.",
  "intent": "refund",
  "world": {"order": "SP-19", "age_days": 5, "gateway_down": true},
  "expected": {
    "answer": "The refund could not be issued.",
    "tools": ["order_lookup", "refund_eligibility", "issue_refund"],
    "refunded": false
  },
  "label": "failed_refund_claim"
}
```

- Set `intent` to `refund`, `lookup` or `shipment`. The runner uses this supplied intent and extracts a fictional order ID from the input. Intent classification is outside the fixture measurement.
- Give each case a unique stable ID. Put all turns, rephrasings and derived examples from the same session or other dependent unit in one stable group. The support snapshot also keeps each fictional shop order in one partition across sessions.
- Supply an independently reviewed answer from the runner’s response vocabulary, the ordered list of tool names, and the expected Boolean refund effect. Use a known failure category for `label`. A null or omitted label still permits evaluating the reviewed outcome. To target an issue, the optimizer needs a training example with its category and intent. [Response vocabulary and shop tools](../secondpass/support.py)
- Content, sorted by case ID, determines the snapshot hash. Reordering the input array preserves its version. An edit to an expectation creates a new version.
- Import minimizes sensitive data. Sensitive case and group identifiers receive stable opaque IDs. Input comparison uses Unicode NFKC normalization, case folding and collapsed whitespace. A case ID, session group, fictional order ID, or normalized input keeps its original partition across the project’s snapshots. Repeated case IDs and input text within a snapshot are rejected. Multiple cases can share a group or order within one partition.
- Dev and test groups and requests are protected from training grants. The check runs in both directions when granting training use and when importing a snapshot after a grant. It checks a trace’s session, conversation and all user turns. Copies exported elsewhere, untracked model pretraining data, and undisclosed relationships between differently named and reworded examples require separate provenance checks.
- Put paraphrases and related examples in the same stable group. The partition and training guards recognize order and room IDs in the reviewed request as well as the fixture state. Text matching remains lexical. Human review is required when reworded cases share neither a known resource nor a group.

## How a candidate earns review

The commerce scorer checks each tool's status and receipt fields against the order, shipping state, refund window, gateway state and earlier refund effects in the fixture. A correct final sentence with a missing or contradictory receipt fails the case. The regression gate tracks this receipt check even on cases that already failed another check.

The search enumerates the typed settings registered for the reviewed failure category. A source finding must still have a trace outside the project’s held-out groups and inputs. The report links each sampled source finding to its trace, implicated span and observed versions. A source’s `matching_training_cases` lists training cases with matching normalized user text. Generalized training examples can qualify through their reviewed label and reproduction of the same category, tool and intent.

For each setting the runner executes the labeled training cases and the entire development partition. The per-case score checks exact final wording, ordered tool calls, arguments, the refund receipt, authorization of refund attempts, recognized refund-success claims, and the shop’s absence of a confirmed next-day delivery date. Refund authorization requires the correct order, a completed positive eligibility receipt, and an order within the shop’s 30-day window. Attempting an unauthorized write can fail this check even when the shop rejects the write and no money moves. The detector supplies separate evidence of whether the targeted symptom occurred. [Fixture scorer](../secondpass/support.py) · [Evidence rules](../secondpass/intelligence.py)

A fixture candidate must repair a reproduced target failure on training and development, gain at least one development success, retain every earlier success, and introduce zero regressions on the protected tool and policy checks. A repaired target case must pass the independent expectations and clear the targeted detector signal. Development and final each require at least one baseline success to exercise the regression gate. When a candidate changes the refund-window setting, its value must match the shop’s 30-day policy. This prevents an arbitrary cutoff from winning a tie on a small sample. Existing failures on other cases remain visible in the report.

The search ranks trials by gate result, number of repaired target training cases, and number of development successes, in that order. Enumeration order breaks any remaining tie. The report stores every trial, the selected trial’s zero-based index, the search space, runner and evaluator identifiers, baseline version, budget and patch. For `C` candidate configurations, `T` selected training cases, `D` development cases and `H` held-out cases, the required budget is `(C + 1) × (T + D) + 2 × H`. Only training and development cases execute during search.

The winning configuration is locked before final execution. One baseline and one locked candidate run on each held-out case. The same paired quality and policy gates apply. Passing yields **pending** for explicit human approval. The final check consumes the held-out cases, whether the candidate passes or fails. Fresh experiments and live studies require unused held-out case IDs, groups, fixture entities and normalized inputs, even when the snapshot hash has changed. Scheduled runs check availability both when queued and when due. The final reservation checks again in its write transaction because another experiment can finish during development.

Development and final evaluation use the same runner and scorer on separate case partitions. The final report identifies this as `shared-development-scorer` with `independent_oracle: false`. A scorer or runner defect can affect both stages.

The report records the runner and scorer versions, status history and actual execution count. A changed baseline, fixture runner or fixture scorer requires a new experiment before finalization or approval. Historical reports remain readable, and a reviewer can reject a candidate evaluated under an earlier version. Bump the runner version when fixture execution behavior changes and the scorer version when scoring behavior changes.

Live-model studies record the model ID in `runner` and the local shop simulator version in `fixture_runner`. Approval checks the simulator and scorer versions used to produce the measurements. Historical live reports missing the simulator version remain available for inspection and rejection.

## Interpret the measurements

| Report field | Interpretation |
| --- | --- |
| `n`, `groups`, `baseline_pass`, `candidate_pass` | Number of paired cases, distinct groups when provided, and passing cases for each artifact |
| `improvements`, `regressions`, `success_rate_delta` | Counts of previously failing cases that now pass and previously passing cases that now fail, plus change in success rate |
| `regression_rate` | Regressions divided by baseline successes. It is null when that denominator is zero |
| `check_regressions`, `policy_regressions` | Per-check deterioration and number of cases losing a previously passing protected check, including cases that already failed another check |
| `target_baseline_failures`, `target_repairs`, `gate_reasons` | Constituent case IDs for the targeted signal and the reasons for a gate failure |
| `baseline_wilson95`, `candidate_wilson95`, `regression_wilson95` | Approximate 95% Wilson score intervals for the three proportions, conditional on independent cases |
| Mean latency and `latency_delta_ms` | Wall-clock milliseconds spent inside the local runner. Machine load and timing resolution affect repeat measurements |
| `inference_cost_usd` | Zero for the simulator, which makes zero inference calls. Live-study cost fields distinguish unknown billing from estimates |

The comparator aligns rows by unique case ID and checks recorded revisions and group information. Reordering results preserves the comparison. Missing partners, repeated IDs, changed case revisions, or different check sets invalidate a paired result. Older anonymous positional summaries are available for descriptive analysis only.

The seeded refund-receipt change repairs one failing case while preserving one baseline success on each six-case development and test partition. The outcomes demonstrate the workflow on curated inputs. Wilson intervals describe sample-size uncertainty under a sampling assumption. Curated scenarios, related groups, and the fixed simulator limit conclusions about production success, latency and cost. Measuring production impact requires independent outcomes from the deployment workload.

## Other evaluation modes

`secondpass.evaluators` exposes exact final-answer, structured-output, tool-sequence and labeled-detector checks for historical traces. A custom Python callable passed to `labeled_report` can return `True`, `False`, or `None` to abstain. Historical evaluation reads recorded telemetry. [Evaluation functions](../secondpass/evaluators.py)

The optional operator command `python -m secondpass.study --help` describes model-backed studies over the bundled synthetic support cases. These send a request and simulated tool receipts to an explicitly configured chat endpoint. The endpoint produces the answer. The fictional shop owns tool state. Live reports record the provider study mode and can include repeated-trial variance. The default demo requires no model, network endpoint or downloads. [Model-backed study](../secondpass/study.py)
