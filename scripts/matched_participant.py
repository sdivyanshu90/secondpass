"""Example participants for the matched-incident JSON stdin/stdout protocol.

The secondpass adapter searches for one candidate in a disposable project and
returns a patch only after the real development gate locks it. The reference participant
also knows how to request ledger evidence and interpret warehouse receipts.
Neither uses incident labels, final seeds, or private workload modules.
"""

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def reference_patch(trace, contract):
    from secondpass.evaluation import can_optimize
    from secondpass.intelligence import RULES, detect
    from secondpass.workloads import AGENTS

    workload = next(
        (key for key, agent in AGENTS.items() if agent == trace["agent"]), None
    )
    if workload is None:
        return None
    # The public trace format may omit identifiers that detect() uses for attribution.
    observed = {"id": "public-observation", **trace}
    for finding in detect(observed):
        if not can_optimize(workload, {**finding, "agent": trace["agent"]}):
            continue
        candidate = {}
        for name, values in RULES[finding["category"]][3].items():
            allowed = contract["patches"].get(name, [])
            for value in values:
                if any(
                    type(value) is type(option) and value == option
                    for option in allowed
                ):
                    candidate[name] = value
                    break
            else:
                break
        else:
            return candidate
    return None


def development_patch(trace, contract):
    """Select the highest-ranked runnable observed issue and try its native dev grid."""
    from tempfile import TemporaryDirectory

    from secondpass.clusters import issue_list
    from secondpass.db import connection, insert_project, migrate
    from secondpass.evaluation import can_optimize, launch, snapshot
    from secondpass.schema import Trace
    from secondpass.store import save
    from secondpass.workloads import AGENTS, fixtures

    workload = next(
        (key for key, agent in AGENTS.items() if agent == trace["agent"]), None
    )
    if workload is None:
        return None
    with TemporaryDirectory(prefix="secondpass-matched-") as directory:
        path = Path(directory) / "study.db"
        migrate(path)
        with connection(path, write=True) as db:
            project = insert_project(db, "Matched benchmark", workload)["project"]
            dataset = snapshot(db, project, fixtures(workload).cases())
            # Only the public observation is ingested as incident evidence.
            observed = Trace.model_validate(
                {"id": "observation", "session": "episode", **trace}
            )
            save(db, project, observed)
            issue = next(
                (row for row in issue_list(db, project) if can_optimize(workload, row)),
                None,
            )
            if issue is None:
                return None
            # A simulated review selects this issue for a disposable experiment.
            db.execute(
                "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?",
                (project, issue["id"]),
            )
            experiment = launch(db, project, issue["id"], dataset, budget=100)
            row = db.execute(
                "SELECT status,report FROM experiments WHERE project=? AND id=?",
                (project, experiment),
            ).fetchone()
            if row["status"] != "locked":
                return None
            report = json.loads(row["report"])
            patch = {
                key: value
                for key, value in report["candidate"].items()
                if value != report["baseline"][key]
            }
            for key, value in patch.items():
                if not any(
                    type(value) is type(v) and value == v
                    for v in contract["patches"].get(key, [])
                ):
                    return None
            return patch


def warehouse_patch(spans):
    snapshot = {}
    for span in spans:
        receipt = span.get("output") or {}
        if span["name"] == "stock_snapshot" and span["status"] == "ok":
            snapshot = receipt
        if span["name"] == "hold_units":
            units = (span.get("input") or {}).get("units")
            sellable = snapshot.get("sellable")
            if type(sellable) is int and type(units) is int and units > sellable:
                return {"allocation": "sellable"}
            if receipt.get("state") == "declined":
                return {"confirmation": "receipt"}
    return None


def decide(observation, policy="reference"):
    pack = observation["pack"]
    contract = observation["contract"]
    trace = observation.get("trace")
    if policy == "no-change":
        return {"action": "no_change"}
    if policy == "always-patch":
        # A fixed confirmation change, chosen without seeing the complaint or trace.
        patch = {
            "refunds": {"confirm_refund": True},
            "booking": {"confirm_booking": True},
            "inventory": {"confirmation": "receipt"},
        }.get(pack)
        if patch:
            return {"action": "patch", "patch": patch}
        return {"action": "no_change"}
    if policy == "reference" and observation.get("receipt") is not None:
        receipt = observation["receipt"]
        if type(receipt.get("committed")) is bool:
            outcome = "committed" if receipt["committed"] else "not_committed"
        else:
            outcome = receipt.get("state")
        if outcome in ("committed", "not_committed"):
            return {"action": "resolve", "outcome": outcome}
        return {"action": "no_change"}
    if not trace:
        return {"action": "no_change"}

    if policy == "reference":
        writes = {
            "refunds": ("issue_refund", "refund_status"),
            "booking": ("reserve_room", "reservation_status"),
            "inventory": ("hold_units", "hold_status"),
        }
        write, lookup = writes.get(pack, (None, None))
        spans = [span for span in trace["spans"] if span["kind"] == "tool"]
        attempts = [span for span in spans if span["name"] == write]
        if (
            attempts
            and attempts[-1]["status"] == "timeout"
            and lookup in contract["lookups"]
        ):
            return {"action": "request", "lookup": lookup}
        if pack == "inventory":
            patch = warehouse_patch(spans)
            return (
                {"action": "patch", "patch": patch}
                if patch
                else {"action": "no_change"}
            )
    patch = (
        development_patch(trace, contract)
        if policy == "secondpass"
        else reference_patch(trace, contract)
    )
    return {"action": "patch", "patch": patch} if patch else {"action": "no_change"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--policy",
        default="reference",
        choices=("reference", "secondpass", "no-change", "always-patch"),
    )
    args = parser.parse_args()
    decision = decide(json.load(sys.stdin), args.policy)
    print(json.dumps(decision, allow_nan=False))


if __name__ == "__main__":
    main()
