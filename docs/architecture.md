# Architecture

Second Pass runs on a single host. The API, console, SDK and optional command-line integrations share a versioned Python package. The secret-bearing model and repository clients run only in operator-invoked processes.

```mermaid
flowchart LR
 Agent -->|REST or OTLP HTTP| API
 API -->|one transaction| SQLite[(Project workspace)]
 Browser -->|review key| API
 API --> Detector[Evidence rules]
 Detector --> SQLite
 API --> Runner[Isolated fixture runner]
 Runner --> Scorer[Independent labels]
 Scorer --> SQLite
 SQLite --> Review[Human review]
 Review --> Patch[Configuration patch]
 SQLite -->|approved examples| Export[Training JSONL]
```

## Data and execution boundaries

| Boundary | Owner and contract |
| --- | --- |
| Instrumentation | `sdk.Recording` tracks typed actions and parent spans. `Client` submits completed traces over HTTP. `BufferedClient` bounds asynchronous delivery. |
| Ingestion | `schema` validates the complete native record. The OTLP adapters map wire formats to the same representation. `store` minimizes data, checks identities and persists evidence within a project-scoped transaction. |
| Failure intelligence | Each finding references stored evidence, detector version, trace, span and a triage weight or model estimate. Issues group compatible findings. Named reviewer keys attribute annotations and review actions to the authenticated reviewer. |
| Optimization | A project's workload selects a trusted local runner, typed policy and scorer. The commerce runner creates a shop for each case. The booking runner creates a room with independent availability, capacity and reservation state. Both use the same snapshot, search, budget and review code. |
| Final check | The locked candidate runs on the held-out partition with the same runner and scorer used in development. SQLite records consumption. Approved versions require a passing final check and a current baseline. |
| External work | A local study can call a configured model on synthetic fixtures. A separate judge CLI can send one explicitly selected redacted conversation to a configured model for an inferred judgment. The training CLI uses approved export rows. The optional repository CLI takes an approved change into an explicitly authorized repository for review. |

Transactions use composite project/resource keys for data relationships. A write starts with `BEGIN IMMEDIATE` so competing writers cannot both approve an obsolete baseline or consume a final partition. SQLite serializes writers on a host. Keep the workspace on a local filesystem and use one server worker. The scheduled evaluator uses the same fixture runner and database and may run in a separate process.

Migrations apply sequentially in a transaction under an exclusive write lock. A newer database or incomplete migration set stops startup. An OS user with access to the database can administer every project. Credential rotation and file access controls belong at that boundary. The project API resolves ownership from the bearer key on each request.

## Public interfaces

The running server publishes its HTTP schema at `/openapi.json`. Health is available at `/healthz`. The console serves from the same origin, renders trace data as text and keeps the active review credential in page memory.

| Interface | Scope and behavior |
| --- | --- |
| `POST /api/traces`, `POST /v1/traces` | Project ingest or review key. Native batches are all-or-nothing. Changed content using an existing trace or span ID is a conflict. |
| `GET /api/traces` | Review key. Supports content search, agent/session filters, inclusive received-time bounds, offset and limit. Detail includes nested spans, messages, findings and training status. |
| `/api/issues`, `/api/traces/{id}/annotations` | Evidence, hypothesis, issue curation and human annotation. |
| `/api/datasets`, `/api/experiments`, `/api/schedules` | Snapshot inventory, fixture experiments, review transitions, local patch download and development scheduling. |
| `/api/training`, `/api/model-registry` | Explicitly approve or revoke training examples through the trace resource, export conversational records, or register a model with provenance. |
| `/api/project`, `/api/conversations`, `/api/models`, `/api/overview` | Project settings, aggregates and version-grouped observations computed from stored records. |

## Extension points

- **Instrument another framework.** Wrap its public callbacks or execution boundary and send the documented native trace schema. Capture only approved fields. For compatible OTLP exporters use the existing HTTP receiver.
- **Add a detector.** Start with independent labeled positives, negatives and cases where judgment is impossible. Add evidence rules in `intelligence.py` and measure coverage, precision and recall on held-out groups. Treat an operator-supplied judge verdict as inferred.
- **Add an evaluator.** Trusted local Python code can use the callables in `evaluators.py`. An evaluator should consume frozen observations and return a versioned judgment or abstention. Record exact success conditions, budgets and repeat counts with the experiment.
- **Add an executable workload.** Follow the booking implementation. Supply an isolated runner, a validated policy, labeled cases and a scorer. Register its fixture agent, protected resource identity, candidate settings and reviewed artifact path. New project workload identifiers require a migration. Preserve older snapshots and make support the migration default for workspaces created by 0.1.0. The final evaluator uses the same runner as the development search on separate groups. [Workload selection](../secondpass/workloads.py) · [Room booking](../secondpass/booking.py)
- **Add a provider or training backend.** Use the operators' explicit destination and credential configuration. Write a transport-contract test against a local fixture before enabling remote execution. Consume reviewed export rows and record model revision, dataset hash, license, trainer settings and resource measurements.

The first architecture decision records why SQLite, a buildless console and a small search space were chosen. [ADR 1](adr/0001-local-workbench.md)

## Removing a project

A filesystem administrator can permanently remove one project with `secondpass delete-project PROJECT_ID --confirm PROJECT_ID`. This removes the workspace copy of its keys, traces, approvals, immutable datasets and experiments in one transaction. Stop operator-launched studies for that project first. Exports, backups, external provider records and repository changes have independent lifecycles.
