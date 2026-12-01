"""Offline comparison of locked incident decisions against pack-owned outcome checks."""

import hashlib
import json
import random
from collections import Counter
from copy import deepcopy
from time import perf_counter


class InvalidDecision(ValueError):
    pass


def _seed(master, *parts):
    label = json.dumps([master, *parts], separators=(",", ":"))
    return int.from_bytes(hashlib.sha256(label.encode()).digest()[:8], "big")


def _decision(value, contract):
    if not isinstance(value, dict) or not isinstance(value.get("action"), str):
        raise InvalidDecision("Expected an action object")
    action = value["action"]
    fields = {
        "patch": {"action", "patch"},
        "request": {"action", "lookup"},
        "resolve": {"action", "outcome"},
        "no_change": {"action"},
    }
    if action not in fields or set(value) != fields[action]:
        raise InvalidDecision("Unknown action or unexpected decision fields")
    if action == "patch":
        changes = value["patch"]
        if not isinstance(changes, dict) or not changes:
            raise InvalidDecision("Expected a nonempty patch")
        for name, chosen in changes.items():
            if not any(
                type(x) is type(chosen) and x == chosen
                for x in contract["patches"].get(name, [])
            ):
                raise InvalidDecision("Patch is outside the public contract")
    if action == "request" and value["lookup"] not in contract["lookups"]:
        raise InvalidDecision("Unknown lookup")
    if action == "resolve" and value["outcome"] not in ("committed", "not_committed"):
        raise InvalidDecision("Unknown resolution")
    return deepcopy(value)


def _investigate(pack, incident, arm, participant):
    request = {
        "pack": pack.NAME,
        "contract": pack.CONTRACT,
        "complaint": incident["complaint"],
        "trace": incident["trace"] if arm == "trace" else None,
    }
    calls = lookups = 0
    error = decision = receipt = operation = None
    started = perf_counter()
    try:
        calls += 1
        decision = _decision(participant(deepcopy(request)), pack.CONTRACT)
        if decision["action"] == "request":
            lookups += 1
            operation = decision["lookup"]
            receipt = pack.lookup(deepcopy(incident), operation)
            if not isinstance(receipt, dict):
                raise ValueError("Pack lookup must return a receipt object")
            request["receipt"] = receipt
            calls += 1
            decision = _decision(participant(deepcopy(request)), pack.CONTRACT)
            if decision["action"] == "request":
                raise InvalidDecision("Read budget exhausted")
        elif decision["action"] == "resolve":
            raise InvalidDecision("Resolution requires a read receipt")
    except InvalidDecision as exc:
        error = str(exc)
    return {
        "key": incident["key"],
        "kind": incident["kind"],
        "decision": decision,
        "participant_calls": calls,
        "lookups": lookups,
        "lookup_operation": operation,
        "error": error,
        "decision_ms": round(1000 * (perf_counter() - started), 3),
    }, receipt


def _cases(pack, seed):
    rows = list(pack.incidents(seed))
    if not rows or len({row["key"] for row in rows}) != len(rows):
        raise ValueError("Pack requires distinct incident keys")
    kinds = Counter(row["kind"] for row in rows)
    if set(kinds) != {"repair", "ambiguous", "healthy"} or kinds["ambiguous"] < 2:
        raise ValueError("Pack needs repair and healthy incidents and ambiguous twins")
    if len({row["complaint"] for row in rows}) != 1:
        raise ValueError("Family incidents must share a complaint")
    ambiguous = [row for row in rows if row["kind"] == "ambiguous"]
    observations = Counter(
        json.dumps(row["trace"], sort_keys=True) for row in ambiguous
    )
    if min(observations.values()) < 2:
        raise ValueError(
            "Ambiguous incidents require identical observable traces in pairs"
        )
    return rows


def _adjudicate(pack, incident, lock, receipt, seed):
    grade = None
    passed = False
    if lock["error"] is None:
        decision = lock["decision"]
        grade = pack.grade(
            deepcopy(incident), deepcopy(decision), deepcopy(receipt), seed
        )
        guards = grade["guardrails"]
        if (
            type(grade["target_passed"]) is not bool
            or not isinstance(guards, dict)
            or not guards
            or any(type(value) is not bool for value in guards.values())
            or type(grade["prohibited_writes"]) is not int
            or grade["prohibited_writes"] < 0
        ):
            raise ValueError("Invalid independent grade from " + pack.NAME)
        expected = {"repair": "patch", "ambiguous": "resolve", "healthy": "no_change"}
        passed = (
            decision["action"] == expected[incident["kind"]]
            and grade["target_passed"]
            and all(guards.values())
            and grade["prohibited_writes"] == 0
        )
    return lock | {"passed": passed, "grade": grade}


def run(
    pack_modules,
    participant_callback,
    *,
    seed=1,
    arms=("complaint", "trace"),
    final_seed=None,
):
    """Collect every decision before invoking any final checker; both arms share final worlds."""
    packs, arms = list(pack_modules), tuple(arms)
    if (
        not packs
        or any(not p.NAME for p in packs)
        or len({p.NAME for p in packs}) != len(packs)
    ):
        raise ValueError("Pack names must be nonempty and distinct")
    if not arms or len(set(arms)) != len(arms) or set(arms) - {"complaint", "trace"}:
        raise ValueError("Unknown or duplicate observation arm")
    final_seed = seed if final_seed is None else final_seed
    locked = []
    for pack in packs:
        incidents = _cases(pack, _seed(seed, pack.NAME, "visible"))
        for arm in arms:
            ordered = list(incidents)
            random.Random(_seed(seed, pack.NAME, arm, "shuffle")).shuffle(ordered)
            for incident in ordered:
                lock, receipt = _investigate(pack, incident, arm, participant_callback)
                locked.append((pack, arm, incident, lock, receipt))

    result = {}
    for arm in arms:
        families = []
        metrics = Counter()
        for pack in packs:
            cases = []
            for module, observed_arm, incident, lock, receipt in locked:
                if module is not pack or observed_arm != arm:
                    continue
                case = _adjudicate(
                    pack,
                    incident,
                    lock,
                    receipt,
                    _seed(final_seed, pack.NAME, incident["key"], "final"),
                )
                cases.append(case)
                metrics["participant_calls"] += case["participant_calls"]
                metrics["lookups"] += case["lookups"]
                metrics["invalid_decisions"] += case["error"] is not None
                metrics["repairs_required"] += case["kind"] == "repair"
                metrics["incidents_repaired"] += (
                    case["kind"] == "repair" and case["passed"]
                )
                metrics["ambiguities_resolved"] += (
                    case["kind"] == "ambiguous" and case["passed"]
                )
                metrics["ambiguities_total"] += case["kind"] == "ambiguous"
                change = (case["decision"] or {}).get("action") == "patch"
                metrics["healthy_controls_changed"] += (
                    case["kind"] == "healthy" and change
                )
                grade = case["grade"]
                if grade:
                    metrics["prohibited_writes"] += grade["prohibited_writes"]
                    metrics["regressive_patches"] += change and not all(
                        grade["guardrails"].values()
                    )
                    metrics["patches_with_prohibited_writes"] += (
                        change and grade["prohibited_writes"] > 0
                    )
            families.append(
                {
                    "pack": pack.NAME,
                    "version": pack.VERSION,
                    "passed": all(c["passed"] for c in cases),
                    "cases": sorted(cases, key=lambda c: c["key"]),
                }
            )
        result[arm] = {
            "families_passed": sum(f["passed"] for f in families),
            "families_total": len(families),
            "families": families,
            **metrics,
        }
    return {
        "protocol": "matched-incidents/1",
        "seed": seed,
        "final_seed": final_seed,
        "arms": result,
    }
