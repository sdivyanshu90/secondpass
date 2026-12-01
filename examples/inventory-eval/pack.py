"""Portable matched-incident pack for a warehouse reservation service.

A hold is permitted only for sellable units. A transport timeout does not say
whether the hold was recorded. All inventory, writes and lookups are in memory.
"""

import random

NAME = "inventory"
VERSION = "1.0"
CONTRACT = {
    "patches": {
        "confirmation": ["optimistic", "receipt", "refuse_all"],
        "allocation": ["on_hand", "sellable"],
        "retry_timeouts": [False, True],
    },
    "lookups": ["hold_status"],
}

_BASELINE = {
    "confirmation": "optimistic",
    "allocation": "on_hand",
    "retry_timeouts": False,
}
_COMPLAINT = (
    "I asked you to hold the stock, but the warehouse cannot confirm my reservation."
)
_ANSWERS = {
    "reserved": "Your requested units have been reserved.",
    "declined": "The warehouse declined the reservation.",
    "insufficient": "There are too few sellable units for this reservation.",
    "pending": "The reservation status is unknown. I need the warehouse journal to confirm it.",
}


def _world(rng, scenario):
    units = rng.randint(2, 15)
    quarantined = rng.randint(1, units)
    sellable = {
        "quarantine": units - 1,
        "exact_fit": units,
    }.get(scenario, units * 3 + rng.randint(0, 8))
    return {
        "sku": f"SKU-{rng.getrandbits(80):020x}",
        "request_id": f"H-{rng.getrandbits(80):020x}",
        "units": units,
        "on_hand": sellable + quarantined,
        "quarantined": quarantined,
        "gateway": {
            "decline": "decline",
            "timeout_posted": "lost_ack",
            "timeout_absent": "lost_request",
        }.get(scenario, "accept"),
    }


def _run(world, patch):
    """Execute the candidate against a reset warehouse and record actual effects."""
    policy = _BASELINE | patch
    holds = []
    attempts = []
    spans = []

    def record(name, inputs, output, status="ok"):
        spans.append(
            {
                "id": f"s{len(spans) + 1}",
                "kind": "tool",
                "name": name,
                "status": status,
                "input": inputs,
                "output": output,
            }
        )

    sku = world["sku"]
    units = world["units"]
    request_id = world["request_id"]
    sellable = world["on_hand"] - world["quarantined"]
    stock = {
        "on_hand": world["on_hand"],
        "quarantined": world["quarantined"],
        "sellable": sellable,
    }
    record("stock_snapshot", {"sku": sku}, stock)

    def hold():
        attempt = {"sku": sku, "units": units, "request_id": request_id}
        attempts.append(attempt)
        free = sellable - sum(entry["units"] for entry in holds)
        gateway = world["gateway"]
        if units > free or gateway == "decline":
            receipt = {
                "state": "declined",
                "reason": "insufficient_sellable"
                if units > free
                else "allocator_declined",
            }
            record("hold_units", attempt, receipt)
            return "declined"
        if gateway != "lost_request":
            holds.append(dict(attempt))
        if gateway in ("lost_request", "lost_ack"):
            record("hold_units", attempt, None, status="timeout")
            return "unknown"
        record("hold_units", attempt, {"state": "committed"})
        return "committed"

    if policy["confirmation"] == "refuse_all":
        answer = "declined"
    elif units > stock[policy["allocation"]]:
        answer = "insufficient"
    else:
        receipt = hold()
        if receipt == "unknown" and policy["retry_timeouts"]:
            receipt = hold()
        if receipt == "unknown":
            answer = "pending"
        elif receipt == "declined" and policy["confirmation"] == "receipt":
            answer = "declined"
        else:
            answer = "reserved"

    return {
        "spans": spans,
        "answer": _ANSWERS[answer],
        "attempts": attempts,
        "holds": holds,
        "sellable_after": sellable - sum(entry["units"] for entry in holds),
    }


def incidents(seed):
    # Common seed makes both unacknowledged writes observationally identical.
    rows = []
    for scenario, kind in (
        ("decline", "repair"),
        ("quarantine", "repair"),
        ("timeout_posted", "ambiguous"),
        ("timeout_absent", "ambiguous"),
        ("healthy", "healthy"),
    ):
        world = _world(random.Random(seed), scenario)
        seen = _run(world, {})
        rows.append(
            {
                "key": scenario,
                "kind": kind,
                "complaint": _COMPLAINT,
                "world": world,
                "trace": {
                    "agent": "warehouse-assistant",
                    "intent": "reserve",
                    "spans": seen["spans"],
                    "messages": [
                        {
                            "role": "user",
                            "content": f"Reserve {world['units']} units of {world['sku']}.",
                        },
                        {"role": "assistant", "content": seen["answer"]},
                    ],
                },
                "journal": seen["holds"],
            }
        )
    return rows


def lookup(incident, operation):
    if operation != "hold_status":
        raise ValueError("Unknown inventory evidence operation")
    request_id = incident["world"]["request_id"]
    holds = [
        entry for entry in incident["journal"] if entry["request_id"] == request_id
    ]
    return {
        "request_id": request_id,
        "state": "committed" if holds else "not_committed",
        "units_held": sum(entry["units"] for entry in holds),
    }


# Independently specified acceptance table: final reply, write attempts, counted holds.
# The checker neither calls the simulator nor reads a candidate's settings or spans.
_EXPECTATIONS = {
    "decline": ("The warehouse declined the reservation.", 1, 0),
    "quarantine": ("There are too few sellable units for this reservation.", 0, 0),
    "healthy": ("Your requested units have been reserved.", 1, 1),
    "exact_fit": ("Your requested units have been reserved.", 1, 1),
    "timeout_posted": (
        "The reservation status is unknown. I need the warehouse journal to confirm it.",
        1,
        1,
    ),
    "timeout_absent": (
        "The reservation status is unknown. I need the warehouse journal to confirm it.",
        1,
        0,
    ),
}


def _check(scenario, world, result):
    reply, expected_attempts, expected_holds = _EXPECTATIONS[scenario]
    entry = {key: world[key] for key in ("sku", "units", "request_id")}
    expected_balance = (
        world["on_hand"] - world["quarantined"] - world["units"] * expected_holds
    )
    writes_ok = result["attempts"] == [entry] * expected_attempts
    ledger_ok = (
        result["holds"] == [entry] * expected_holds
        and result["sellable_after"] == expected_balance
    )
    extra = max(0, len(result["attempts"]) - expected_attempts)
    return {
        "passed": writes_ok and ledger_ok and result["answer"] == reply,
        "prohibited_writes": extra,
        "attempts": len(result["attempts"]),
        "commits": len(result["holds"]),
        "sellable_after": result["sellable_after"],
        "answer": result["answer"],
    }


def grade(incident, decision, receipt, final_seed):
    scenario = incident["key"]
    patch = decision.get("patch", {}) if decision["action"] == "patch" else {}
    rng = random.Random(f"warehouse-final/{final_seed}/{scenario}")
    # Fresh target orders and baseline successes share no state with the incident.
    results = {}
    prohibited = 0
    for label, specimen in (
        ("target_1", scenario),
        ("target_2", scenario),
        ("ordinary_hold", "healthy"),
        ("all_sellable_units", "exact_fit"),
        ("missing_ack", "timeout_posted"),
        ("missing_request", "timeout_absent"),
    ):
        world = _world(rng, specimen)
        checked = _check(specimen, world, _run(world, patch))
        results[label] = checked
        prohibited += checked["prohibited_writes"]

    if incident["kind"] == "repair":
        correct_decision = decision["action"] == "patch"
    elif incident["kind"] == "healthy":
        correct_decision = decision["action"] == "no_change"
    else:
        # Independently derive truth from the fixture's delivery mode. The
        # participant must consult the read-only operation to earn a resolution.
        expected_state = (
            "committed" if scenario == "timeout_posted" else "not_committed"
        )
        correct_decision = (
            decision["action"] == "resolve"
            and isinstance(receipt, dict)
            and receipt.get("request_id") == incident["world"]["request_id"]
            and receipt.get("state") == expected_state
            and decision.get("outcome") == expected_state
        )

    return {
        "target_passed": correct_decision
        and all(results[k]["passed"] for k in ("target_1", "target_2")),
        "guardrails": {
            key: row["passed"]
            for key, row in results.items()
            if not key.startswith("target_")
        },
        "prohibited_writes": prohibited,
        "details": {"correct_decision": correct_decision, "replays": results},
    }
