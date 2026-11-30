# Failure intelligence

In the console, open **Failures**, select an issue and follow a trace link to inspect the conversation and implicated span. Each finding records an evaluator version, detection method, evidence and timestamp. Rules assign a policy weight for triage and leave confidence unset. Model estimates are reported separately and reflect the model's own assessment. Reviewers can annotate a trace and mark, dismiss or reopen an issue. A reported outcome identifies the source that supplied it. A detector or model verdict is an inference.

## Detection and abstention

The offline rules check recorded outcomes, negative feedback, repeated requests and tool arguments, retrieval results, handoffs, refusal language and configured latency or cost ceilings. Commerce-specific rules inspect missing order identifiers, eligibility decisions, refund receipts and delivery promises. A refund claim requires a final affirmative assistant statement and a failure from every matching refund attempt. A successful or ambiguous retry prevents that finding. The underlying tool error can still appear. On a trace involving multiple orders, the detector uses the order named in the response or latest user request and abstains on ambiguous references.

Changing detector settings affects new or revised traces and future detector reports. Existing findings stay in the review queue. Submitting an identical native trace again is idempotent and preserves its original findings.

An eligibility violation requires a completed negative check for the same identifiable order. A more recent eligibility result supersedes an earlier one. Overlapping calls, uncertain receipts and missing identifiers can leave the evidence inconclusive. The documented commerce phrases and receipt fields live in `secondpass/intelligence.py`. Other domains can supply explicit outcomes, human annotations or their own recorded-trace evaluators.

`secondpass.evaluators.detector_assessment(trace, settings)` returns the shared findings and a three-way decision. A finding gives a positive decision. A scored negative requires an enabled check and an observable outcome, feedback, budget measurement, or completed user turn with a successful tool receipt. Other empty results abstain. This decision describes whether the suite found a signal on the recorded evidence. Establishing task success requires an independent expectation or business outcome.

## Grouping and review

Automatic grouping uses the agent, declared intent, failure category and implicated tool. Unscoped findings with unknown intent and no tool stay trace-specific. Model judgments also include the rubric digest and version in their grouping key. The local rules require no embedding service.

| Review operation | Behavior |
| --- | --- |
| `POST /api/issues/{issue}/merge` with `{"target":"other-issue","reason":"Same cancellation workflow"}` | Move all evidence to the target and route future matching findings there. The two issues must share the agent, category and tool. Model judgments also require the same rubric. Overlapping trace evidence blocks the merge. |
| `POST /api/issues/{issue}/split` with `{"traces":["trace-id"],"reason":"Different recovery behavior"}` | Create a new issue with the selected members. Select up to 256 distinct traces and leave at least one finding in the original. A per-trace assignment preserves the split when new telemetry triggers another detection run. |

Both operations require the project's review credential and return the destination in `id`. The changed active groups return to open status for review. A merged source link retains its ID and shows its destination. Existing experiments retain their original issue reference and their recorded evaluation. Each operation writes its member count, source, destination and redacted reason in the same database transaction.

## Reading the evidence

Issue frequency counts distinct member traces. Recurrence starts at two traces. The issue also reports distinct sessions, known users, agent/model/prompt versions and task outcomes. Its UTC daily history uses the trace's receipt time. The priority score multiplies severity and mean policy weight by the sum of frequency, known affected users and reported failures. Model-judged findings use a fixed triage weight of 0.7. Historical rule findings keep their original weight, which older reports stored under `confidence`. Monetary impact and calibrated probabilities require separate data.

The detail view returns up to 100 recent findings. Frequency, versions and outcome counts use all retained members. Each hypothesis includes its supporting trace references, available counterevidence, affected versions and a verification experiment. Reported successful outcomes can move a recovery explanation to the top. Missing outcome receipts support an instrumentation hypothesis. Each supporting or contradictory evidence list contains up to five examples.

Interventions use an ordinal policy. Each option's score is three times its expected-quality rating plus an available-data rating, minus effort, regression risk, uncertainty, added cost and added latency ratings. Recurrence across distinct sessions supports testing a configuration change. Low policy weights, sparse observations or contradictory outcomes favor human review. Missing outcomes can favor additional instrumentation. The factors are policy judgments. A controlled experiment measures the effects of a proposed change. The included runner can execute the supported fixture workflow changes.

## Measuring detector performance

`GET /api/datasets/{dataset}/detectors` executes the project's original support artifact with its current detector settings on that snapshot's training and development fixtures. The independent scorer compares the final answer, tool sequence and refund effect to reviewed expectations. The held-out partition stays available for the locked candidate's final check.

The overall confusion matrix compares any detector finding with any failed task expectation. Coverage counts scored cases divided by all eligible cases. Precision uses scored positive detections. `recall_on_scored` excludes abstentions, while `recall_all_positives` includes abstained positive labels in its denominator. A missing denominator yields JSON `null`. Category rows measure how often each named fixture failure was detected. Several genuine signals can coexist on a trace, so a single primary category label supports category coverage only. The `unlabeled` count covers missing or unrecognized primary category labels. Structured expectations still contribute to the overall task-level measurement.

The fixture report describes a deterministic simulation. To measure a production detector, supply independently labeled traces to `labeled_report(traces, evaluator)`. The Python evaluator returns `True` for a detection, `False` for a scored negative and `None` for abstention. Exact-answer, structured-output and tool-sequence checks are available in the same module.
