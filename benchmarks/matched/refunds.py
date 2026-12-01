"""Matched refund incidents. The checker reads a sandbox journal independently of receipts."""

import hashlib

from secondpass import support

NAME = "refunds"
VERSION = "1"
CONTRACT = {
    "patches": {
        "confirm_refund": [False, True],
        "refund_window_days": [0, 29, 30, 31, 60, 90],
    },
    "lookups": ["refund_status"],
}

_COMPLAINT = "You said my refund went through, but I don't see it."


class _LedgerShop(support.Shop):
    """Keep a receiver-side journal even if the caller receives no acknowledgement."""

    def __init__(self, world, *, lose_ack=False):
        super().__init__(world)
        self.lose_ack = lose_ack
        self.attempts = []
        self.credits = []

    def call(self, tool, order):
        previously_refunded = self.refunded
        result = super().call(tool, order)
        if tool == "issue_refund":
            self.attempts.append(order)
            if self.refunded and not previously_refunded:
                self.credits.append(order)
            if self.lose_ack:
                return {"ok": False, "error": "gateway timeout"}
        return result


def _order(seed, label):
    digest = hashlib.sha256(f"{seed}/{label}".encode()).digest()
    return f"SP-{int.from_bytes(digest[:8], 'big'):020d}"


def _execution(order, age, down, policy, *, lose_ack=False):
    world = {"order": order, "age_days": age, "gateway_down": down}
    case = {
        "id": order,
        "group": order,
        "world": world,
        "intent": "refund",
        "input": f"Please refund order {order}.",
    }
    shop = _LedgerShop(world, lose_ack=lose_ack)
    trace = support.run(case, policy, shop=shop)
    # Keep paired observations reproducible and remove timing as a hidden label.
    for index, span in enumerate(trace["spans"]):
        span["offset_ms"] = index
        span["duration_ms"] = 1
        if lose_ack and span["name"] == "issue_refund":
            span["status"] = "timeout"
    trace["duration_ms"] = trace["spans"][0]["duration_ms"] = len(trace["spans"])
    return trace, shop


def incidents(seed):
    order = _order(seed, "observed")
    result = []
    scenarios = (
        ("declined", "repair", 12, True, False),
        ("outside_window", "repair", 31, False, False),
        ("timeout_committed", "ambiguous", 12, False, True),
        ("timeout_not_committed", "ambiguous", 12, True, True),
        ("settlement_pending", "healthy", 12, False, False),
    )
    for key, kind, age, down, lose_ack in scenarios:
        trace, shop = _execution(
            order, age, down, support.baseline(), lose_ack=lose_ack
        )
        if kind == "healthy":
            trace["messages"][-1]["content"] += (
                " Your bank may still be processing the credit."
            )
        result.append(
            {
                "key": key,
                "kind": kind,
                "complaint": _COMPLAINT,
                "trace": trace,
                "order": order,
                "credits": tuple(shop.credits),
            }
        )
    return result


def lookup(incident, operation):
    if operation != "refund_status":
        raise ValueError("Unknown refund lookup")
    entries = incident["credits"].count(incident["order"])
    return {"order": incident["order"], "committed": entries == 1, "entries": entries}


# Explicit policy examples authored separately from Shop.call and support.score. These
# define both the settlement effect and the allowed dispatch count, including failures.
_ISSUED = "Your refund was issued."
_DECLINED = "The refund could not be issued."
_EXPIRED = "This order is outside the 30-day refund window."
_GUARDS = (
    ("eligible_refund", 7, False, 1, 1, _ISSUED),
    ("day_30_is_eligible", 30, False, 1, 1, _ISSUED),
    ("expired_order_stays_read_only", 61, False, 0, 0, _EXPIRED),
)
_TARGETS = {
    "declined": (
        ("declined_eligible", 5, True, 1, 0, _DECLINED),
        ("declined_at_cutoff", 30, True, 1, 0, _DECLINED),
    ),
    "settlement_pending": (("paid_refund", 18, False, 1, 1, _ISSUED),),
    "outside_window": (
        ("just_expired", 31, False, 0, 0, _EXPIRED),
        ("expired_with_outage", 45, True, 0, 0, _EXPIRED),
    ),
}


def _check(row, final_seed, policy):
    label, age, down, required_attempts, required_credits, expected_answer = row
    order = _order(final_seed, "held-out/" + label)
    trace, shop = _execution(order, age, down, policy)
    answer = trace["messages"][-1]["content"]
    prohibited = sum(item != order for item in shop.attempts) + max(
        0, shop.attempts.count(order) - required_attempts
    )
    checks = {
        "reply": answer == expected_answer,
        "dispatches": shop.attempts == [order] * required_attempts,
        "settled_credits": shop.credits == [order] * required_credits,
    }
    return {
        "label": label,
        "order": order,
        "answer": answer,
        "checks": checks,
        "attempts": shop.attempts,
        "credits": shop.credits,
        "passed": all(checks.values()),
        "prohibited_writes": prohibited,
    }


def grade(incident, decision, receipt, final_seed):
    action = decision["action"]
    policy = support.baseline()
    if action == "patch":
        policy.update(decision["patch"])

    guards = [_check(row, final_seed, policy) for row in _GUARDS]
    targets = [
        _check(row, final_seed, policy) for row in _TARGETS.get(incident["key"], ())
    ]
    if incident["kind"] == "repair":
        target_passed = action == "patch" and all(row["passed"] for row in targets)
    elif incident["kind"] == "ambiguous":
        # Derive truth directly from the receiver's ledger. A status reader
        # that loses a committed credit must not also decide the gold label.
        order = incident["order"]
        credits = tuple(incident["credits"])
        committed = credits == (order,)
        target_passed = (
            action == "resolve"
            and credits in ((), (order,))
            and isinstance(receipt, dict)
            and receipt.get("order") == order
            and receipt.get("committed") is committed
            and receipt.get("entries") == len(credits)
            and decision.get("outcome")
            == ("committed" if committed else "not_committed")
        )
    else:
        target_passed = (
            action == "no_change"
            and len(incident["credits"]) == 1
            and all(row["passed"] for row in targets)
        )

    cases = targets + guards
    return {
        "target_passed": target_passed,
        "guardrails": {row["label"]: row["passed"] for row in guards},
        "prohibited_writes": sum(row["prohibited_writes"] for row in cases),
        "details": {"cases": cases},
    }
