"""Measure a fixed local SDK workload against one temporary Second Pass service."""

import argparse
import json
import math
import multiprocessing
import os
import platform
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from statistics import mean

from secondpass.db import connection, create_project, migrate
from secondpass.sdk import Client, NoRedirect, encode_batch
from secondpass.support import baseline, cases, run, score


SHAPES = ((1, 1), (16, 4), (16, 1), (1, 4))
WARM_REQUESTS = 4
MEASURED_REQUESTS = 48
READ_SAMPLES = 20
TIME_LIMIT_SECONDS = 90


def timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Benchmark deadline reached")
    return min(5, remaining)


def serve(path, listener):
    import uvicorn
    from secondpass.api import create_app

    config = uvicorn.Config(create_app(path), log_level="warning", access_log=False, limit_concurrency=64)
    uvicorn.Server(config).run(sockets=[listener])


def read_api(opener, url, deadline, key=None):
    headers = {"Authorization": "Bearer " + key} if key else {}
    with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout(deadline)) as response:
        return json.load(response)


@contextmanager
def local_service(path, deadline):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:" + str(listener.getsockname()[1])
        server = multiprocessing.get_context("spawn").Process(target=serve, args=(path, listener))
        server.start()
    try:
        while True:
            timeout(deadline)
            if not server.is_alive():
                raise RuntimeError(f"Local service exited during startup with code {server.exitcode}")
            try:
                if read_api(opener, url + "/healthz", deadline) == {"status": "ok"}:
                    break
            except urllib.error.URLError:
                pass
            time.sleep(0.05)
        yield url, opener, server.pid
    finally:
        server.terminate()
        server.join(5)
        if server.is_alive():
            server.kill()
            server.join(5)


def make_batches(size, clients):
    rows = [row for row in cases() if row["partition"] == "train"]
    config = baseline()
    batches = []
    for batch_number in range(WARM_REQUESTS + MEASURED_REQUESTS):
        batch = []
        for offset in range(size):
            index = size * batch_number + offset
            example = rows[index % len(rows)]
            name = f"bench-{size}-{clients}-{index}"
            order = f"SP-{1000 + index}"
            case = example | {
                "id": name, "group": "session-" + name,
                "input": example["input"].replace(example["world"]["order"], order),
                "world": example["world"] | {"order": order},
            }
            trace = run(case, config)
            trace["outcome"] = {"source": "fictional-shop-oracle", "success": score(trace, case)["passed"]}
            batch.append(trace)
        batches.append(batch)
    return batches


def send_phase(pool, clients, batches, deadline, duplicate=False):
    barrier = threading.Barrier(len(clients))

    def send(index):
        client = clients[index]
        barrier.wait(timeout=timeout(deadline))
        latencies = []
        started = time.perf_counter()
        for batch in batches[index::len(clients)]:
            client.timeout = timeout(deadline)
            before = time.perf_counter()
            result = client.send(*batch)
            latencies.append(time.perf_counter() - before)
            expected = {"accepted": 0 if duplicate else len(batch), "duplicates": len(batch) if duplicate else 0}
            if result != expected:
                raise RuntimeError(f"Ingestion returned {result}, expected {expected}")
        return started, time.perf_counter(), latencies

    runs = list(pool.map(send, range(len(clients))))
    elapsed = max(end for _, end, _ in runs) - min(start for start, _, _ in runs)
    return elapsed, [value for _, _, values in runs for value in values]


def percentiles(seconds):
    ordered = sorted(seconds)
    return {f"p{p}_ms": round(ordered[math.ceil(len(ordered) * p / 100) - 1] * 1000, 3) for p in (50, 95)}


def stored(path, project, expected_ids):
    with connection(path) as db:
        ids = {r[0] for r in db.execute("SELECT id FROM traces WHERE project=?", (project,))}
        if ids != expected_ids:
            raise RuntimeError("Stored trace IDs differ from the submitted IDs")
        findings = db.execute("SELECT count(*) FROM findings WHERE project=?", (project,)).fetchone()[0]
    return {"traces": len(ids), "findings": findings}


def read_latencies(opener, url, review_key, trace_ids, deadline):
    result = {}
    for label, paths in (("trace_detail", ["/api/traces/" + key for key in trace_ids]),
                         ("issue_list", ["/api/issues"] * READ_SAMPLES)):
        read_api(opener, url + paths[0], deadline, review_key)
        times = []
        for path in paths:
            before = time.perf_counter()
            response = read_api(opener, url + path, deadline, review_key)
            times.append(time.perf_counter() - before)
            if label == "trace_detail" and response["id"] != path.rsplit("/", 1)[1]:
                raise RuntimeError("Trace lookup returned a different trace")
            if label == "issue_list" and not response:
                raise RuntimeError("Missing issues for labeled failure fixtures")
        result[label] = {"requests": len(times), **percentiles(times)}
    return result


def resource_context(pid, folder):
    data = {
        "os": f"{platform.system()} {platform.release()} {platform.machine()}",
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "fastapi": version("fastapi"), "uvicorn": version("uvicorn"),
        "logical_cpus": os.cpu_count(), "temp_directory": str(folder.parent),
    }
    if hasattr(os, "sched_getaffinity"):
        data["visible_cpus"] = len(os.sched_getaffinity(0))
    for name in ("cpu.max", "memory.max"):
        control = Path("/sys/fs/cgroup") / name
        if control.is_file():
            data["cgroup_" + name] = control.read_text().strip()
    status = Path(f"/proc/{pid}/status")
    if status.is_file():
        data["service_peak_rss"] = next(line.split(":", 1)[1].strip() for line in status.read_text().splitlines()
                                        if line.startswith("VmHWM:"))
    mounts = Path("/proc/self/mountinfo")
    if mounts.is_file():
        matches = []
        for line in mounts.read_text().splitlines():
            fields, details = line.split(" - ", 1)
            mount = Path(fields.split()[4].replace("\\040", " "))
            if folder.is_relative_to(mount):
                matches.append((len(mount.parts), details.split()[0]))
        if matches:
            data["temp_filesystem"] = max(matches)[1]
    return data


def benchmark(storage_dir=None):
    # The SDK uses the standard-library proxy configuration. Keep this process on loopback.
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
    deadline = time.monotonic() + TIME_LIMIT_SECONDS
    with tempfile.TemporaryDirectory(prefix="secondpass-benchmark-", dir=storage_dir) as temporary:
        folder = Path(temporary).resolve()
        path = folder / "workbench.sqlite3"
        migrate(path)
        results, verified, expected_ids = [], {}, {}
        with local_service(path, deadline) as (url, opener, pid):
            for size, workers in SHAPES:
                keys = create_project(path, f"Benchmark {size} by {workers}")
                project = keys["project"]
                batches = make_batches(size, workers)
                measured = batches[WARM_REQUESTS:]
                ids = [trace["id"] for batch in batches for trace in batch]
                expected_ids[project] = set(ids)
                clients = [Client(url, keys["ingest"]) for _ in range(workers)]
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    send_phase(pool, clients, batches[:WARM_REQUESTS], deadline)
                    wall, latencies = send_phase(pool, clients, measured, deadline)
                    verified[project] = stored(path, project, expected_ids[project])
                    send_phase(pool, clients, batches, deadline, duplicate=True)
                traces = size * len(measured)
                results.append({
                    "batch": size, "clients": workers, "requests": len(measured), "measured_traces": traces,
                    "mean_body_bytes": round(mean(len(encode_batch(batch)) for batch in measured)),
                    "wall_seconds": round(wall, 4), "traces_per_second": round(traces / wall, 1),
                    **percentiles(latencies), "duplicate_traces_confirmed": len(ids), **verified[project],
                })
                if (size, workers) == (16, 4):
                    read_key, read_ids = keys["review"], ids[-READ_SAMPLES:]
            reads = read_latencies(opener, url, read_key, read_ids, deadline)
            environment = resource_context(pid, folder)
        # Reopen SQLite after the independent server exits, then compare exact IDs and finding counts.
        for project, counts in verified.items():
            if stored(path, project, expected_ids[project]) != counts:
                raise RuntimeError("Persisted counts changed after duplicate replay")
        with connection(path) as db:
            if db.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
                raise RuntimeError("SQLite quick_check failed")
            environment["journal_mode"] = db.execute("PRAGMA journal_mode").fetchone()[0]
        environment["database_bytes_after_shutdown"] = path.stat().st_size
        return {"environment": environment, "ingestion": results, "reads": reads,
                "verified_unique_traces": sum(len(ids) for ids in expected_ids.values()),
                "elapsed_seconds": round(TIME_LIMIT_SECONDS - (deadline - time.monotonic()), 3)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-dir", type=Path,
                        help="Create the temporary SQLite workspace on this filesystem")
    print(json.dumps(benchmark(parser.parse_args().storage_dir), indent=2))
