# Second Pass

**Better agents, every iteration.**

Second Pass is a self-hosted workbench for improving AI agents. It connects an observed failure to a testable change, records which previously successful tasks regressed, and gives a reviewer the evidence and patch.

Two local agents exercise the complete workflow. A commerce agent can claim a declined refund succeeded. A room-booking agent can confirm a failed reservation, overlook room capacity, or reserve a room when the user only asked about availability. Each has its own policy, isolated tools and labeled outcomes. Both run on one machine without a model key.

## Run the demo

From the repository root, with Python 3.14:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -c requirements.lock -e .
secondpass demo
```

Open **http://127.0.0.1:8040** and paste the printed **review** key into the console. Save the **ingest** key separately for your agent. Each invocation of `demo` creates a new isolated project. To reopen existing projects, run `secondpass serve` and connect with an existing review key. The database defaults to `.secondpass/workspace.sqlite3`.

1. In **Failures**, open **failed refund claim**. Follow a trace link and expand **issue_refund** in the waterfall. The tool receipt and the assistant's final message disagree.
2. Return to the issue. Choose **Mark reviewed**, then **Launch experiment**. The runner changes the support configuration and executes both configurations against labeled development examples.
3. In the candidate review, inspect the diff, baseline successes, candidate successes and regressions. **Run final check** consumes the held-out partition for this snapshot. **Approve version** records the accepted artifact. Use **Download patch** to take the change to your repository.
4. On trace **case-101-run1**, inspect the refund result and enter the reviewed correction `The refund could not be issued.` under training eligibility. Provide the data-use license, confirm authorization and approve the example. **Training → Export approved examples** produces conversational JSONL with provenance.

The seed executes six training scenarios three times, creating 18 simulated traces. The snapshot has 18 labeled inputs across training, development and held-out partitions. The console calculates every count from the project database. Experiment latency in this mode measures the local fixture runner.

### Try the room-booking workload

Run `secondpass demo --workload booking` instead, or run `secondpass demo --workload booking --seed-only` while an existing server is running. Connect with the booking project's review key. In **Failures**, open **failed booking claim** and inspect the reservation receipt. Mark the issue reviewed, launch the experiment and run its final check. An approved booking patch applies to `examples/room-booking/agent.json`. The evaluator checks the room, the requested action and the effect on the reservation as well as the agent's reply. [Booking example](examples/room-booking/) · [Booking benchmark](docs/booking-benchmark.md)

![Second Pass Overview showing detected failure patterns from the local support simulation](docs/console.png)

## Instrument your agent

Create an empty project with `secondpass init --name "Order support"`. Start the server with `secondpass serve`. Set `SECONDPASS_INGEST_KEY` in the agent process. The client module uses Python's standard library.

```python
import os
from secondpass.sdk import Client, Recording

client = Client("http://127.0.0.1:8040", os.environ["SECONDPASS_INGEST_KEY"])
turn = Recording("catalog-agent", "support-session", version="v1")
with turn.span("inventory_lookup", "tool", inputs={"sku": "sample"}) as tool:
    tool["output"] = {"available": True}

client.send(turn.finish(
    intent="inventory",
    messages=[
        {"role": "user", "content": "Is the sample available?"},
        {"role": "assistant", "content": "Yes, it is in stock."},
    ],
))
```

`Client.send(*traces)` acknowledges atomic batches of up to 64 traces. For a latency-sensitive agent, submit each completed turn to a long-lived `BufferedClient`. Check its submission result and sent, failed and dropped counters. Each trace can carry model and prompt versions, a reported business outcome, user feedback, token usage and a recorded or estimated cost.

For an explicit model judgment on a stored trace, the operator can select the trace, rubric and destination using the judge CLI. It sends redacted user and assistant messages and requires quoted evidence for a finding. [Judge configuration and data boundary](docs/judging.md)

The native API accepts `POST /api/traces`. Existing OpenTelemetry exporters can send uncompressed OTLP/HTTP protobuf or JSON to `/v1/traces` with the project's bearer credential. The receiver reconciles spans arriving in separate batches. Runnable examples cover the Python SDK, the official OTLP exporter and framework integrations. [Python example](examples/custom_agent.py) · [OTLP example](examples/opentelemetry_agent.py) · [Framework examples](examples/frameworks/README.md)

## Evaluate and apply a change

The support runner reads `examples/customer-support/agent.json`. The optimizer evaluates a bounded set of workflow settings selected from the reviewed failure category. A fresh in-memory shop serves each case. The evaluator checks the reply, tool sequence and refund behavior. The experiment stores individual case results, budget, artifact versions, dataset hash, provenance and a unified diff. Review a downloaded patch in the checkout containing its baseline:

```sh
git apply --check agent.patch
git apply agent.patch
python examples/customer-support/run.py
```

The final command executes synthetic support turns through the public SDK with the configuration on disk. To replay a specific approved version, export it with `secondpass artifact PROJECT_ID --version 2 > approved-v2.json` and run `python examples/customer-support/run.py --config approved-v2.json --version v2`. The Models screen groups outcomes by agent, model and prompt version. Review the new traces in the same project. Reverse an applied working-tree patch with `git apply -R --check agent.patch` followed by `git apply -R agent.patch`. Use `git revert` to undo a committed change. An approved artifact version in the workbench is a review record. Deployment to a production agent is an operator action.

For an operator-configured model, `python examples/customer-support/run.py --live` sends one synthetic request and its sandbox receipts to `MODEL_BASE_URL`. The live study command also supports prompt-example selection and model comparison with a call budget. Run a live study in a fresh seeded project if its fixture snapshot has already received a final check. [Evaluation methodology](docs/evaluation.md) · [Models and training](docs/specialization.md)

## Datasets and training

Import a reviewed dataset with `secondpass dataset PROJECT_ID path/to/cases.json`. Each input has a group, partition, workload-specific fixture state, intent and expected behavior. The project selects its schema and runner when created. Snapshot identities are content hashes. Training permissions are per trace and distinct from approving a candidate version. Failed traces require a reviewed target. [Commerce corpus](secondpass/fixtures/cases.json) · [Booking corpus](secondpass/fixtures/booking-cases.json)

Save the JSONL export, then prepare a LoRA job with a local chat model:

```sh
python -m secondpass.training training.jsonl /path/to/local/model
```

The preparation command validates inputs and prints the configuration. Running a trainer requires its separate dependencies and an explicit execution flag. The server never initiates training. [Labeled fixture corpus](secondpass/fixtures/cases.json) · [Specialization guide](docs/specialization.md)

## Architecture and operations

One FastAPI process serves the API and buildless browser console. SQLite WAL holds project data and experiment state. Numbered SQL migrations run at startup. The same Python modules implement instrumentation normalization, failure rules, fixture execution and scoring across the API, demo and tests. For recurring development evaluations, launch the optional worker with `python -m secondpass.jobs`. The worker reads schedules from the same database. [Architecture](docs/architecture.md) · [Integrations](docs/integrations.md)

For Docker Compose:

```sh
docker compose up --build -d
docker compose exec workbench secondpass demo --seed-only
```

Connect with the printed review key. The container serves on host loopback and persists the database on a named volume. [Deployment and release operations](docs/release.md)

| Setting | Purpose |
| --- | --- |
| `SECONDPASS_DB` or CLI `--db PATH` before the subcommand | Workspace database. Share the path with the optional worker. |
| `secondpass serve --host HOST --port PORT` | Local listener. Defaults to 127.0.0.1 and 8040. |
| `SECONDPASS_PORT` | Compose host port. |
| `SECONDPASS_URL`, `SECONDPASS_INGEST_KEY` | Destination and scoped bearer key for example agents. |
| `MODEL_BASE_URL`, `MODEL_ID`, `MODEL_API_KEY` | Explicit chat-completions provider for the optional live CLI. Use a base URL including the provider's API prefix. |
| Project **Settings** | Name, retention, PII redaction, enabled detectors and optional latency/cost thresholds. |

The operator can list projects, rotate either key scope and prune expired traces from the CLI. Serve a shared installation behind TLS and restrict access to its volume and backups. Redaction is best effort. Record the minimum content your workload requires. See the security guide for retained artifacts and data sent across boundaries. [Security and privacy](SECURITY.md)

## Development and release scope

Use Python 3.12 or later for the pinned development and browser tools.

```sh
python -m pip install -r requirements-dev.txt -e .
python -m playwright install chromium
python -m pytest -q
```

Linux browser tests require the Chromium system libraries. The functional suite uses temporary SQLite databases and local HTTP services. The OpenTelemetry exporter and Chromium exercise the ordinary ingestion and review paths. [Contribution guide](CONTRIBUTING.md) · [0.3 development audit](docs/audit-0.3.md)

This release supports a single-host deployment and two executable workloads. Other agents can send traces, contribute evidence and export approved examples. Automatic experiments for an additional workload require a trusted local runner, typed policy, scorer and independent expectations. Production uplift, serving cost and multilingual detector accuracy still require measurement on deployment data. [Architecture and extension points](docs/architecture.md) · [Research](docs/research.md) · [Failure intelligence](docs/intelligence.md)

## Benchmarks

**Same Symptom, Different Fix** measures whether an improvement system can select a repair, request missing transaction evidence, or leave a healthy agent unchanged. Run `python scripts/benchmark_matched.py` to measure the native Second Pass adapter on refunds, room bookings and warehouse reservations. An external pack or participant can use the same protocol without changing the workbench. [Measured results and adapter contract](docs/matched-benchmark.md)

The service benchmark measures acknowledged HTTP ingestion and checks the persisted SQLite records. The two quality benchmarks report paired task successes, remaining failures and policy regressions. The booking benchmark also scores a separately authored policy challenge. [Service benchmark](docs/benchmark.md) · [Commerce benchmark](docs/quality-benchmark.md) · [Room-booking benchmark](docs/booking-benchmark.md)

Apache License 2.0. [License](LICENSE)
