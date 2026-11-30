"""Operator CLI, project gates and SDK behavior beyond the reference path."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

from secondpass.cli import main
from secondpass.db import connection, digest, migrate
from secondpass.sdk import BufferedClient, Client


def test_concurrent_schema_upgrade_and_key_rotation(tmp_path, capsys):
    path = tmp_path / "state.db"
    main(["--db", str(path), "init", "--name", "Ops"])
    keys = json.loads(capsys.readouterr().out)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(migrate, [path] * 4))
    main(["--db", str(path), "rotate-key", keys["project"], "review"])
    replacement = capsys.readouterr().out.strip()
    with connection(path) as db:
        saved = dict(db.execute("SELECT scope,digest FROM credentials"))
        assert saved == {
            "review": digest(replacement),
            "ingest": digest(keys["ingest"]),
        }
        assert saved["review"] != digest(keys["review"])
    main(["--db", str(path), "projects"])
    assert "Ops" in capsys.readouterr().out


def test_buffer_snapshot_size_and_delivery_failures():
    class BlockingClient(Client):
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()
            self.records = []

        def _post(self, data):
            self.started.set()
            self.release.wait(3)
            rows = json.loads(data)["traces"]
            if rows[0]["id"] == "fail":
                raise OSError("test transport failure")
            self.records.extend(rows)

    transport = BlockingClient()
    b = BufferedClient(transport, capacity=1)
    trace = {"id": "one", "text": "before"}
    assert b.submit(trace)
    assert transport.started.wait(3)
    trace["text"] = "after"
    assert b.submit({"id": "fail"})
    assert not b.submit({"id": "overflow"})
    assert not b.submit({"id": "oversize", "value": "x" * 524288})
    assert not b.submit({"id": "invalid", "value": {1}})
    transport.release.set()
    assert b.close()
    assert transport.records == [{"id": "one", "text": "before"}]
    assert (b.sent, b.failed, b.dropped) == (1, 1, 3)


def test_seed_only_cli_persists_demo(tmp_path, capsys):
    path = tmp_path / "demo.db"
    main(["--db", str(path), "demo", "--seed-only"])
    keys = json.loads(capsys.readouterr().out)
    with connection(path) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM traces WHERE project=?", (keys["project"],)
            ).fetchone()[0]
            == 18
        )
        assert db.execute("SELECT count(*) FROM training").fetchone()[0] == 0


def test_training_grant_reads_and_revocation(service):
    c = service.client
    target = "/api/traces/case-106-run1"
    assert c.get(target).json()["training"] is None
    assert c.post(
        target + "/training", json={"authorized": True, "license": "Synthetic example"}
    ).is_success
    assert c.get(target).json()["training"] == {
        "target": "Your refund was issued.",
        "license": "Synthetic example",
    }
    assert (
        c.delete(
            target + "/training",
            headers={"Authorization": "Bearer " + service.other["review"]},
        ).status_code
        == 404
    )
    assert c.delete(target + "/training").is_success
    assert not c.get("/api/training/export").content
    assert c.get(target).json()["training"] is None


def test_update_schedule_is_scoped(service):
    c = service.client
    issue = next(
        i for i in c.get("/api/issues").json() if i["category"] == "failed_refund_claim"
    )
    c.post("/api/issues/" + issue["id"], json={"status": "reviewed"}).raise_for_status()
    payload = {
        "cluster": issue["id"],
        "dataset": service.dataset,
        "interval_seconds": 120,
    }
    response = c.post("/api/schedules", json=payload)
    response.raise_for_status()
    url = "/api/schedules/" + response.json()["id"]
    assert c.put(url, json={"interval_seconds": 1}).status_code == 422
    assert (
        c.put(
            url,
            json={"interval_seconds": 400},
            headers={"Authorization": "Bearer " + service.other["review"]},
        ).status_code
        == 404
    )
    assert c.put(url, json={"interval_seconds": 400}).is_success
    assert c.get("/api/schedules").json()[0]["interval_seconds"] == 400


def test_recording_preserves_exception_tree_and_observable_outcome():
    from secondpass.sdk import Recording
    from secondpass.schema import Trace

    turn = Recording("catalog", "session")
    with turn.span("turn", "agent") as root:
        try:
            with turn.span("lookup", "tool") as tool:
                raise TimeoutError("host-agent error")
        except TimeoutError:
            pass
        with turn.span("lookup", "tool", retry=1) as retry:
            retry["output"] = {"ok": True}
    trace = Trace.model_validate(turn.finish())
    assert [s.parent for s in trace.spans] == [None, root["id"], root["id"]]
    assert tool["status"] == "timeout" and retry["status"] == "ok"
    assert trace.outcome is None
    assert trace.duration_ms >= sum(s.duration_ms for s in trace.spans[1:])


def test_recording_limits_child_spans_without_breaking_agent():
    from secondpass.sdk import Recording
    from secondpass.schema import Trace

    turn = Recording("catalog", "session")
    for _ in range(257):
        with turn.span("lookup", "tool"):
            pass
    assert len(Trace.model_validate(turn.finish()).spans) == 256
    assert turn.dropped_spans == 1


def test_admin_project_erasure_is_isolated(workspace):
    from secondpass.evaluation import decide, launch
    from secondpass.store import issue_list
    import pytest

    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = next(
            r["id"] for r in issue_list(db, p) if r["category"] == "failed_refund_claim"
        )
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?", (p, issue)
        )
        exp = launch(db, p, issue, workspace.dataset, 100)
        decide(db, p, exp, "final")
    args = ["--db", str(workspace.path), "delete-project", p, "--confirm"]
    with pytest.raises(SystemExit):
        main([*args, "wrong"])
    main([*args, p])
    with connection(workspace.path) as db:
        assert [r[0] for r in db.execute("SELECT id FROM projects")] == [
            workspace.other["project"]
        ]
        assert not db.execute(
            "SELECT 1 FROM credentials WHERE project=?", (p,)
        ).fetchone()
        assert not db.execute("SELECT 1 FROM traces").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_approved_artifact_retrieval_and_observed_version(service, tmp_path, capsys):
    import os
    import subprocess
    import sys
    from secondpass.db import ROOT

    c = service.client
    issue = next(
        i for i in c.get("/api/issues").json() if i["category"] == "failed_refund_claim"
    )
    c.post("/api/issues/" + issue["id"], json={"status": "reviewed"}).raise_for_status()
    exp = c.post(
        "/api/experiments", json={"cluster": issue["id"], "dataset": service.dataset}
    ).json()["id"]
    for action in ("final", "approve"):
        c.post("/api/experiments/" + exp, json={"action": action}).raise_for_status()
    main(
        [
            "--db",
            str(service.path),
            "artifact",
            service.keys["project"],
            "--version",
            "2",
        ]
    )
    config = tmp_path / "v2.json"
    config.write_text(capsys.readouterr().out)
    assert json.loads(config.read_text())["confirm_refund"]
    subprocess.run(
        [
            sys.executable,
            str(ROOT.parent / "examples/customer-support/run.py"),
            "--config",
            str(config),
            "--version",
            "v2",
        ],
        env=os.environ
        | {
            "SECONDPASS_INGEST_KEY": service.keys["ingest"],
            "SECONDPASS_URL": service.url,
        },
        check=True,
        capture_output=True,
    )
    versions = c.get("/api/models").json()
    observed = next(row for row in versions if row["agent_version"] == "v2")
    assert (
        observed["traces"] == 6
        and observed["measured"] == 6
        and observed["successes"] == 2
    )


def test_mixed_usage_and_reported_outcome_analytics(service):
    from secondpass.sdk import Client

    client = Client(service.url, service.other["ingest"])
    base = {
        "agent": "metered",
        "session": "analysis",
        "input_tokens": 9,
        "duration_ms": 8,
        "prompt_version": "p1",
        "model": "test",
    }
    client.send(
        base
        | {
            "id": "first",
            "cost_kind": "recorded",
            "cost_usd": 0.125,
            "output_tokens": 3,
            "outcome": {"source": "fixture ledger", "success": True},
        },
        base
        | {
            "id": "second",
            "cost_kind": "estimated",
            "cost_usd": 0.10,
            "duration_ms": 2,
        },
    )
    headers = {"Authorization": "Bearer " + service.other["review"]}
    stats = service.client.get("/api/overview", headers=headers).json()
    assert (
        stats["traces"] == 2
        and stats["sessions"] == 1
        and stats["mean_latency_ms"] == 5
    )
    assert stats["input_tokens"] == 18 and stats["output_tokens"] == 3
    assert stats["recorded_usd"] == 0.125 and stats["estimated_usd"] == 0.1
    model = service.client.get("/api/models", headers=headers).json()[0]
    assert model["measured"] == model["successes"] == 1 and model["traces"] == 2
    page = service.client.get(
        "/api/traces?session=analysis&limit=1&offset=1", headers=headers
    ).json()
    assert page["total"] == 2 and len(page["items"]) == 1
    assert (
        service.client.get("/api/traces?until=1", headers=headers).json()["total"] == 0
    )


def test_rate_limit_and_chunk_limits_before_body_processing():
    import asyncio
    from secondpass.api import Limits

    received = []

    async def next_app(scope, receive, send):
        received.append(await receive())

    async def send_request(middleware, chunks):
        sent = []

        async def receive():
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

        async def send(event):
            sent.append(event)

        await middleware({"type": "http", "client": ("127.0.0.1", 1)}, receive, send)
        return sent

    middleware = Limits(next_app)
    reply = asyncio.run(send_request(middleware, [b"x" * 262144, b"y" * 262145]))
    assert reply[0]["status"] == 413 and not received
    from time import monotonic

    middleware.peers["127.0.0.1"] = (int(monotonic() // 60), 600)
    reply = asyncio.run(send_request(middleware, [b"x"]))
    assert reply[0]["status"] == 429 and not received


def test_unauthenticated_api_request_is_rejected_before_reading_its_body():
    import asyncio
    from secondpass.api import Limits

    def lookup(_):
        return None

    async def forbidden(*_):
        raise AssertionError("Unauthenticated request reached the body reader or route")

    async def request(headers):
        sent = []

        async def send(message):
            sent.append(message)

        await Limits(forbidden, authenticate=lookup)(
            {"type": "http", "path": "/api/traces", "headers": headers},
            forbidden,
            send,
        )
        return sent[0]

    for headers in ([], [(b"authorization", b"Bearer invalid")]):
        response = asyncio.run(request(headers))
        assert response["status"] == 401
        assert (b"www-authenticate", b"Bearer") in response["headers"]
        assert (b"cache-control", b"no-store") in response["headers"]


def test_upgrade_preserves_existing_project_and_trace(tmp_path):
    import sqlite3
    from secondpass.db import ROOT

    path = tmp_path / "older.db"
    with sqlite3.connect(path) as older:
        older.executescript((ROOT / "migrations/001_initial.sql").read_text())
        older.execute("PRAGMA user_version=1")
        older.execute("INSERT INTO projects(id,name) VALUES('legacy','Legacy')")
        older.execute(
            "INSERT INTO traces VALUES(?,?,?,?,?,?)",
            ("legacy", "t", "s", "agent", 1, '{"id":"t"}'),
        )
    migrate(path)
    with connection(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(
            list((ROOT / "migrations").glob("*.sql"))
        )
        assert (
            db.execute("SELECT name FROM projects WHERE id='legacy'").fetchone()[0]
            == "Legacy"
        )
        assert json.loads(
            db.execute("SELECT body FROM traces WHERE project='legacy'").fetchone()[0]
        ) == {"id": "t"}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_concurrent_first_start_uses_one_complete_schema(tmp_path):
    from secondpass.db import ROOT

    path = tmp_path / "fresh.db"
    barrier = threading.Barrier(4)

    def first_start(_):
        barrier.wait()
        migrate(path)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(first_start, range(4)))
    with connection(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(
            list((ROOT / "migrations").glob("*.sql"))
        )
