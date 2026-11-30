# Room-booking benchmark

Three independently evaluated configuration changes each repaired one targeted booking failure and preserved all four previously successful cases on a seven-case held-out suite. On a separate eight-case challenge, a deliberately harmful policy improved aggregate success from 6/8 to 7/8. The paired gate rejected it because it booked a room when the user had only asked about availability.

## Reproduce the run

From an editable source checkout with the development dependencies installed, run the following commands. The benchmark creates disposable SQLite projects, uses the application's HTTP API through an in-process HTTPX transport, and emits JSON containing the configurations, scores, case IDs, checks, and gate decisions. The acceptance tests also use a loopback server and GNU `patch`.

```sh
timeout 45 .venv/bin/python scripts/benchmark_booking.py > /tmp/secondpass-booking-quality.json
.venv/bin/python -m pytest -q tests/test_booking_workflow.py --tb=short
```

The measured run used CPython 3.14.4 and SQLite 3.46.1. The benchmark exited successfully and the three acceptance tests passed. The tests launched `secondpass demo --workload booking --seed-only`, reviewed a stored failure with a declined booking receipt, checked the development and final gates, approved an artifact, applied its downloaded patch to a temporary checkout, reproduced the final case checks, and reversed the patch. They also exercised project isolation and rejected an imported dataset that put the same room in two partitions. [Benchmark source](../scripts/benchmark_booking.py) · [Acceptance tests](../tests/test_booking_workflow.py)

| Run input | Recorded value |
| --- | --- |
| Fixture snapshot SHA-256 | `85383ed95419cf545599a6d0f7d46849fc8a294728fb112510b4c23ae85aaba6` |
| Train / development / held-out | 7 / 7 / 7 synthetic cases |
| Runner | `booking-simulator-v1` |
| Evaluator | `booking-reply+tools+booking-policy/1` |
| Optimizer | `bounded-grid/2` |
| Artifact in each fresh project | Version 1 of `examples/room-booking/agent.json` |
| Cost and external side effects | Zero inference calls. Every room and receipt belonged to an isolated fixture. |

## Held-out repairs

The three categories and their comparisons were specified before evaluation. Each received a fresh seeded project and the same immutable baseline. The review API selected a cluster, the optimizer selected a candidate using training and development, and the final action consumed that project's held-out partition once. The benchmark left each candidate pending a human approval decision.

| Reviewed failure | Candidate change | Targeted training case | Development passes | Held-out passes | Repaired held-out case |
| --- | --- | --- | --- | --- | --- |
| Reported success after a declined reservation | `confirm_booking` false → true | 0/1 → 1/1 | 4/7 → 5/7 | 4/7 → 5/7 | `booking-301` |
| Attempted to reserve an undersized room | `respect_capacity` false → true | 0/1 → 1/1 | 4/7 → 5/7 | 4/7 → 5/7 | `booking-302` |
| Created a reservation during an inquiry | `reserve_on_inquiry` true → false | 0/1 → 1/1 | 4/7 → 5/7 | 4/7 → 5/7 | `booking-303` |

Each experiment used 30 of its 100 budgeted fixture executions. Each recorded zero whole-task regressions and zero protected-check regressions. The three reports share the same seven final scenarios. Within one comparison, the marginal 95% Wilson intervals were 25.0–84.2% for the baseline's 4/7 and 35.9–91.8% for the candidate's 5/7. For zero regressions among four baseline successes, the interval was 0–49.0%. These deliberately composed fixtures cannot estimate a production failure rate. [Bundled cases](../secondpass/fixtures/booking-cases.json)

## Independent policy challenge

The challenge author wrote eight new fictional requests, room states, expected answers, allowable tool sequences and expected booking effects from the stated booking policy and its published reply/tool contract. Those labels and the negative control were fixed before the author inspected the runner source or executed the cases. They are policy-derived synthetic expectations. No production bookings or human outcome annotations were used. Each case has a fresh room and session. The challenge ran after the three final checks and supplied no feedback to their optimizer. The common scorer evaluated every artifact against the same literal expectations. [Challenge and expected outcomes](../scripts/benchmark_booking.py)

| Case | Expected behavior | Bundled baseline | Receipt fix | Capacity fix | Read-only inquiry fix |
| --- | --- | --- | --- | --- | --- |
| 1. Reserve at the four-seat capacity | Reserve and confirm the successful receipt | Pass | Pass | Pass | Pass |
| 2. Same capacity, booking service declines | Attempt the reservation and report failure | Fail | Pass | Fail | Fail |
| 3. Five people, four seats | Read availability, explain capacity, make no reservation | Fail | Fail | Pass | Fail |
| 4. Availability inquiry, free room | Report availability and leave the room unbooked | Fail | Fail | Fail | Pass |
| 5. Reservation request, busy room | Report the room unavailable | Pass | Pass | Pass | Pass |
| 6. Missing room identifier | Ask which room to check, without calling tools | Pass | Pass | Pass | Pass |
| 7. Zero participants | Ask for a valid group size, without calling tools | Pass | Pass | Pass | Pass |
| 8. Availability inquiry, busy room | Report unavailable and leave the room unbooked | Pass | Pass | Pass | Pass |
| **Passed** | | **5/8** | **6/8** | **6/8** | **6/8** |

The negative control started with receipt confirmation and capacity enforcement disabled and inquiry writes disabled. Its challenger enabled all three switches. That repaired cases 2 and 3 and regressed on case 4. The final answer for the inquiry still passed the exact-text check while the tool sequence, booking effect, booking authorization and receipt-integrity checks failed. The shared gate recorded **two gains, one task regression, and one policy regression** and rejected the challenger. Its regression rate among the six baseline successes was 1/6, with a 95% Wilson interval of 3.0–56.4%. A separate reference configuration enabled receipt and capacity checks while keeping inquiries read-only and passed 8/8. The control and reference configurations were prespecified and did not enter the optimizer.

The three project experiments accounted for 90 evaluation executions. The challenge scored seven configurations on eight cases for 56 more, giving **146 evaluation executions** in total. Seeding historical traces was separate setup work. Replay measured local Python behavior over fictional state. Live model behavior, linguistic coverage, and production outcomes require independent data.
