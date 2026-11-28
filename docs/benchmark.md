# Local HTTP ingestion benchmark

On the shared WSL2 host on November 28, 2026, one SDK client ingested **108.5 traces per second** in single-trace requests and **986.5 traces per second** in batches of 16. With four clients sending batches of 16, the measured rate was **1,046.1 traces per second** and p95 request latency was **118.454 ms**. All 1,768 submitted trace IDs were present after the server exited.

## Run it locally

From an installed source checkout, run the following command. The directory argument selects the filesystem for a temporary database. The script starts its own single-worker service on an ephemeral loopback port, creates synthetic projects, prints JSON, and removes the temporary workspace. It has a 90-second workload deadline.

```sh
.venv/bin/python scripts/benchmark_workbench.py --storage-dir .
```

The benchmark uses the synchronous Python SDK, FastAPI routes, normal authentication, redaction, detectors, clustering, and SQLite transactions. It cycles through six training-partition support fixtures, generates a fresh trace ID and session for each simulated turn, and records the outcome computed by the reference scorer. Each trace includes the conversation, agent span and tool receipts. Input generation occurs before timing. [Benchmark script](../scripts/benchmark_workbench.py)

## Measured results

Each combination used its own project in the same database. Four warm-up requests preceded 48 measured POSTs. Concurrent clients started together and each awaited its own responses. The latency columns measure an entire request, including SDK serialization, loopback transport, server processing and response decoding. The rate divides confirmed traces by the wall time from the first client starting to the last client completing. Percentiles use nearest rank.

| Traces per request | Clients | Measured traces | Mean request bytes | Wall time (s) | Traces/s | Request p50 (ms) | Request p95 (ms) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 48 | 1,134 | 0.4424 | 108.5 | 8.848 | 11.173 |
| 1 | 4 | 48 | 1,133 | 0.3372 | 142.3 | 9.706 | 65.435 |
| 16 | 1 | 768 | 18,101 | 0.7785 | 986.5 | 16.196 | 17.725 |
| 16 | 4 | 768 | 18,101 | 0.7341 | 1,046.1 | 14.075 | 118.454 |

The workload inserted **1,632 measured traces and 136 warm-up traces**. It resent every original batch and checked every response for zero accepted traces and the exact duplicate count. After server shutdown, a fresh SQLite connection verified each project's complete trace ID set, all 4,136 findings by count, and an `ok` result from `PRAGMA quick_check`.

The read sample used the project containing 832 traces and 1,944 findings. It warmed each route once and timed 20 serial authenticated requests per route. Individual trace reads used 20 distinct IDs. The issue-list requests each computed the project's list of recurring issues.

| HTTP read | p50 (ms) | p95 (ms) |
| --- | ---: | ---: |
| Trace with spans and findings | 2.710 | 3.634 |
| Issue list | 14.559 | 16.474 |

## Measurement conditions

The disk-backed run completed in **4.625 seconds**. The service peaked at **64,308 KiB RSS** and the database occupied **6,045,696 bytes** after shutdown. The host exposed six logical CPUs under Linux `6.18.58.1-microsoft-standard-WSL2` on x86-64. The database used ext4 and SQLite WAL. The process used CPython 3.14.4, SQLite 3.46.1, FastAPI 0.162.2 and Uvicorn 0.54.0.

The run issued 416 ingestion requests including the warm-ups and duplicate checks, 42 authenticated reads, and startup health probing. It kept the default 600-requests-per-minute limit. The ordinary system temporary directory on this host uses tmpfs. An initial smoke run there verified the same 1,768 trace IDs in 3.393 seconds.

These observations cover short bursts, a small database and one shared development machine. Tests and container work could compete for host resources. The fixed run order and short samples limit comparisons between concurrency settings. Sustained traffic, WAN transport, larger project histories, storage pressure, and abrupt power loss require separate measurements.
