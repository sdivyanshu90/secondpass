"""Versioned sandbox datasets, bounded search, paired regression gates and patches."""

from __future__ import annotations

import difflib
import json
import math
from itertools import product
from statistics import mean
from unicodedata import normalize

from .db import audit, canonical, digest, now, uid
from .intelligence import RULES, detect
from .schema import private_id, redact
from .support import EVALUATOR_VERSION, REFUND_WINDOW_DAYS, REPLIES, run, score


def fingerprint(question):
    return digest(" ".join(normalize("NFKC", question).casefold().split()))


def _case_keys(row):
    return (
        ("case", private_id(row["id"])),
        ("group", private_id(row["group"])),
        ("order", private_id(row["world"]["order"])),
        ("input", fingerprint(redact(row["input"]))),
    )


def _reviewed_case(row):
    fields = {"id", "group", "partition", "input", "world", "expected", "intent"}
    if not isinstance(row, dict) or not fields <= row.keys():
        raise ValueError("Incomplete case")
    if row["partition"] not in ("train", "dev", "test") or row["intent"] not in (
        "refund",
        "lookup",
        "shipment",
    ):
        raise ValueError("Unknown partition or intent")
    for key, limit in (("id", 128), ("group", 128), ("input", 16000)):
        if (
            not isinstance(row[key], str)
            or not row[key].strip()
            or len(row[key]) > limit
        ):
            raise ValueError("Invalid example identifier or input")
    label = row.get("label")
    if label is not None and (not isinstance(label, str) or label not in RULES):
        raise ValueError("Unknown failure label")
    world, expected = row["world"], row["expected"]
    if (
        not isinstance(world, dict)
        or not isinstance(world.get("order"), str)
        or not world["order"].strip()
        or type(world.get("age_days")) is not int
        or world["age_days"] < 0
        or type(world.get("gateway_down")) is not bool
    ):
        raise ValueError("Invalid order fixture")
    known_tools = (
        "issue_refund",
        "order_lookup",
        "shipment_status",
        "refund_eligibility",
    )
    if (
        not isinstance(expected, dict)
        or expected.get("answer") not in REPLIES.values()
        or type(expected.get("refunded")) is not bool
        or not isinstance(expected.get("tools"), list)
        or not all(t in known_tools for t in expected["tools"])
    ):
        raise ValueError("Invalid reviewed expectation")
    return redact(row) | {
        "id": private_id(row["id"]),
        "group": private_id(row["group"]),
    }


def check_partitions(db, project, rows):
    assignments = {}
    for row in rows:
        for key in _case_keys(row):
            if key in assignments and (
                key[0] not in ("group", "order") or assignments[key] != row["partition"]
            ):
                raise ValueError(
                    "Duplicate example or session or order crossing partitions"
                )
            assignments[key] = row["partition"]
    if set(assignments.values()) != {"train", "dev", "test"}:
        raise ValueError("All three partitions are required")

    for (body,) in db.execute("SELECT body FROM datasets WHERE project=?", (project,)):
        for old in json.loads(body):
            if any(
                assignments.get(k, old["partition"]) != old["partition"]
                for k in _case_keys(old)
            ):
                raise ValueError(
                    "An existing snapshot assigns this case, input, session or order to a different partition"
                )


def snapshot(db, project, rows):
    from .store import protected_examples, training_overlaps

    if not isinstance(rows, list) or not 3 <= len(rows) <= 300:
        raise ValueError("Dataset requires 3 to 300 labeled cases")
    rows = [_reviewed_case(row) for row in rows]
    check_partitions(db, project, rows)
    protected = protected_examples(rows)
    grants = db.execute(
        """SELECT t.body FROM traces t JOIN training a ON (t.project,t.id)=(a.project,a.trace)
           WHERE t.project=?""",
        (project,),
    )
    if any(training_overlaps(json.loads(body), *protected) for (body,) in grants):
        raise ValueError("Protected partition overlaps an approved training input")

    body = canonical(sorted(rows, key=lambda r: r["id"]))
    version = digest(body)
    db.execute(
        "INSERT OR IGNORE INTO datasets VALUES(?,?,?,?)",
        (project, version, now(), body),
    )
    return version


def observed_signals(trace):
    return [
        {key: finding[key] for key in ("category", "span", "tool", "evaluator")}
        for finding in detect(trace)
    ]


def case_identity(row):
    return {
        "case": row["id"],
        "case_version": digest(canonical(row)),
        "group": row["group"],
        "intent": row["intent"],
        "label": row.get("label"),
    }


def evaluate(config, rows):
    results = []
    for row in rows:
        trace = run(row, config)
        results.append(
            {
                **case_identity(row),
                "signals": observed_signals(trace),
                **score(trace, row),
                "latency_ms": trace["duration_ms"],
            }
        )
    return results


def _paired(base, trial):
    if not base or len(base) != len(trial):
        raise ValueError("Paired evaluation requires matching examples")
    if all("case" not in row for rows in (base, trial) for row in rows):
        # Older positional summaries can still be inspected, but cannot certify a candidate.
        return list(zip(base, trial, strict=True)), False
    for rows in (base, trial):
        if any(not isinstance(row.get("case"), str) or not row["case"] for row in rows):
            raise ValueError("Every evaluation result requires a case identifier")
        if len({row["case"] for row in rows}) != len(rows):
            raise ValueError("Duplicate evaluation case identifier")
    by_case = {row["case"]: row for row in trial}
    if by_case.keys() != {row["case"] for row in base}:
        raise ValueError("Baseline and candidate evaluated different cases")
    pairs = [(row, by_case[row["case"]]) for row in base]
    for b, t in pairs:
        if any(b.get(key) != t.get(key) for key in ("case_version", "group", "intent")):
            raise ValueError(
                "Baseline and candidate evaluated different revisions or groups of the same case"
            )
    return pairs, True


def _wilson95(passed, n):
    if not n:
        return None
    p = passed / n
    z = 1.959963984540054
    denominator = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / denominator
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return [
        max(0, mid - spread) if passed else 0.0,
        min(1, mid + spread) if passed < n else 1.0,
    ]


def compare(base, trial, *, require_improvement=True, require_baseline_success=True):
    pairs, identified = _paired(base, trial)
    n = len(pairs)
    passed = sum(t["passed"] for _, t in pairs)
    successes = sum(b["passed"] for b, _ in pairs)
    wins = sum(not b["passed"] and t["passed"] for b, t in pairs)
    regressions = sum(b["passed"] and not t["passed"] for b, t in pairs)
    policy_checks = {
        "refund_effect",
        "refund_authorized",
        "refund_claim_supported",
        "delivery_claim_supported",
        "tool_arguments",
    }
    policy_regressions = 0
    check_regressions = {}
    for b, t in pairs:
        before, after = b.get("checks", {}), t.get("checks", {})
        if before.keys() != after.keys():
            raise ValueError("Baseline and candidate checks differ for a paired case")
        lost = {key for key in before if before[key] is True and after[key] is False}
        policy_regressions += bool(lost & policy_checks)
        for key in before:
            check_regressions[key] = check_regressions.get(key, 0) + (key in lost)
    reasons = []
    if not identified:
        reasons.append("Case identities unavailable for pairing")
    if require_baseline_success and not successes:
        reasons.append("No baseline success available to check for regressions")
    if require_improvement and passed <= successes:
        reasons.append("Candidate did not improve total successes")
    if regressions:
        reasons.append("Candidate lost a previously successful case")
    if policy_regressions:
        reasons.append("Candidate regressed on a tool or business policy check")
    return {
        "n": n,
        "baseline_pass": successes,
        "candidate_pass": passed,
        "groups": len({r["group"] for r in base})
        if all("group" in r for r in base)
        else None,
        "improvements": wins,
        "regressions": regressions,
        "success_rate_delta": (passed - successes) / n,
        "baseline_task_success": successes / n,
        "task_success": passed / n,
        "failure_rate": (n - passed) / n,
        "regression_rate": regressions / successes if successes else None,
        "baseline_wilson95": _wilson95(successes, n),
        "candidate_wilson95": _wilson95(passed, n),
        "regression_wilson95": _wilson95(regressions, successes),
        "baseline_mean_latency_ms": mean(b["latency_ms"] for b, _ in pairs),
        "candidate_mean_latency_ms": mean(t["latency_ms"] for _, t in pairs),
        "latency_delta_ms": mean(t["latency_ms"] - b["latency_ms"] for b, t in pairs),
        "inference_cost_usd": 0,
        "policy_regressions": policy_regressions,
        "check_regressions": check_regressions,
        "passes_gate": not reasons,
        "gate_reasons": reasons,
    }


def patch(base, candidate):
    def lines(value):
        return (json.dumps(value, indent=2, sort_keys=True) + "\n").splitlines(
            keepends=True
        )

    name = "examples/customer-support/agent.json"
    return "".join(
        difflib.unified_diff(lines(base), lines(candidate), "a/" + name, "b/" + name)
    )


def source_evidence(db, project, issue, target, training, held_out):
    from .store import protected_examples, training_overlaps

    protected_groups, protected_inputs = protected_examples(held_out)
    for (body,) in db.execute("SELECT body FROM datasets WHERE project=?", (project,)):
        groups, inputs = protected_examples(
            r for r in json.loads(body) if r["partition"] == "test"
        )
        protected_groups.update(groups)
        protected_inputs.update(inputs)
    by_input = {fingerprint(r["input"]): r["id"] for r in training}
    rows = db.execute(
        """SELECT f.body,t.body FROM findings f JOIN traces t ON (f.project,f.trace)=(t.project,t.id)
           WHERE f.project=? AND f.cluster=? ORDER BY f.trace""",
        (project, issue),
    )
    evidence = []
    for finding_body, trace_body in rows:
        finding, trace = json.loads(finding_body), json.loads(trace_body)
        if (
            finding["category"] != target["category"]
            or finding["tool"] != target["tool"]
            or trace["intent"] != target["intent"]
            or training_overlaps(trace, protected_groups, protected_inputs)
        ):
            continue
        matched = {
            by_input[key]
            for message in trace["messages"]
            if message["role"] == "user"
            and (key := fingerprint(redact(message["content"]))) in by_input
        }
        evidence.append(
            finding
            | {
                "review": "reviewed",
                "matching_training_cases": sorted(matched),
                "agent_version": trace["version"],
                "model": trace["model"],
                "prompt_version": trace["prompt_version"],
            }
        )
        if len(evidence) == 20:
            break
    if not evidence:
        raise ValueError(
            "Reviewed issue needs supporting trace evidence outside the held-out partition"
        )
    return evidence


def _shows_issue(result, target):
    return result["intent"] == target["intent"] and any(
        s["category"] == target["category"] and s["tool"] == target["tool"]
        for s in result["signals"]
    )


def target_comparison(base, trial, target, *, require_baseline_success=True):
    metrics = compare(base, trial, require_baseline_success=require_baseline_success)
    failures = {r["case"] for r in base if not r["passed"] and _shows_issue(r, target)}
    repaired = sorted(
        r["case"]
        for r in trial
        if r["case"] in failures and r["passed"] and not _shows_issue(r, target)
    )
    metrics.update(target_baseline_failures=sorted(failures), target_repairs=repaired)
    if not repaired:
        metrics["gate_reasons"].append(
            "No reproduced target failure was repaired in this partition"
        )
        metrics["passes_gate"] = False
    return metrics


def launch(db, project, issue, dataset, budget):
    cluster = db.execute(
        "SELECT * FROM clusters WHERE project=? AND id=?", (project, issue)
    ).fetchone()
    if not cluster or cluster["status"] != "reviewed":
        raise ValueError("Review the issue before launching an experiment")
    space = RULES[cluster["category"]][3]
    if cluster["agent"] != "support-fixture" or not space:
        raise ValueError("This issue requires a workload-specific runner")
    if db.execute(
        "SELECT 1 FROM final_checks WHERE project=? AND dataset=?", (project, dataset)
    ).fetchone():
        raise ValueError("This snapshot has already had a final check")
    data = db.execute(
        "SELECT body FROM datasets WHERE project=? AND id=?", (project, dataset)
    ).fetchone()
    if not data:
        raise ValueError("Choose an existing dataset")
    rows = json.loads(data[0])
    check_partitions(db, project, rows)
    target = {key: cluster[key] for key in ("category", "intent", "tool")}
    train = [
        r
        for r in rows
        if r["partition"] == "train"
        and r.get("label") == target["category"]
        and r["intent"] == target["intent"]
    ]
    dev = [r for r in rows if r["partition"] == "dev"]
    # Test keys are used only to exclude source evidence and reserve the execution budget.
    held_out = [r for r in rows if r["partition"] == "test"]
    if not train:
        raise ValueError("No labeled training examples for this category and intent")
    evidence = source_evidence(db, project, issue, target, train, held_out)
    artifact = db.execute(
        "SELECT * FROM artifacts WHERE project=? ORDER BY version DESC LIMIT 1",
        (project,),
    ).fetchone()
    base = json.loads(artifact["body"])
    configs = [
        base | dict(zip(space, values, strict=True))
        for values in product(*space.values())
    ]
    development_executions = (len(configs) + 1) * (len(train) + len(dev))
    required = development_executions + 2 * len(held_out)
    if type(budget) is not int or required > budget:
        raise ValueError(
            f"Evaluation budget requires at least {required} fixture executions"
        )
    baseline_train = evaluate(base, train)
    if not any(not r["passed"] and _shows_issue(r, target) for r in baseline_train):
        raise ValueError(
            "Labeled training examples do not reproduce the reviewed failure at this baseline"
        )
    baseline_dev = evaluate(base, dev)
    trials = []
    for config in configs:
        tr, dv = evaluate(config, train), evaluate(config, dev)
        training = target_comparison(
            baseline_train, tr, target, require_baseline_success=False
        )
        metrics = target_comparison(baseline_dev, dv, target)
        if not training["target_repairs"]:
            metrics["gate_reasons"].append(
                "Candidate did not repair a labeled training failure"
            )
        if training["regressions"] or training["policy_regressions"]:
            metrics["gate_reasons"].append("Candidate regressed on a training case")
        window = config["refund_window_days"]
        if window != base["refund_window_days"] and window != REFUND_WINDOW_DAYS:
            metrics["gate_reasons"].append(
                f"Changed refund window must match the shop's {REFUND_WINDOW_DAYS}-day policy"
            )
        metrics["passes_gate"] = not metrics["gate_reasons"]
        trials.append(
            {
                "config": config,
                "train": tr,
                "dev": dv,
                "training": training,
                "metrics": metrics,
            }
        )
    selected = max(
        range(len(trials)),
        key=lambda i: (
            trials[i]["metrics"]["passes_gate"],
            len(trials[i]["training"]["target_repairs"]),
            trials[i]["metrics"]["candidate_pass"],
        ),
    )
    best = trials[selected]
    candidate = best["config"]
    exp = uid()
    status = "locked" if best["metrics"]["passes_gate"] else "failed"
    report = {
        "mode": "simulated fixture replay",
        "runner": "support-simulator-v1",
        "optimizer": "bounded-grid/2",
        "optimizer_configuration": {"search_space": space, "repeats": 1},
        "evaluator": EVALUATOR_VERSION,
        "dataset": dataset,
        "target": target,
        "evidence": evidence,
        "hypothesis": RULES[cluster["category"]][1],
        "baseline_version": artifact["version"],
        "baseline": base,
        "baseline_train": baseline_train,
        "baseline_dev": baseline_dev,
        "training_cases": [r["id"] for r in train],
        "trials": trials,
        "selected_trial": selected,
        "candidate": candidate,
        "development": best["metrics"],
        "budget": budget,
        "executions": development_executions,
        "planned_executions_including_final": required,
        "diff": patch(base, candidate),
        "history": [{"status": status, "at": now()}],
        "limitations": (
            "Synthetic fixtures, one deterministic run per case. Latency measures local Python execution. "
            "Wilson intervals assume independent cases. Curated fixtures cannot establish production impact."
        ),
    }
    db.execute(
        "INSERT INTO experiments VALUES(?,?,?,?,?,?,?,?)",
        (
            project,
            exp,
            issue,
            dataset,
            artifact["version"],
            status,
            now(),
            canonical(report),
        ),
    )
    audit(db, project, "experiment." + status, exp)
    return exp


def reserve_final(db, project, row, experiment):
    if row["project"] != project or row["id"] != experiment:
        raise ValueError("Final check must use the experiment's project and snapshot")
    current = db.execute(
        "SELECT max(version) FROM artifacts WHERE project=?", (project,)
    ).fetchone()[0]
    if current != row["baseline"]:
        raise ValueError("Baseline changed. Start a new experiment.")
    data = db.execute(
        "SELECT body FROM datasets WHERE project=? AND id=?", (project, row["dataset"])
    ).fetchone()
    rows = json.loads(data[0])
    check_partitions(db, project, rows)
    cases = [r for r in rows if r["partition"] == "test"]
    if db.execute(
        "SELECT 1 FROM final_checks WHERE project=? AND dataset=?",
        (project, row["dataset"]),
    ).fetchone():
        raise ValueError("Final partition already consumed")
    # Snapshot content can evolve; case identities, groups and equivalent requests are still spent.
    keys = {key for case in cases for key in _case_keys(case)}
    history = db.execute(
        """SELECT d.body FROM final_checks f JOIN datasets d ON (f.project,f.dataset)=(d.project,d.id)
           WHERE f.project=?""",
        (project,),
    )
    for (body,) in history:
        if any(
            key in keys
            for case in json.loads(body)
            if case["partition"] == "test"
            for key in _case_keys(case)
        ):
            raise ValueError("Held-out examples overlap a previous final check")
    db.execute(
        "INSERT INTO final_checks VALUES(?,?,?)", (project, row["dataset"], experiment)
    )
    return cases


def decide(db, project, experiment, action):
    row = db.execute(
        "SELECT * FROM experiments WHERE project=? AND id=?", (project, experiment)
    ).fetchone()
    if not row:
        raise ValueError("Unknown experiment")
    report = json.loads(row["report"])
    if (
        action in ("final", "approve")
        and report["mode"] == "simulated fixture replay"
        and report["evaluator"] != EVALUATOR_VERSION
    ):
        raise ValueError(
            "This experiment used an older fixture scorer. Start a new experiment."
        )
    if action == "final" and row["status"] == "locked":
        if report["mode"] != "simulated fixture replay":
            raise ValueError(
                "Live-model final checks require the explicit local operator command"
            )
        cases = reserve_final(db, project, row, experiment)
        base, candidate = (
            evaluate(report["baseline"], cases),
            evaluate(report["candidate"], cases),
        )
        report["final"] = target_comparison(base, candidate, report["target"])
        report["executions"] += 2 * len(cases)
        report["final_baseline"], report["final_candidate"] = base, candidate
        status = "pending" if report["final"]["passes_gate"] else "failed"
    elif action == "approve" and row["status"] == "pending":
        current = db.execute(
            "SELECT max(version) FROM artifacts WHERE project=?", (project,)
        ).fetchone()[0]
        if current != row["baseline"]:
            raise ValueError("Baseline changed. Start a new experiment.")
        db.execute(
            "INSERT INTO artifacts VALUES(?,?,?)",
            (project, current + 1, canonical(report["candidate"])),
        )
        report["approved_version"] = current + 1
        status = "approved"
    elif action == "reject" and row["status"] in ("locked", "pending"):
        status = "rejected"
    else:
        raise ValueError("Invalid experiment transition")
    report.setdefault("history", []).append({"status": status, "at": now()})
    db.execute(
        "UPDATE experiments SET report=?,status=? WHERE project=? AND id=?",
        (canonical(report), status, project, experiment),
    )
    audit(db, project, "experiment." + status, experiment)
    return status
