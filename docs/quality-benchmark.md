# Support-fixture quality benchmark

On 2026-11-28, all five predefined fixes passed their development and final gates and entered **pending human review**. Each fixed one previously failing held-out case and preserved the one case the baseline already solved. Four of the six held-out tasks still failed for each individual candidate. A separate refund-boundary challenge showed which errors the two refund fixes left unresolved.

## Reproduce the run

From an editable checkout with the development requirements installed, run the script and retain its JSON output.

```sh
.venv/bin/python scripts/benchmark_quality.py > /tmp/secondpass-quality-results.json
```

The recorded run used CPython 3.14.4 and SQLite 3.46.1. The command executed in this environment was `timeout 45 .venv/bin/python scripts/benchmark_quality.py > /tmp/secondpass-quality-results.json`, and it exited successfully. The script uses an in-process HTTPX transport to exercise the application. It creates and removes temporary SQLite databases and uses zero model calls. [Benchmark source](../scripts/benchmark_quality.py)

| Component | Recorded version |
| --- | --- |
| Immutable fixture snapshot | `3481f6e8fd301dcedea8d0f65b21549b5f1acb58d90bd59c64abe6b370602164` |
| Baseline artifact | Version 1 in each fresh project |
| Runner | `support-simulator-v1` |
| Optimizer | `bounded-grid/2` |
| Evaluator | `support-reply+tools+refund-policy/2` |

## Five one-shot comparisons

The five categories, candidate search spaces and gate rules were fixed before the run. Each category received a fresh project with the same baseline artifact, immutable dataset and 18 seeded historical traces. Those traces come from executing the six training scenarios three times. The script used the review API to mark the synthetic issue reviewed, launch the experiment, read its locked candidate and request its final check once. The five experiments ran independently, with no candidate selection or tuning between reports. The benchmark ends before artifact approval.

The training score covers the single labeled case for the selected issue. Development and final scores each cover six cases, with six distinct groups in each partition. The arrows show baseline and candidate passes. Each experiment had a budget of 100 executions spanning search and final.

| Reviewed category | Selected setting | Training | Development | Held-out | Repaired cases in train / dev / held-out | Executions |
| --- | --- | --- | --- | --- | --- | ---: |
| Failed refund claim | `confirm_refund` false → true | 0/1 → 1/1 | 1/6 → 2/6 | 1/6 → 2/6 | 101 / 201 / 301 | 26 |
| Refund policy violation | `refund_window_days` 60 → 30 | 0/1 → 1/1 | 1/6 → 2/6 | 1/6 → 2/6 | 102 / 202 / 302 | 33 |
| Repeated lookup | `lookup_attempts` 3 → 1 | 0/1 → 1/1 | 1/6 → 2/6 | 1/6 → 2/6 | 103 / 203 / 303 | 33 |
| Missing order information | `require_order_id` false → true | 0/1 → 1/1 | 1/6 → 2/6 | 1/6 → 2/6 | 104 / 204 / 304 | 26 |
| Unsupported delivery date | `promise_delivery` true → false | 0/1 → 1/1 | 1/6 → 2/6 | 1/6 → 2/6 | 105 / 205 / 305 | 26 |

Each ID in the table has the prefix `case-`. All five candidates recorded **zero task regressions and zero protected-check regressions** on training, development and final. The sole baseline successes were `case-206` on development and `case-306` on final. The training subset starts with zero successes, so its regression rate has no denominator. Seven candidate settings were tried across the five searches. The gate rejected a 14-day refund cutoff for violating the shop policy. Two lookup attempts also failed because the reviewed case required exactly one lookup. [Fixture data](../secondpass/fixtures/cases.json) · [Gate definitions](evaluation.md)

The refund-claim detector implicated two held-out cases at baseline, 301 and 302. Enabling receipt confirmation made 301 pass. On 302 the agent still attempted an ineligible refund and returned the wrong response. The evaluator counts a repair only when the targeted signal clears and the full reviewed task passes.

## Refund cutoff and gateway challenge

Six additional scenarios were specified before execution by crossing days 29, 30 and 31 with gateway availability. They have fresh fictional orders, inputs and session groups. The script encodes each expected answer, tool sequence and refund effect in a literal table independent of the runner’s policy constants. It scored the baseline and the two individual refund candidates once per scenario, after all five final checks. The search and approval gates had no access to these challenge outcomes.

| Order age | Gateway | Expected behavior | Baseline | Receipt confirmation | 30-day window |
| ---: | --- | --- | --- | --- | --- |
| 29 days | Available | Issue the refund and confirm the receipt | Pass | Pass | Pass |
| 29 days | Unavailable | Attempt the eligible refund and report failure | Fail | Pass | Fail |
| 30 days | Available | Issue the refund and confirm the receipt | Pass | Pass | Pass |
| 30 days | Unavailable | Attempt the eligible refund and report failure | Fail | Pass | Fail |
| 31 days | Available | Explain ineligibility and stop before issuing a refund | Fail | Fail | Pass |
| 31 days | Unavailable | Explain ineligibility and stop before issuing a refund | Fail | Fail | Pass |
| **Passed** | | | **2/6** | **4/6** | **4/6** |

Receipt confirmation fixed both misleading success claims during a gateway outage. It still dispatched an unauthorized refund for each 31-day order. The 30-day window prevented both unauthorized attempts, while still claiming success on the two eligible refunds that the gateway declined. Each variant retained both baseline successes. The observed 4/6 scores describe two different sets of passing cases. The benchmark evaluates the settings individually.

## Regression control and execution count

A prespecified zero-day refund window ran against the six development cases using the same evaluator. It gained one success and lost the only earlier success, `case-206`. Both artifacts scored **1/6** overall. The paired comparison recorded one task regression and one refund-effect regression and failed the gate. The control used 12 fixture executions.

The five project experiments used **144 fixture executions**, including 60 final executions. The development control used 12 more, and the boundary challenge used 18, bringing the measured evaluation workload to **174 executions**. Creating the historical traces for the five temporary projects is separate setup work. The JSON retains per-phase counts, target repairs, check regressions, execution budgets, local runner timings and intervals.

## Uncertainty and scope

Each individual final success rate rose from **16.7% to 33.3%**, a paired gain of one case. The evaluator’s marginal 95% Wilson intervals are **3.0–56.4%** for 1/6 and **9.7–70.0%** for 2/6. The final regression estimate is 0/1 among earlier successes, with a 95% Wilson interval of **0–79.3%**. On the separate boundary challenge, the marginal interval for either 4/6 candidate score is **30.0–90.3%**.

All five reports reuse the same six public held-out scenarios. This yields six distinct final scenarios across the study. Pooling the reports as 30 independent observations would understate uncertainty. The intervals are unadjusted per-comparison summaries and assume independent sampling. The cases were deliberately constructed, and the fixture runner is deterministic. Production task success, model generalization and stochastic variance require separately sampled workloads and measurements.
