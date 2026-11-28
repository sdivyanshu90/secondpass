# Trace a shipment lookup from two agent frameworks

These examples send completed LangGraph and OpenAI Agents SDK runs to a local SecondPass project. Both call the reference application's fictional shipment tool. Its manifest contains order `SP-100`. Requesting `SP-404` produces an error receipt and an assistant reply explaining that the order could not be found. The trace explorer shows the receipt and the implicated span.

## Run the examples

From the repository root, install the optional client dependencies in a separate environment. The lock captures the Linux x86-64, CPython 3.14.4 environment used for verification. The server uses its own dependencies from the [project quick start](../../README.md).

```bash
python3.14 -m venv /tmp/secondpass-frameworks
/tmp/secondpass-frameworks/bin/python -m pip install -r examples/frameworks/requirements.txt
```

Dependency installation can also use a prepopulated wheelhouse with pip's `--no-index --find-links` options. Running the examples requires only the installed packages and the local SecondPass service.

Create a project and start the service in one terminal. Save the `ingest` and `review` keys printed by `init`. An existing project and its keys also work.

```bash
.venv/bin/python -m secondpass --db .secondpass/frameworks.sqlite3 init --name "Framework examples"
.venv/bin/python -m secondpass --db .secondpass/frameworks.sqlite3 serve
```

In a second Bash terminal at the repository root, enter the ingest key at the hidden prompt and run the examples.

```bash
read -rs -p 'Project ingest key ' SECONDPASS_INGEST_KEY
printf '\n'
export SECONDPASS_INGEST_KEY
export SECONDPASS_URL=http://127.0.0.1:8040
export SECONDPASS_FRAMEWORK_PYTHON=/tmp/secondpass-frameworks/bin/python
"$SECONDPASS_FRAMEWORK_PYTHON" -m examples.frameworks.langgraph_agent --order SP-100
"$SECONDPASS_FRAMEWORK_PYTHON" -m examples.frameworks.openai_agents --order SP-404
```

Each command prints the agent name, submitted trace ID, assistant reply and ingestion acknowledgement. A new run yields `"accepted": 1`. Connect to the console with the review key, open **Traces** and search for `langgraph-shipment` or `agents-sdk-shipment`. Either command accepts either order.

## What the spans record

| Runtime | Evidence visible in SecondPass |
| --- | --- |
| LangGraph 1.2.24 | A compiled `StateGraph` invokes a LangChain tool inside its `check_shipment` node. The in-memory run collector supplies the graph → node → tool IDs, timestamps, tool arguments and returned receipt. A scoped `tracing_context(enabled=False)` disables LangSmith export during execution. [Run collector](https://reference.langchain.com/python/langchain-core/tracers/run_collector/RunCollectorCallbackHandler) · [Tracing context](https://docs.langchain.com/langsmith/trace-without-env-vars) |
| OpenAI Agents SDK 0.26.0 | `Runner.run_sync` executes an agent using the SDK's `ScriptedModel`. The first model turn requests a function call. The second reads the actual function result and constructs the reply. The local processor captures one agent span, two generation spans and one function span. [Testing](https://openai.github.io/openai-agents-python/testing/) · [Tracing](https://openai.github.io/openai-agents-python/tracing/) |

The Agents SDK example replaces the process-wide trace processors with a single in-memory exporter before the run. Run it as the standalone module shown above. In a shared agent process the replacement would affect every agent. Each example sends only the conversation, span names, IDs, parent relationships, statuses, timing and selected shipment fields through `secondpass.sdk.Client.send`.

The service marks the runs as `simulated`. Timing measures local framework execution. Cost, token use and verified business outcomes have no observations in these fixtures. Live inference, streaming, handoffs and runs interrupted before completion require separate validation.

## Optional CI check

With the framework environment installed, run the integration test with the server's development interpreter. The test creates a fresh SQLite project, starts the service on an ephemeral loopback port, launches each example as a separate process and retrieves the saved traces with the review key.

```bash
SECONDPASS_FRAMEWORK_PYTHON=/tmp/secondpass-frameworks/bin/python \
  .venv/bin/python -m pytest -q tests/test_frameworks.py
```

The test verifies both orders on both frameworks, including parent IDs, receipt-derived replies and the detector's link to the unknown-order tool span. Each process runs with dummy provider credentials and LangSmith tracing enabled in its environment. A Python socket audit hook permits only the test service's host and port and records the connection. Each example made one connection to that service. Leaving `SECONDPASS_FRAMEWORK_PYTHON` unset explicitly skips these four cases in the core test environment.

### Verification record

On November 28, 2026, the installed optional environment was located at `/tmp/secondpass-framework-verification`. Both interpreters ran CPython 3.14.4 on Linux x86-64.

| Command from the repository root | Observed result |
| --- | --- |
| `SECONDPASS_FRAMEWORK_PYTHON=/tmp/secondpass-framework-verification/bin/python .venv/bin/python -m pytest -q tests/test_frameworks.py --tb=short` | 4 passed in 7.37s against the local HTTP service. The restricted runner required loopback socket permission. |
| `.venv/bin/python -m pytest -q -rs tests/test_frameworks.py` | 4 skipped in 0.01s with the optional interpreter unset. |
| `/tmp/secondpass-framework-verification/bin/python -m pip --disable-pip-version-check --no-cache-dir check` | No broken requirements found. |
| `/tmp/secondpass-framework-verification/bin/python -m pip --no-cache-dir install --no-index --dry-run -r examples/frameworks/requirements.txt` | All 59 pinned packages were present. The dry run checked the populated environment. A fresh installation from a wheelhouse requires separate verification. |
