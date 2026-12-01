# 0.3 development audit

The review covered which evidence earns a task success, which code versions a reviewer can approve, and which data survives credential rotation, training consent and trace erasure. The deployment under review is a single-host SQLite workspace running the bundled commerce and room-booking workloads.

| Finding | Correction | Verification |
| --- | --- | --- |
| A live-model candidate could reach approval after its local simulator or scorer changed. The report identified the provider model without pinning the simulator. | Record the local fixture revision separately from the model and check both fixture and scorer revisions at approval. Older live reports missing that provenance require a fresh study for approval. | [Live-study tests](../tests/test_specialization.py) |
| A commerce task could pass with the expected answer and tool name even when the tool timed out or returned a contradictory receipt. | The version 3 commerce scorer checks typed receipt fields and status against the fixture state. Receipt integrity is a protected regression check. | [Scorer tests](../tests/test_evaluation_boundaries.py) |
| A running study could write erased evidence back from memory after a provider call. | Progress updates retain the evidence still present in SQLite, including at final reservation, completion and interruption. | [Concurrent erasure tests](../tests/test_specialization.py) |
| Two named reviewers with the same display name were indistinguishable on individual annotations. | Migration 011 records the authenticated actor on new named annotations. Historical rows retain their original labels and an unknown actor. | [Reviewer attribution tests](../tests/test_http.py) |
| Order protection missed identifiers in a reviewed correction or nested receipt. Resource matching also depended on the agent retaining its fixture name. | Recognize each workload by its agent or named tools. Check protected identifiers across recorded text and the reviewed target at consent, snapshot import and export. | [Training boundary tests](../tests/test_privacy.py) |
| A request authenticated before a shared credential rotation could still perform a write after rotation. | Revalidate the original credential in the transaction that performs the write. | [HTTP credential tests](../tests/test_http.py) |
| The source builder executed package initialization to read the release version. | Read the version as data from validated package source. | [Source release tests](../tests/test_source_release.py) |

## Verification

The integrated suite passed 195 tests, including Chromium and both framework SDKs. It skipped the optional CPU training test. All 14 specialization tests passed when run with the training dependencies installed, including the CPU adapter update.

Under the revised scorer, each of five commerce changes moved from 1/6 to 2/6 held-out successes. Each of three booking changes moved from 4/7 to 5/7. Every change preserved its workload’s baseline successes. Both deliberately harmful controls failed their gates. Each workload reuses its own small synthetic suite across candidates. [Commerce benchmark](../scripts/benchmark_quality.py) · [Booking benchmark](../scripts/benchmark_booking.py)

## Release decision

Keep the development designation. Both bundled workloads use separate held-out inputs, but development and final scoring still share code. A scoring defect can therefore survive both stages. The next release gate is an operator-owned workload with separately verified outcomes, an intentionally regressive candidate and a reversible patch. Production detector accuracy also needs independently labeled deployment data. A host administrator retains control over the SQLite audit history. [Evaluation methodology](evaluation.md) · [Deployment boundary](architecture.md)
