"""Offline evaluation functions for recorded multi-turn traces and independent labels."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable

from pydantic import BaseModel, ValidationError

from .db import project_workload
from .intelligence import EVALUATOR, RULES, detect
from .schema import Trace
from .support import run, score
from .workloads import case_workload, fixtures


def final_answer(trace: Trace):
    if trace.messages and trace.messages[-1].role == "assistant":
        return trace.messages[-1].content
    return None


def exact_match(trace: Trace, expected: str | None):
    actual = final_answer(trace)
    return None if expected is None or actual is None else actual == expected


def structured(trace: Trace, schema: type[BaseModel]):
    answer = final_answer(trace)
    if answer is None:
        return None
    try:
        schema.model_validate_json(answer, strict=True)
    except ValidationError:
        return False
    return True


def tool_sequence(trace: Trace, expected: list[str] | None):
    if expected is None or not trace.spans:
        return None
    return [
        s.name
        for s in sorted(trace.spans, key=lambda s: s.offset_ms)
        if s.kind == "tool"
    ] == expected


def detector_assessment(trace: Trace, settings=None):
    """Return the shared rule findings and a positive, scored-negative or abstained assessment."""
    settings = settings or {}
    findings = detect(trace.model_dump(), settings)
    if findings:
        return findings, True
    enabled = RULES.keys() - set(settings.get("disabled", ()))
    if trace.outcome is not None and "outcome_failure" in enabled:
        return [], False
    if trace.feedback is not None and "negative_feedback" in enabled:
        return [], False
    for field, rule in (("duration_ms", "latency_budget"), ("cost_usd", "cost_budget")):
        if (
            rule in enabled
            and settings.get(field) is not None
            and getattr(trace, field) is not None
        ):
            return [], False
    complete_turn = bool(final_answer(trace)) and any(
        m.role == "user" and m.content.strip() for m in trace.messages
    )
    if (
        complete_turn
        and "tool_error" in enabled
        and any(
            s.kind == "tool" and s.status == "ok" and s.output is not None
            for s in trace.spans
        )
    ):
        return [], False
    return [], None


def _report(pairs):
    counts = Counter()
    for verdict, label in pairs:
        if type(label) is not bool or (
            verdict is not None and type(verdict) is not bool
        ):
            raise ValueError(
                "Use Boolean labels and Boolean or abstained (None) verdicts"
            )
        counts[(verdict, label)] += 1
    n = sum(counts.values())
    tp, fp, tn, fn = (
        counts[pair]
        for pair in ((True, True), (True, False), (False, False), (False, True))
    )
    abstained_positive = counts[None, True]
    abstained = abstained_positive + counts[None, False]
    return {
        "n": n,
        "true_positive": tp,
        "false_positive": fp,
        "true_negative": tn,
        "false_negative": fn,
        "abstained": abstained,
        "abstained_positive": abstained_positive,
        "coverage": (n - abstained) / n if n else None,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall_on_scored": tp / (tp + fn) if tp + fn else None,
        "recall_all_positives": tp / (tp + fn + abstained_positive)
        if tp + fn + abstained_positive
        else None,
    }


def labeled_report(
    traces: list[tuple[Trace, bool]], evaluator: Callable[[Trace], bool | None]
):
    """Treat True as a positive detection and None as an explicit abstention."""
    return _report((evaluator(trace), label) for trace, label in traces)


def fixture_detector_report(db, project, dataset):
    stored = db.execute(
        "SELECT body FROM datasets WHERE project=? AND id=?", (project, dataset)
    ).fetchone()
    if stored is None:
        raise KeyError("Dataset")
    workload = project_workload(db, project)
    run_case, score_case = run, score
    if workload != "support":
        module = fixtures(workload)
        run_case, score_case = module.run, module.score
    settings = json.loads(
        db.execute("SELECT settings FROM projects WHERE id=?", (project,)).fetchone()[0]
    )
    baseline = json.loads(
        db.execute(
            "SELECT body FROM artifacts WHERE project=? AND version=1", (project,)
        ).fetchone()[0]
    )
    assessments, positives, detected = [], Counter(), Counter()
    unlabeled = 0
    for case in json.loads(stored[0]):
        if case["partition"] not in ("train", "dev"):
            continue
        if case_workload(case) != workload:
            raise ValueError("Dataset workload differs from the project")
        trace = Trace.model_validate(run_case(case, baseline))
        findings, verdict = detector_assessment(trace, settings)
        assessments.append((verdict, not score_case(trace.model_dump(), case)["passed"]))
        label = case.get("label")
        if isinstance(label, str) and label in RULES:
            positives[label] += 1
            detected[label] += int(any(f["category"] == label for f in findings))
        elif "label" not in case or label is not None:
            unlabeled += 1
    return {
        "dataset": dataset,
        "workload": workload,
        "mode": "simulated fixture replay",
        "partitions": ["train", "dev"],
        "baseline_version": 1,
        "evaluator": EVALUATOR,
        "n": len(assessments),
        "unlabeled": unlabeled,
        "overall": _report(assessments),
        "categories": [
            {
                "category": label,
                "positives": positives[label],
                "detected": detected[label],
                "missed": positives[label] - detected[label],
            }
            for label in sorted(positives)
        ],
    }
