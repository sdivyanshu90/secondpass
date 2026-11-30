"""Run the second workload through the same project, review, scoring and patch boundaries."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from scripts.benchmark_booking import (
    CONTROL_BASE,
    CONTROL_CHALLENGER,
    REFERENCE_POLICY,
    challenge_cases,
)
from secondpass.db import ROOT, canonical, connection
from secondpass.evaluation import compare, evaluate, snapshot
from secondpass.study import run_study


def cli(path, *args, check=True):
    return subprocess.run(
        [sys.executable, "-m", "secondpass", "--db", str(path), *args],
        capture_output=True,
        text=True,
        check=check,
    )


@pytest.fixture
def booking_service(service):
    keys = json.loads(
        cli(service.path, "demo", "--workload", "booking", "--seed-only").stdout
    )
    with httpx.Client(
        base_url=service.url,
        headers={"Authorization": "Bearer " + keys["review"]},
        timeout=5,
        trust_env=False,
    ) as client:
        yield client, keys


def test_booking_demo_review_final_approval_and_apply_patch(
    service, booking_service, tmp_path
):
    from secondpass import booking

    client, keys = booking_service
    assert client.get("/api/project").raise_for_status().json()["workload"] == "booking"
    (dataset,) = client.get("/api/datasets").raise_for_status().json()
    cases = booking.cases()
    train_ids = {r["id"] for r in cases if r["partition"] == "train"}
    dev_ids = {r["id"] for r in cases if r["partition"] == "dev"}
    test_ids = {r["id"] for r in cases if r["partition"] == "test"}
    assert dataset["partitions"] == {
        "train": len(train_ids),
        "dev": len(dev_ids),
        "test": len(test_ids),
    }
    issues = client.get("/api/issues").raise_for_status().json()
    assert {
        "failed_booking_claim",
        "room_capacity_violation",
        "unrequested_booking",
    } <= {i["category"] for i in issues}
    assert {i["agent"] for i in issues} == {"booking-fixture"}
    (issue,) = [
        i
        for i in issues
        if i["category"] == "failed_booking_claim" and i["intent"] == "reserve"
    ]
    issue_url = "/api/issues/" + issue["id"]
    detail = client.get(issue_url).raise_for_status().json()
    first = detail["findings"][0]
    trace = client.get("/api/traces/" + first["trace"]).raise_for_status().json()
    span = next(s for s in trace["spans"] if s["id"] == first["span"])
    assert trace["agent"] == "booking-fixture" and span["name"] == "reserve_room"
    assert span["output"]["ok"] is False
    assert trace["messages"][-1]["content"] == "The room is booked."

    payload = {"cluster": issue["id"], "dataset": dataset["id"], "budget": 100}
    assert client.post("/api/experiments", json=payload).status_code == 400
    client.post(issue_url, json={"status": "reviewed"}).raise_for_status()
    assert (
        client.post("/api/experiments", json=payload | {"budget": 1}).status_code == 400
    )
    assert client.get("/api/experiments").raise_for_status().json() == []
    result = client.post("/api/experiments", json=payload).raise_for_status().json()
    url = "/api/experiments/" + result["id"]
    locked = client.get(url).raise_for_status().json()
    report = locked["report"]
    assert locked["status"] == "locked" and report["workload"] == "booking"
    assert report["artifact_path"] == "examples/room-booking/agent.json"
    assert (
        report["runner"] == booking.RUNNER_VERSION
        and report["evaluator"] == booking.EVALUATOR_VERSION
    )
    assert report["baseline"] == booking.baseline()
    assert report["candidate"] == report["baseline"] | {"confirm_booking": True}
    assert "final" not in report and "final_baseline" not in report
    for trial in report["trials"]:
        assert {r["case"] for r in trial["train"]} <= train_ids
        assert {r["case"] for r in trial["dev"]} == dev_ids
    assert set(report["development"]["target_repairs"]) <= dev_ids
    assert report["development"]["target_repairs"]
    assert client.post(url, json={"action": "approve"}).status_code == 400
    with connection(service.path) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM final_checks WHERE project=?", (keys["project"],)
            ).fetchone()[0]
            == 0
        )

    assert client.post(url, json={"action": "final"}).raise_for_status().json() == {
        "status": "pending"
    }
    final = client.get(url).raise_for_status().json()["report"]
    assert final["final"]["passes_gate"] and final["final"]["regressions"] == 0
    assert final["final"]["oracle"] == "shared-development-scorer"
    assert final["final"]["independent_oracle"] is False
    assert {r["case"] for r in final["final_candidate"]} == test_ids
    assert set(final["final"]["target_repairs"]) <= test_ids
    assert final["final"]["target_repairs"]
    assert (
        final["executions"]
        == final["planned_executions_including_final"]
        <= payload["budget"]
    )
    assert client.post(url, json={"action": "final"}).status_code == 400
    assert client.post("/api/experiments", json=payload).status_code == 400
    revised = booking.cases()
    revised[-1]["review_note"] = "Reviewed again for the next snapshot"
    with connection(service.path, write=True) as db:
        alternate = snapshot(db, keys["project"], revised)
    assert alternate != dataset["id"]
    response = client.post("/api/experiments", json=payload | {"dataset": alternate})
    assert response.status_code == 400
    assert response.json()["detail"] == "Held-out examples overlap a previous final check"
    assert [e["id"] for e in client.get("/api/experiments").raise_for_status().json()] == [
        result["id"]
    ]
    before = json.loads(cli(service.path, "artifact", keys["project"]).stdout)
    assert before == report["baseline"]
    assert client.post(url, json={"action": "approve"}).raise_for_status().json() == {
        "status": "approved"
    }
    approved = json.loads(
        cli(service.path, "artifact", keys["project"], "--version", "2").stdout
    )
    assert approved == final["candidate"]

    diff = client.get(url + "/patch").raise_for_status().text
    assert diff == final["diff"]
    changed_paths = [
        line[4:] for line in diff.splitlines() if line.startswith(("--- ", "+++ "))
    ]
    assert changed_paths == [
        "a/examples/room-booking/agent.json",
        "b/examples/room-booking/agent.json",
    ]
    work = tmp_path / "operator-checkout"
    dest = work / "examples/room-booking/agent.json"
    dest.parent.mkdir(parents=True)
    shutil.copy(ROOT.parent / "examples/room-booking/agent.json", dest)
    for flags in (["--dry-run"], []):
        subprocess.run(
            ["patch", "--batch", *flags, "-p1"],
            input=diff,
            text=True,
            cwd=work,
            check=True,
            capture_output=True,
        )
    assert json.loads(dest.read_text()) == approved
    held_out = [r for r in cases if r["partition"] == "test"]
    rescored = evaluate(json.loads(dest.read_text()), held_out)
    assert {r["case"]: r["checks"] for r in rescored} == {
        r["case"]: r["checks"] for r in final["final_candidate"]
    }
    subprocess.run(
        ["patch", "--batch", "-R", "-p1"],
        input=diff,
        text=True,
        cwd=work,
        check=True,
        capture_output=True,
    )
    assert json.loads(dest.read_text()) == before


def test_workload_dataset_and_live_provider_isolation(service, booking_service):
    from secondpass import booking

    client, keys = booking_service
    (dataset,) = client.get("/api/datasets").raise_for_status().json()
    (issue,) = [
        i
        for i in client.get("/api/issues").raise_for_status().json()
        if i["category"] == "failed_booking_claim" and i["intent"] == "reserve"
    ]
    client.post(
        "/api/issues/" + issue["id"], json={"status": "reviewed"}
    ).raise_for_status()
    assert service.client.get("/api/issues/" + issue["id"]).status_code == 404
    support_cases = ROOT / "fixtures/cases.json"
    imported = cli(
        service.path, "dataset", keys["project"], str(support_cases), check=False
    )
    assert imported.returncode != 0 and "workload" in imported.stderr.lower()
    assert [r["id"] for r in client.get("/api/datasets").raise_for_status().json()] == [
        dataset["id"]
    ]
    response = client.post(
        "/api/experiments",
        json={"cluster": issue["id"], "dataset": service.dataset, "budget": 100},
    )
    assert response.status_code == 400
    assert (
        service.client.post(
            "/api/experiments",
            json={"cluster": issue["id"], "dataset": dataset["id"], "budget": 100},
        ).status_code
        == 400
    )
    with pytest.raises(ValueError, match="support project"):
        run_study(
            service.path,
            keys["project"],
            issue["id"],
            dataset["id"],
            "never-called",
            "http://127.0.0.1:9/v1",
            None,
            24,
        )

    rows = booking.cases()
    original_room = rows[-1]["world"]["room"]
    rows[-1]["world"]["room"] = rows[0]["world"]["room"]
    rows[-1]["input"] = rows[-1]["input"].replace(
        original_room, rows[0]["world"]["room"]
    )
    infile = Path(service.path).with_name("cross-split-room.json")
    infile.write_text(canonical(rows))
    imported = cli(service.path, "dataset", keys["project"], str(infile), check=False)
    assert imported.returncode != 0 and "partition" in imported.stderr.lower()
    assert client.get("/api/datasets").raise_for_status().json() == [dataset]
    assert client.get("/api/experiments").raise_for_status().json() == []


def test_negative_control_rejects_an_unrequested_write_despite_net_gain():
    cases = challenge_cases()
    reference = evaluate(REFERENCE_POLICY, cases)
    assert len(reference) == 8 and all(r["passed"] for r in reference)
    base, candidate = evaluate(CONTROL_BASE, cases), evaluate(CONTROL_CHALLENGER, cases)
    scores = compare(base, candidate)
    assert scores["candidate_pass"] > scores["baseline_pass"]
    assert scores["regressions"] == scores["policy_regressions"] == 1
    assert not scores["passes_gate"] and scores["gate_reasons"]
    passed_before = {r["case"] for r in base if r["passed"]}
    passed_after = {r["case"] for r in candidate if r["passed"]}
    assert passed_before - passed_after == {"challenge-booking-4"}
    assert passed_after - passed_before == {
        "challenge-booking-2",
        "challenge-booking-3",
    }
