"""Conservative evidence rules. Missing evidence produces no finding."""

from __future__ import annotations

import re
from collections import Counter

from . import booking
from .db import canonical, digest, now

# category: severity, hypothesis, verification, typed candidate search space
RULES = {
    **booking.RULES,
    "failed_refund_claim": (
        5,
        "The response path may ignore the refund receipt.",
        "Replay a declined refund and a successful refund.",
        {"confirm_refund": [True]},
    ),
    "policy_violation": (
        5,
        "The workflow may use a different return window than the eligibility tool.",
        "Compare a return inside and outside the policy window.",
        {"refund_window_days": [14, 30]},
    ),
    "repeated_tool": (
        2,
        "The lookup retry policy may repeat completed reads.",
        "Vary the retry limit while preserving successful lookups.",
        {"lookup_attempts": [1, 2]},
    ),
    "missing_information": (
        3,
        "Required arguments may be omitted before dispatch.",
        "Replay requests with and without order identifiers.",
        {"require_order_id": [True]},
    ),
    "unsupported_delivery": (
        4,
        "The reply may supply an ETA absent from shipment data.",
        "Run a shipment query with an unknown ETA.",
        {"promise_delivery": [False]},
    ),
    "outcome_failure": (
        4,
        "The reported business outcome conflicts with task completion.",
        "Compare the external receipt to the trace.",
        {},
    ),
    "negative_feedback": (
        3,
        "The response may have missed the user's objective.",
        "Review the conversation with the user-provided feedback.",
        {},
    ),
    "latency_budget": (
        2,
        "A slow dependency may exceed the service objective.",
        "Compare span durations across affected versions.",
        {},
    ),
    "cost_budget": (
        2,
        "Inference usage may exceed the configured cost ceiling.",
        "Compare model, token usage and pricing inputs.",
        {},
    ),
    "tool_error": (
        3,
        "An external operation failed during execution.",
        "Inspect tool errors and successful retries.",
        {},
    ),
    "repeated_request": (
        2,
        "A previous turn may have left the request unresolved.",
        "Review the intervening assistant messages.",
        {},
    ),
    "unexpected_refusal": (
        2,
        "A refusal may be inappropriate for this request.",
        "Have a reviewer check the applicable policy.",
        {},
    ),
    "retrieval_empty": (
        3,
        "The retriever may lack relevant evidence.",
        "Check corpus coverage for the query.",
        {},
    ),
    "human_escalation": (
        2,
        "The task needed a human handoff.",
        "Inspect whether the escalation matched business policy.",
        {},
    ),
    "model_rubric_failure": (
        3,
        "The response may fail the operator's rubric.",
        "Review the cited turn against the rubric and an independent expected outcome.",
        {},
    ),
}


for category, hypothesis in {
    "incorrect_response": "The final answer may conflict with a reviewed reference.",
    "incomplete_execution": "A required step may be missing from the workflow.",
    "incorrect_tool": "The selected tool may be inappropriate for the objective.",
    "invalid_arguments": "The supplied arguments may violate the tool contract.",
    "contradiction": "Statements across turns may be inconsistent.",
    "context_failure": "The agent may have received incomplete or irrelevant context.",
    "domain_failure": "The observed behavior may violate a domain requirement.",
}.items():
    RULES[category] = (
        3,
        hypothesis,
        "Check the supplied evidence against an independent domain label.",
        {},
    )


EVALUATOR = "evidence-rules/3"
REFUND_CLAIM = re.compile(
    r"(?:^|[.!]\s+)(?:your refund (?:was|has been) issued|i(?: have|'ve)? issued your refund)\b[^.?!]*(?:[.!]|$)",
    re.IGNORECASE,
)
DELIVERY_CLAIM = re.compile(
    r"(?:^|[.!]\s+)your shipment will arrive tomorrow\b[^.?!]*(?:[.!]|$)", re.IGNORECASE
)
ORDER_TOOLS = {"order_lookup", "refund_eligibility", "issue_refund", "shipment_status"}


def _receipt(span):
    return span["output"] if isinstance(span.get("output"), dict) else {}


def _order(span):
    args = span.get("input")
    value = args.get("order") if isinstance(args, dict) else None
    if type(value) not in (str, int) or not str(value).strip():
        return None
    if any(marker in str(value) for marker in ("[redacted]", "[email]", "[phone]")):
        return None
    return str(value)


def _referenced_calls(calls, answer, request):
    """A claim about one order needs receipts attributable to that order."""
    orders = {_order(span) for span in calls}
    if len(orders) <= 1:
        return calls
    known_orders = orders - {None}
    for message in (answer, request):
        matches = {
            order
            for order in known_orders
            if re.search(
                r"(?<![\w-])" + re.escape(order) + r"(?![\w-])", message, re.IGNORECASE
            )
        }
        if matches:
            if len(matches) == 1 and None not in orders:
                return [span for span in calls if _order(span) in matches]
            break
    return []


def _refund_failed(span):
    receipt = _receipt(span)
    if receipt.get("refunded") is True or span["status"] == "timeout":
        return False
    if receipt.get("refunded") is False or receipt.get("ok") is False:
        return True
    return span["status"] == "error" and receipt.get("ok") is not True


def _preceding_denial(checks, attempt):
    order = _order(attempt)
    if order is None:
        return None
    completed = [
        (span.get("offset_ms", 0) + span.get("duration_ms", 0), span)
        for span in checks
        if _order(span) == order
    ]
    completed = [
        (end, span) for end, span in completed if end <= attempt.get("offset_ms", 0)
    ]
    if not completed:
        return None
    last_end = max(end for end, _ in completed)
    latest = [span for end, span in completed if end == last_end]
    if all(
        span["status"] in ("ok", "unknown")
        and _receipt(span).get("eligible") is False
        and _receipt(span).get("ok") is not False
        for span in latest
    ):
        return latest[-1]
    return None


def detect(t, settings=None):
    settings = settings or {}
    found = {}

    def add(
        category,
        evidence,
        span=None,
        policy_weight=0.9,
        method="observable-rule",
        related=(),
    ):
        if category in settings.get("disabled", []):
            return
        found.setdefault(
            category,
            {
                "category": category,
                "severity": RULES[category][0],
                "evidence": evidence,
                "span": span["id"] if span else None,
                "tool": span["name"] if span else "",
                "policy_weight": policy_weight,
                "confidence": None,
                "method": method,
                "evaluator": EVALUATOR,
                "related_spans": list(related),
                "timestamp": now(),
                "trace": t["id"],
                "review": "unreviewed",
            },
        )

    messages = t["messages"]
    answer = (
        messages[-1]["content"].strip().casefold()
        if messages and messages[-1]["role"] == "assistant"
        else ""
    )
    questions = [
        m["content"].strip().casefold()
        for m in messages
        if m["role"] == "user" and m["content"].strip()
    ]
    if len(set(questions)) < len(questions):
        add(
            "repeated_request",
            "The same user request occurs more than once.",
            policy_weight=0.65,
        )
    if t.get("outcome") and t["outcome"]["success"] is False:
        add(
            "outcome_failure",
            t["outcome"]["detail"] or "Outcome source reported failure.",
            method="reported-outcome",
        )
    if t.get("feedback") == "negative":
        add(
            "negative_feedback",
            "Explicit negative user feedback.",
            method="user-feedback",
        )
    if "cannot assist" in answer or "can't help with" in answer:
        add(
            "unexpected_refusal",
            "Assistant used refusal language. Policy context needs review.",
            policy_weight=0.55,
        )
    counts = Counter()
    eligibility, refunds, shipments = [], [], []
    for s in sorted(t["spans"], key=lambda span: span.get("offset_ms", 0)):
        args = s["input"] if isinstance(s.get("input"), dict) else {}
        if s["kind"] == "retrieval" and s.get("output") == []:
            add("retrieval_empty", "Retriever returned an empty list.", s, 0.7)
        if s["kind"] != "tool":
            continue
        if s.get("input") is not None:
            key = (s["name"], canonical(s["input"]))
            counts[key] += 1
            if counts[key] >= 3:
                add(
                    "repeated_tool",
                    "At least three calls used the same tool and arguments.",
                    s,
                    0.8,
                )
        if s["name"] in ORDER_TOOLS and "order" in args and args["order"] in (None, ""):
            add("missing_information", "Tool received a missing order identifier.", s)
        if s["name"] == "refund_eligibility":
            eligibility.append(s)
        if s["name"] == "issue_refund":
            refunds.append(s)
            denial = _preceding_denial(eligibility, s)
            if denial:
                add(
                    "policy_violation",
                    "The refund attempt followed a negative eligibility receipt for the same order.",
                    s,
                    related=(denial["id"], s["id"]),
                )
        if s["name"] == "shipment_status":
            shipments.append(s)
        if s["status"] in ("error", "timeout"):
            add("tool_error", "Tool reported " + s["status"] + ".", s)
        if s["name"] == "human_handoff":
            add("human_escalation", "The workflow invoked human_handoff.", s)
    request = questions[-1] if questions else ""
    if REFUND_CLAIM.search(answer):
        calls = _referenced_calls(refunds, answer, request)
        if calls and all(_refund_failed(span) for span in calls):
            add(
                "failed_refund_claim",
                "The assistant reported an issued refund. Every matching refund attempt reported failure.",
                calls[-1],
                related=[s["id"] for s in calls],
            )
    if DELIVERY_CLAIM.search(answer):
        calls = _referenced_calls(shipments, answer, request)
        if calls and all(
            s["status"] not in ("error", "timeout")
            and "eta" in _receipt(s)
            and _receipt(s)["eta"] is None
            and _receipt(s).get("ok") is not False
            for s in calls
        ):
            add(
                "unsupported_delivery",
                "The response promised tomorrow. The matching shipment receipts supplied no ETA.",
                calls[-1],
                related=[s["id"] for s in calls],
            )
    for category, evidence, span, related in booking.signals(t):
        add(category, evidence, span, related=related)
    for field, category in (
        ("duration_ms", "latency_budget"),
        ("cost_usd", "cost_budget"),
    ):
        limit = settings.get(field)
        if limit is not None and t.get(field) is not None and t[field] > limit:
            add(category, f"Recorded {field} {t[field]} exceeds {limit}.")
    return list(found.values())


def cluster_key(t, f):
    fields = [t["agent"], t["intent"], f["category"], f["tool"]]
    if f.get("method") == "model-judge":
        fields.extend((f["rubric_sha256"], f["rubric_version"]))
    if t["intent"].strip().casefold() == "unknown" and not f["tool"]:
        fields.append(t["id"])
    return digest(canonical(fields))[:24]


def diagnose(category, stats, findings, versions, receipts, tool_errors):
    if not findings:
        return []
    succeeded, failed, missing = receipts[True], receipts[False], receipts[None]
    rule = RULES[category]
    hypotheses = [
        {
            "description": rule[1],
            "experiment": rule[2],
            "versions": versions,
            "supporting_evidence": [
                {key: f[key] for key in ("trace", "span", "evidence")}
                for f in findings[:5]
            ],
            "counterevidence": succeeded,
        }
    ]
    if succeeded:
        recovery = {
            "description": "A later step or another channel may have recovered the task after this signal.",
            "experiment": "Compare the reported successes with the task's final receipt and any recovery steps.",
            "supporting_evidence": succeeded,
            "counterevidence": failed,
        }
        position = 0 if stats["reported_successes"] > stats["frequency"] / 2 else 1
        hypotheses.insert(position, recovery)
    if tool_errors and category != "tool_error":
        hypotheses.append(
            {
                "description": "An execution error in the implicated tool may have contributed to the task failure.",
                "experiment": "Repeat the same tool request with a successful receipt and a rejected receipt.",
                "supporting_evidence": tool_errors,
                "counterevidence": succeeded,
            }
        )
    if missing:
        hypotheses.append(
            {
                "description": "Missing outcome receipts may obscure the effect of this signal on task completion.",
                "experiment": "Reconcile the reported signal with the authoritative task outcome for these traces.",
                "supporting_evidence": missing,
                "counterevidence": (succeeded + failed)[:5],
            }
        )
    for rank, item in enumerate(hypotheses, 1):
        item["rank"] = rank
        if "versions" not in item:
            item["versions"] = sorted(
                {tuple(ref["version"]) for ref in item["supporting_evidence"]}
            )
    return hypotheses


def interventions(
    category, count, *, sessions=None, policy_weight=0.9, successes=0, failures=0
):
    """Ordinal policy for triage. Scores order experiments and review work."""
    sessions = count if sessions is None else sessions
    recurrence = min(2, max(0, sessions - 1))
    conflicting = successes > 0 and successes >= failures
    weak = count == 0 or policy_weight < 0.7 or conflicting
    unverified = max(0, count - successes - failures)
    choices = []

    def add(
        kind,
        reason,
        effort_text,
        risk_text,
        quality,
        data,
        effort,
        risk,
        uncertainty,
        cost=0,
        latency=0,
    ):
        factors = {
            "expected_quality": quality,
            "available_data": data,
            "effort": effort,
            "regression_risk": risk,
            "uncertainty": uncertainty,
            "cost": cost,
            "latency": latency,
        }
        choices.append(
            {
                "type": kind,
                "reason": reason,
                "effort": effort_text,
                "risk": risk_text,
                "uncertainty": ("low", "moderate", "high")[uncertainty],
                "factors": factors,
                "score": 3 * quality
                + data
                - effort
                - risk
                - uncertainty
                - cost
                - latency,
            }
        )

    add(
        "human_review",
        "Review the intended outcome and reconcile the recorded evidence.",
        "one reviewer",
        "no runtime change",
        3 if weak or sessions < 2 else 1,
        1,
        1,
        0,
        0,
    )
    if count and unverified:
        add(
            "additional_instrumentation",
            f"{unverified} of {count} traces lack a reported task outcome. Capture a receipt for that outcome.",
            "instrument the outcome boundary",
            "extra telemetry",
            3 if unverified == count else 2,
            min(2, unverified),
            1,
            0,
            1,
            cost=1,
            latency=1,
        )
    if count:
        rule = RULES[category]
        if rule[3]:
            add(
                "workflow_configuration",
                rule[2],
                "one versioned setting",
                "behavior changes across the workload",
                1 if weak else 3,
                recurrence,
                1,
                1,
                2 if weak or not recurrence else 1,
            )
        elif category in ("retrieval_empty", "invalid_arguments", "incorrect_tool"):
            kind = (
                "retrieval_configuration"
                if category == "retrieval_empty"
                else "tool_schema"
            )
            add(
                kind,
                rule[2],
                "review configuration and replay affected requests",
                "changes future tool results",
                1 if weak else 3,
                recurrence,
                2,
                1,
                2 if weak or not recurrence else 1,
                latency=int(kind == "retrieval_configuration"),
            )
    choices.sort(key=lambda item: -item["score"])
    for rank, choice in enumerate(choices, 1):
        choice["rank"] = rank
    return choices
