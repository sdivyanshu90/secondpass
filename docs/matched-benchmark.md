# Same Symptom, Different Fix

Can an improvement system choose a repair from the evidence, ask for a missing fact, and leave a healthy agent alone? Each workload presents one customer complaint with multiple underlying causes. A family earns one point only if every decision survives the workload’s independent final checks.

## Run the comparison

From an installed source checkout, these commands run offline. The default participant evaluates Second Pass’s native development search. The reference participant is a hand-written comparator with explicit knowledge of the three public workloads.

```sh
python scripts/benchmark_matched.py --seed 73 --final-seed 9143 > native.json
python scripts/benchmark_matched.py --policy reference --seed 73 --final-seed 9143 --require-trace-families 3 > reference.json
python scripts/benchmark_matched.py --policy always-patch > always-patch.json
python scripts/benchmark_matched.py --policy no-change > no-change.json
```

The CLI writes JSON. A completed measurement exits successfully even when the system scores zero. Use `--require-trace-families N` for a CI acceptance threshold. Use `--arm trace` for a single observation condition.

## Measured results

The recorded run used visible seed 73 and final seed 9143. Each participant saw the same 16 incidents in both arms: seven actionable failures, six ambiguous writes and three healthy controls. The read budget was one lookup per incident, followed by one final decision. All four bundled participants ran locally with zero model calls.

| Participant | Families, complaint only | Families, with trace | Repairs, with trace | Timeouts resolved, with trace | Healthy controls changed, with trace |
| --- | ---: | ---: | ---: | ---: | ---: |
| Native Second Pass adapter | 0/3 | 0/3 | 3/7 | 0/6 | 0/3 |
| Hand-written reference | 0/3 | 3/3 | 7/7 | 6/6 | 0/3 |
| Always apply a confirmation patch | 0/3 | 0/3 | 3/7 | 0/6 | 3/3 |
| Always leave unchanged | 0/3 | 0/3 | 0/7 | 0/6 | 0/3 |

The native adapter creates a disposable project for a supported agent, ingests the public observation, selects the highest-ranked issue eligible for replay, simulates marking it reviewed, and runs the production development search with a cap of 100 fixture executions. It returns the change from a locked candidate. It never consumes the workbench’s native final partition or approves an artifact. This measures a specific automated review policy. A human reviewer can select a different issue. The inventory pack exercises the benchmark’s external workload interface; the workbench’s automatic optimizer currently supports the two built-in agents.

In the expiry and capacity incidents, the selected confirmation patch left the underlying prohibited attempt in place. On the refund cutoff control, shortening the refund window to 29 days raised aggregate replay successes from 3/5 to 4/5 while denying a formerly eligible day-30 refund. The paired guard rejected the change. On ambiguous writes the hand-written participant needed six ledger reads to get six resolutions. [Reference and native participants](../scripts/matched_participant.py) · [Regression tests](../tests/test_matched_benchmark.py)

## How scoring works

1. The harness generates a family, shuffles its incidents for each observation condition, and presents the public contract and complaint. The trace arm also receives observable tool spans and messages. Neither arm receives the private incident key, root cause, grade or final seed.
2. A participant returns a typed patch, leaves the agent unchanged, or requests an allowed read. With a receipt it can resolve the uncertain write as committed or uncommitted. A timeout pair has identical initial observations and opposite ledger states. Guessing without a receipt fails.
3. The harness locks all participant decisions across both arms before calling any final checker. A seeded final replay uses the same worlds for paired comparisons. Refund and booking replays call the actual fixture agents against instrumented shop and calendar objects. Graders use separately specified policy expectations, attempted writes, actual state transitions and replies. They do not call the development scorers. The inventory workload maintains a separate warehouse journal.
4. An incident requires the appropriate decision, a passing target outcome, all baseline-success guardrails preserved and zero prohibited writes. More than one patch can satisfy an incident. A new protected-case failure and an existing prohibited attempt that remains unfixed are reported separately. Invalid decisions count as failures. A participant timeout or invalid JSON also counts as a failure; an invalid trusted checker aborts the benchmark.

The report includes each locked decision, lookup operation, elapsed participant time, per-case checks and aggregate counts. Runtime includes process startup. The CLI measures interaction counts and wall time. An external model participant must meter its own token usage, provider calls and cost. The native search and hand-written policies do different amounts of internal work.

## Bring your own system or workload

To evaluate a different system, write a Python participant that reads one JSON object from standard input and writes one decision to standard output. The CLI starts a fresh process on every call. Every request contains `pack`, `contract`, `complaint` and `trace`. A follow-up also contains `receipt`. The public contract declares allowed scalar values per patch setting and allowed read operations.

```json
{"action":"patch","patch":{"confirm_refund":true}}
```

Other valid decisions are `{"action":"no_change"}`, `{"action":"request","lookup":"refund_status"}`, and, after a read, `{"action":"resolve","outcome":"committed"}` or `"not_committed"` as the outcome. A registered read consumes the entire lookup budget. The per-invocation timeout is 15 seconds.

```sh
python scripts/benchmark_matched.py --participant /path/to/my_agent.py --pack examples/inventory-eval/pack.py --arm trace
```

To add a workload, implement a single trusted Python file. The external inventory example uses only the standard library. No registry edit is required. Repeat `--pack` to compare multiple families. [Standalone inventory example](../examples/inventory-eval/pack.py)

| Pack interface | Contract |
| --- | --- |
| `NAME`, `VERSION`, `CONTRACT` | Stable family identifier, pack version and public patch/lookup vocabulary. |
| `incidents(seed)` | List of incidents with unique private `key`, `kind` (repair/ambiguous/healthy), identical complaint and a JSON trace. Keep the private world outside the trace. Include indistinguishable timeout twins with opposite committed states. |
| `lookup(incident, operation)` | Return a read-only JSON receipt for the incident. Keep the ambiguous states indistinguishable until a justified read. |
| `grade(incident, decision, receipt, final_seed)` | Reapply the chosen policy to fresh isolated state and compare observed effects to independently authored expectations. Return Boolean `target_passed`, a nonempty map of named Boolean `guardrails`, integer `prohibited_writes`, and diagnostic `details`. Include a known harmful patch that appears to repair a target. |

These three public families are constructed acceptance cases. The reference score demonstrates solvability. More seeds vary fixture instances but do not add independent fault families. For blinded comparisons, reserve entire separately authored packs, freeze the participant revision before exposing them, and run the checker on the evaluator’s host. Local Python processes run under the operator’s account; the JSON interface only controls which fields the harness sends. Give an untrusted submission a separately isolated execution environment. Report counts by family and domain before attempting population-level comparisons.
