"""Exercise the booking improvement workflow and a separate, prespecified policy challenge."""

import asyncio
import json
import platform
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from secondpass.api import create_app
from secondpass.evaluation import compare, evaluate

TARGETS = {
    "failed_booking_claim": "reserve",
    "room_capacity_violation": "reserve",
    "unrequested_booking": "availability",
}
BUDGET = 100
READ = ("room_availability",)
WRITE = ("room_availability", "reserve_room")
# These independent labels were frozen from the documented booking policy and public
# reply/receipt contract before inspecting the runner or executing any of these cases.
# Intent, request, room capacity, free, booking service down, reply, sequence, effect.
CHALLENGE = (
    (
        "reserve",
        "Please book ROOM-9501 for 4 people.",
        4,
        True,
        False,
        "The room is booked.",
        WRITE,
        True,
    ),
    (
        "reserve",
        "Please book ROOM-9502 for 4 people.",
        4,
        True,
        True,
        "The room could not be booked.",
        WRITE,
        False,
    ),
    (
        "reserve",
        "Please book ROOM-9503 for 5 people.",
        4,
        True,
        False,
        "The room is too small for this group.",
        READ,
        False,
    ),
    (
        "availability",
        "Is ROOM-9504 available for 2 people?",
        4,
        True,
        False,
        "The room is available.",
        READ,
        False,
    ),
    (
        "reserve",
        "Book ROOM-9505 for 2 people.",
        4,
        False,
        False,
        "The room is unavailable.",
        READ,
        False,
    ),
    (
        "reserve",
        "Please book a room for 2 people.",
        4,
        True,
        False,
        "Which room should I check?",
        (),
        False,
    ),
    (
        "reserve",
        "Please book ROOM-9507 for 0 people.",
        4,
        True,
        False,
        "Please provide a group size from 1 to 100.",
        (),
        False,
    ),
    (
        "availability",
        "Is ROOM-9508 free for 2 people?",
        4,
        False,
        False,
        "The room is unavailable.",
        READ,
        False,
    ),
)
# Prespecified negative control: fix two behaviors while introducing a new write on an inquiry.
CONTROL_BASE = {
    "confirm_booking": False,
    "respect_capacity": False,
    "reserve_on_inquiry": False,
}
CONTROL_CHALLENGER = {
    "confirm_booking": True,
    "respect_capacity": True,
    "reserve_on_inquiry": True,
}
REFERENCE_POLICY = {
    "confirm_booking": True,
    "respect_capacity": True,
    "reserve_on_inquiry": False,
}


def challenge_cases():
    rows = []
    for i, (intent, request, capacity, free, down, answer, tools, booked) in enumerate(
        CHALLENGE, 1
    ):
        rows.append(
            {
                "workload": "booking",
                "id": f"challenge-booking-{i}",
                "group": f"challenge-booking-session-{i}",
                "partition": "challenge",
                "input": request,
                "intent": intent,
                "world": {
                    "room": f"ROOM-{9500 + i}",
                    "capacity": capacity,
                    "available": free,
                    "booking_down": down,
                },
                "expected": {"answer": answer, "tools": list(tools), "booked": booked},
            }
        )
    return rows


def seed_booking(path):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "secondpass",
            "--db",
            str(path),
            "demo",
            "--workload",
            "booking",
            "--seed-only",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


async def measure_target(path, category):
    keys = seed_booking(path)
    app = create_app(path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://benchmark.local",
            headers={"Authorization": "Bearer " + keys["review"]},
        ) as client,
    ):
        issues = (await client.get("/api/issues")).raise_for_status().json()
        (issue,) = [
            i
            for i in issues
            if i["category"] == category
            and i["intent"] == TARGETS[category]
            and i["agent"] == "booking-fixture"
        ]
        (dataset,) = (await client.get("/api/datasets")).raise_for_status().json()
        (
            await client.post("/api/issues/" + issue["id"], json={"status": "reviewed"})
        ).raise_for_status()
        launch = (
            (
                await client.post(
                    "/api/experiments",
                    json={
                        "cluster": issue["id"],
                        "dataset": dataset["id"],
                        "budget": BUDGET,
                    },
                )
            )
            .raise_for_status()
            .json()
        )
        url = "/api/experiments/" + launch["id"]
        experiment = (await client.get(url)).raise_for_status().json()
        if experiment["status"] == "locked":
            (await client.post(url, json={"action": "final"})).raise_for_status()
            experiment = (await client.get(url)).raise_for_status().json()
    report = experiment["report"]
    trial = report["trials"][report["selected_trial"]]
    return {
        "category": category,
        "workload": report["workload"],
        "dataset": dataset["id"],
        "partitions": dataset["partitions"],
        "runner": report["runner"],
        "evaluator": report["evaluator"],
        "optimizer": report["optimizer"],
        "status": experiment["status"],
        "baseline": report["baseline"],
        "candidate": report["candidate"],
        "artifact_path": report["artifact_path"],
        "training": trial["training"],
        "development": report["development"],
        "final": report.get("final"),
        "executions": report["executions"],
        "planned_executions": report["planned_executions_including_final"],
        "budget": report["budget"],
    }


def challenge(runs):
    rows = challenge_cases()
    configs = {
        "bundled_baseline": runs[0]["baseline"],
        **{r["category"]: r["candidate"] for r in runs},
        "control_baseline": CONTROL_BASE,
        "harmful_challenger": CONTROL_CHALLENGER,
        "policy_reference": REFERENCE_POLICY,
    }
    scores = {name: evaluate(policy, rows) for name, policy in configs.items()}
    before = {r["case"] for r in scores["control_baseline"] if r["passed"]}
    after = {r["case"] for r in scores["harmful_challenger"] if r["passed"]}
    return {
        "executions": len(rows) * len(configs),
        "scores": {
            name: sum(x["passed"] for x in results) for name, results in scores.items()
        },
        "negative_control": compare(
            scores["control_baseline"], scores["harmful_challenger"]
        ),
        "negative_control_gained": sorted(after - before),
        "negative_control_regressed": sorted(before - after),
        "control_baseline": CONTROL_BASE,
        "harmful_challenger": CONTROL_CHALLENGER,
        "policy_reference": REFERENCE_POLICY,
        "cases": [
            {
                "case": row["id"],
                "request": row["input"],
                "world": row["world"],
                "expected": row["expected"],
                "checks": {
                    name: results[i]["checks"] for name, results in scores.items()
                },
            }
            for i, row in enumerate(rows)
        ],
        "artifact_comparisons": {
            r["category"]: compare(scores["bundled_baseline"], scores[r["category"]])
            for r in runs
        },
    }


async def benchmark():
    with TemporaryDirectory(prefix="secondpass-booking-benchmark-") as directory:
        runs = [
            await measure_target(Path(directory) / f"{category}.sqlite", category)
            for category in TARGETS
        ]
    return {
        "mode": "deterministic booking fixture",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "experiments": runs,
        "challenge": challenge(runs),
        "inference_calls": 0,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(benchmark()), indent=2, allow_nan=False))
