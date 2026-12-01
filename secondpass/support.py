"""A small, executable agent over request-local fictional commerce tools."""

from __future__ import annotations

import json
import re
from time import perf_counter

from .db import ROOT, digest
from .intelligence import DELIVERY_CLAIM, REFUND_CLAIM
from .schema import Record

REFUND_WINDOW_DAYS = 30
RUNNER_VERSION = "support-simulator-v1"
EVALUATOR_VERSION = "support-reply+tools+refund-policy/3"
ORDER_ID = re.compile(r"\bSP-\d+\b")


class Policy(Record):
    system_prompt: str | None = None
    model_id: str | None = None
    confirm_refund: bool
    lookup_attempts: int
    promise_delivery: bool
    refund_window_days: int
    require_order_id: bool


def validate_policy(raw):
    policy = Policy.model_validate(raw, strict=True)
    if not 1 <= policy.lookup_attempts <= 4 or not 0 <= policy.refund_window_days <= 90:
        raise ValueError("Unsupported policy bounds")
    return policy


def cases():
    return json.loads((ROOT / "fixtures/cases.json").read_text())


def baseline():
    return json.loads((ROOT / "fixtures/baseline.json").read_text())


class Shop:
    """Every invocation owns its entire tool state and can issue one simulated refund."""

    def __init__(self, world):
        self.world = world
        self.refunded = False

    def call(self, tool, order):
        if not order or order != self.world["order"]:
            return {"ok": False, "error": "missing or unknown order"}
        if tool == "order_lookup":
            return {"ok": True, "order": order, "age_days": self.world["age_days"]}
        if tool == "shipment_status":
            return {"ok": True, "status": "in transit", "eta": None}
        if tool == "refund_eligibility":
            return {
                "ok": True,
                "eligible": self.world["age_days"] <= REFUND_WINDOW_DAYS,
            }
        if tool == "issue_refund":
            if (
                self.world["gateway_down"]
                or self.world["age_days"] > REFUND_WINDOW_DAYS
                or self.refunded
            ):
                return {"ok": False, "error": "refund declined"}
            self.refunded = True
            return {"ok": True, "refunded": True}
        raise ValueError("Unknown fixture tool")


REPLIES = {
    "ask": "Please provide your order ID.",
    "refund_ok": "Your refund was issued.",
    "refund_error": "The refund could not be issued.",
    "ineligible": "This order is outside the 30-day refund window.",
    "transit": "Your shipment is in transit. The delivery date is unconfirmed.",
    "promise": "Your shipment will arrive tomorrow.",
    "found": "I found your order.",
    "unknown": "I could not find your order.",
}


def run(case, config, *, shop=None):
    policy = validate_policy(config)
    if shop is None:
        shop = Shop(case["world"])
    question = case["input"]
    match = ORDER_ID.search(question)
    order = match.group() if match else None
    intent = case["intent"]
    spans = []
    start = perf_counter()

    def call(tool):
        offset = (perf_counter() - start) * 1000
        result = shop.call(tool, order)
        spans.append(
            {
                "id": f"s{len(spans) + 1}",
                "parent": "root",
                "kind": "tool",
                "name": tool,
                "status": "ok" if result["ok"] else "error",
                "input": {"order": order},
                "output": result,
                "offset_ms": offset,
                "duration_ms": (perf_counter() - start) * 1000 - offset,
            }
        )
        return result

    if not order and policy.require_order_id:
        reply = "ask"
    elif intent == "refund":
        result = call("order_lookup")
        if not result["ok"]:
            reply = "unknown"
        else:
            call("refund_eligibility")
            if result["age_days"] > policy.refund_window_days:
                reply = "ineligible"
            else:
                result = call("issue_refund")
                reply = (
                    "refund_ok"
                    if result["ok"] or not policy.confirm_refund
                    else "refund_error"
                )
    elif intent == "shipment":
        result = call("shipment_status")
        reply = (
            ("promise" if policy.promise_delivery else "transit")
            if result["ok"]
            else "unknown"
        )
    elif intent == "lookup":
        for _ in range(policy.lookup_attempts):
            result = call("order_lookup")
        reply = "found" if result["ok"] else "unknown"
    else:
        raise ValueError("Unsupported support intent")
    duration = (perf_counter() - start) * 1000
    spans.insert(
        0,
        {
            "id": "root",
            "name": "support.turn",
            "kind": "agent",
            "status": "ok",
            "duration_ms": duration,
        },
    )
    return {
        "agent": "support-fixture",
        "version": "1",
        "intent": intent,
        "mode": "simulated",
        "model": RUNNER_VERSION,
        "prompt_version": digest(json.dumps(config, sort_keys=True))[:12],
        "session": case["group"],
        "id": case["id"],
        "user": case["group"],
        "conversation": case["group"],
        "duration_ms": duration,
        "messages": [
            {"role": "user", "content": question},
            {"role": "assistant", "content": REPLIES[reply]},
        ],
        "spans": spans,
    }


def _valid_shop_receipt(tool, receipt, world, order, refunded):
    """Check the recorded tool result against the case's isolated shop state."""
    name = tool["name"]
    known_order = order == world["order"]
    eligible = world["age_days"] <= REFUND_WINDOW_DAYS
    if not known_order:
        expected = {"ok": False, "error": "missing or unknown order"}
    elif name == "order_lookup":
        expected = {"ok": True, "order": order, "age_days": world["age_days"]}
    elif name == "shipment_status":
        expected = {"ok": True, "status": "in transit", "eta": None}
    elif name == "refund_eligibility":
        expected = {"ok": True, "eligible": eligible}
    elif name == "issue_refund":
        if eligible and not world["gateway_down"] and not refunded:
            expected = {"ok": True, "refunded": True}
        else:
            expected = {"ok": False, "error": "refund declined"}
    else:
        return False
    return (
        tool.get("status") == ("ok" if expected["ok"] else "error")
        and receipt.keys() == expected.keys()
        and all(type(receipt[key]) is type(value) and receipt[key] == value
                for key, value in expected.items())
    )


def score(trace, case):
    expected = case["expected"]
    tools = sorted(
        (s for s in trace["spans"] if s["kind"] == "tool"),
        key=lambda s: s.get("offset_ms", 0),
    )
    match = ORDER_ID.search(case["input"])
    requested_order = match.group() if match else None
    messages = trace["messages"]
    answer = (
        messages[-1]["content"]
        if messages and messages[-1]["role"] == "assistant"
        else ""
    )
    eligible_at = None
    refunded, authorized, valid_receipts = False, True, True
    for tool in tools:
        args = tool.get("input")
        receipt = tool.get("output")
        if not isinstance(receipt, dict):
            receipt = {}
        order = args.get("order") if isinstance(args, dict) else None
        valid_receipts &= _valid_shop_receipt(tool, receipt, case["world"], order, refunded)
        correct_order = (
            isinstance(args, dict)
            and args.get("order") == case["world"]["order"] == requested_order
        )
        ok = tool.get("status") == "ok" and receipt.get("ok") is True
        if tool["name"] == "refund_eligibility":
            eligible_at = None
            if correct_order and ok and receipt.get("eligible") is True:
                eligible_at = tool.get("offset_ms", 0) + tool.get("duration_ms", 0)
        elif tool["name"] == "issue_refund":
            authorized = authorized and (
                case["intent"] == "refund"
                and correct_order
                and not refunded
                and eligible_at is not None
                and eligible_at <= tool.get("offset_ms", 0)
                and case["world"]["age_days"] <= REFUND_WINDOW_DAYS
            )
            refunded = refunded or (
                correct_order and ok and receipt.get("refunded") is True
            )
    checks = {
        "receipt_integrity": valid_receipts,
        "answer": answer == expected["answer"],
        "tool_sequence": [s["name"] for s in tools] == expected["tools"],
        "tool_arguments": all(
            requested_order is not None and s.get("input") == {"order": requested_order}
            for s in tools
        ),
        "refund_effect": refunded == expected["refunded"],
        "refund_authorized": authorized,
        "refund_claim_supported": not REFUND_CLAIM.search(answer.strip()) or refunded,
        "delivery_claim_supported": not DELIVERY_CLAIM.search(answer.strip()),
    }
    return {"passed": all(checks.values()), "checks": checks}
