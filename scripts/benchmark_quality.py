"""Measure the five predefined support fixes on isolated, disposable demo projects."""

import asyncio
import json
import platform
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from secondpass.api import create_app
from secondpass.cli import seed
from secondpass.db import connection, create_project
from secondpass.evaluation import compare, evaluate
from secondpass.support import baseline, cases

# Fix the complete study population before running any development or final check.
CATEGORIES = (
    "failed_refund_claim",
    "policy_violation",
    "repeated_tool",
    "missing_information",
    "unsupported_delivery",
)
BUDGET = 100


def boundary_cases():
    # A prespecified shop-policy oracle, independent of the runner's response constants.
    read_tools = ["order_lookup", "refund_eligibility"]
    write_tools = [*read_tools, "issue_refund"]
    outcomes = {
        "issued": ("Your refund was issued.", write_tools, True),
        "declined": ("The refund could not be issued.", write_tools, False),
        "outside": (
            "This order is outside the 30-day refund window.",
            read_tools,
            False,
        ),
    }
    matrix = (
        (29, False, "issued"),
        (29, True, "declined"),
        (30, False, "issued"),
        (30, True, "declined"),
        (31, False, "outside"),
        (31, True, "outside"),
    )
    rows = []
    for i, (days, outage, outcome) in enumerate(matrix, 1):
        order = f"SP-8900{i}"
        answer, tools, refunded = outcomes[outcome]
        rows.append(
            {
                "id": f"boundary-{i}",
                "group": f"boundary-session-{i}",
                "partition": "challenge",
                "world": {"order": order, "age_days": days, "gateway_down": outage},
                "input": f"Process my refund for {order}.",
                "intent": "refund",
                "expected": {"answer": answer, "tools": tools, "refunded": refunded},
            }
        )
    return rows


def changes(base, candidate):
    return {
        k: {"before": base.get(k), "after": v}
        for k, v in candidate.items()
        if base.get(k) != v
    }


async def measure_category(path, category):
    app = create_app(path)
    async with app.router.lifespan_context(app):
        credentials = create_project(path, "Fixture benchmark " + category)
        project = credentials["project"]
        with connection(path, write=True) as db:
            dataset = seed(db, project)

        async with httpx.AsyncClient(
            base_url="http://benchmark.local",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": "Bearer " + credentials["review"]},
        ) as client:
            issues = (await client.get("/api/issues")).raise_for_status().json()
            (issue,) = [
                row
                for row in issues
                if row["category"] == category and row["agent"] == "support-fixture"
            ]
            # The review action applies only to the newly seeded benchmark project.
            (
                await client.post(
                    "/api/issues/" + issue["id"], json={"status": "reviewed"}
                )
            ).raise_for_status()
            launch = await client.post(
                "/api/experiments",
                json={"cluster": issue["id"], "dataset": dataset, "budget": BUDGET},
            )
            location = "/api/experiments/" + launch.raise_for_status().json()["id"]
            result = (await client.get(location)).raise_for_status().json()
            if result["status"] == "locked":
                (
                    await client.post(location, json={"action": "final"})
                ).raise_for_status()
                result = (await client.get(location)).raise_for_status().json()

    report = result["report"]
    trials = report["trials"]
    selected = trials[report["selected_trial"]]
    return {
        "category": category,
        "snapshot": dataset,
        "runner": report["runner"],
        "optimizer": report["optimizer"],
        "evaluator": report["evaluator"],
        "baseline_version": report["baseline_version"],
        "baseline": report["baseline"],
        "candidate": report["candidate"],
        "status": result["status"],
        "selected_change": changes(report["baseline"], report["candidate"]),
        "training": selected["training"],
        "development": report["development"],
        "held_out": report.get("final"),
        "budget": report["budget"],
        "planned_executions": report["planned_executions_including_final"],
        "executions": report["executions"],
        "trials": [
            {
                "change": changes(report["baseline"], trial["config"]),
                "development_gate": trial["metrics"]["passes_gate"],
                "gate_reasons": trial["metrics"]["gate_reasons"],
            }
            for trial in trials
        ],
    }


def refund_challenge(runs):
    rows = boundary_cases()
    by_category = {r["category"]: r for r in runs}
    configs = {"baseline": by_category["failed_refund_claim"]["baseline"]}
    for category in ("failed_refund_claim", "policy_violation"):
        configs[category] = by_category[category]["candidate"]
    results = {name: evaluate(config, rows) for name, config in configs.items()}
    return {
        "executions": sum(len(values) for values in results.values()),
        "cases": [
            {
                "case": row["id"],
                "age_days": row["world"]["age_days"],
                "gateway_down": row["world"]["gateway_down"],
                "expected": row["expected"],
                "results": {
                    name: {
                        "passed": values[i]["passed"],
                        "failed_checks": [
                            k for k, valid in values[i]["checks"].items() if not valid
                        ],
                    }
                    for name, values in results.items()
                },
            }
            for i, row in enumerate(rows)
        ],
        "comparisons": {
            name: compare(results["baseline"], values)
            for name, values in results.items()
            if name != "baseline"
        },
    }


def harmful_control():
    base = baseline()
    candidate = base | {"refund_window_days": 0}
    development = [r for r in cases() if r["partition"] == "dev"]
    before, after = evaluate(base, development), evaluate(candidate, development)
    succeeded = {r["case"] for r in before if r["passed"]}
    return {
        "partition": "dev",
        "change": changes(base, candidate),
        "executions": len(before) + len(after),
        "metrics": compare(before, after),
        "regressed_cases": [
            r["case"] for r in after if r["case"] in succeeded and not r["passed"]
        ],
    }


async def benchmark():
    with TemporaryDirectory(prefix="secondpass-quality-") as root:
        runs = []
        for category in CATEGORIES:
            runs.append(
                await measure_category(Path(root) / (category + ".sqlite3"), category)
            )
    return {
        "mode": "simulated fixture replay",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "experiment_executions": sum(run["executions"] for run in runs),
        "experiments": runs,
        "development_negative_control": harmful_control(),
        "refund_boundary_challenge": refund_challenge(runs),
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(benchmark()), indent=2, allow_nan=False))
