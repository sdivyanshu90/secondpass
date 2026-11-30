"""Run an explicitly budgeted chat-endpoint study on bundled synthetic support cases."""

import argparse
import json
import math
import os
from pathlib import Path
from statistics import mean, pvariance

from .db import (
    audit,
    canonical,
    connection,
    database,
    digest,
    now,
    project_workload,
    uid,
)
from .evaluation import (
    SHARED_FINAL_ORACLE,
    case_identity,
    check_partitions,
    compare,
    observed_signals,
    patch,
    require_available_final,
    reserve_final,
    source_evidence,
    target_comparison,
)
from .intelligence import RULES
from .providers import DEFAULT_PROMPT, MAX_OUTPUT_TOKENS, live_turn, validate_endpoint
from .schema import redact
from .study_state import interrupt_study, study_lock
from .support import EVALUATOR_VERSION, cases, score


def measure(
    cases_to_run,
    config,
    endpoint,
    model,
    token,
    repeats,
    prices,
    report,
    output,
    checkpoint,
):
    for case in cases_to_run:
        trials = []
        result = case_identity(case) | {"trials": trials, "signals": []}
        output.append(result)
        for _ in range(repeats):
            report["attempted_calls"] += 1
            checkpoint()
            trace = live_turn(case, config, endpoint, model, token)
            report["completed_calls"] += 1
            inputs, outputs = trace.get("input_tokens"), trace.get("output_tokens")
            cost = None
            if prices is not None and inputs is not None and outputs is not None:
                cost = (inputs * prices[0] + outputs * prices[1]) / 1_000_000
            signals = observed_signals(trace)
            for signal in signals:
                if signal not in result["signals"]:
                    result["signals"].append(signal)
            trials.append(
                {
                    **score(trace, case),
                    "latency_ms": trace["duration_ms"],
                    "answer": trace["messages"][-1]["content"],
                    "input_tokens": inputs,
                    "output_tokens": outputs,
                    "estimated_cost_usd": cost,
                    "signals": signals,
                }
            )
        result.update(
            passed=all(t["passed"] for t in trials),
            checks={
                k: all(t["checks"][k] for t in trials) for k in trials[0]["checks"]
            },
            latency_ms=mean(t["latency_ms"] for t in trials),
            pass_variance=pvariance(int(t["passed"]) for t in trials),
        )


def _total(trials, key):
    values = [t[key] for t in trials]
    return sum(values) if all(v is not None for v in values) else None


def live_metrics(base, candidate, kind, minimum_success, target):
    if kind == "model-comparison":
        metrics = compare(base, candidate, require_improvement=False)
        if metrics["task_success"] < minimum_success:
            metrics["gate_reasons"].append(
                "Candidate fell below the configured task-success floor"
            )
    else:
        metrics = target_comparison(base, candidate, target)
    if any(metrics["check_regressions"].values()):
        metrics["gate_reasons"].append("Candidate lost a previously satisfied subcheck")
    metrics["passes_gate"] = not metrics["gate_reasons"]
    # Dollar estimates below require operator-supplied prices.
    metrics["inference_cost_usd"] = None
    for name, results in (("baseline", base), ("candidate", candidate)):
        trials = [t for r in results for t in r["trials"]]
        metrics[name + "_usage"] = {
            "calls": len(trials),
            "input_tokens": _total(trials, "input_tokens"),
            "output_tokens": _total(trials, "output_tokens"),
            "estimated_cost_usd": _total(trials, "estimated_cost_usd"),
            "mean_latency_ms": mean(t["latency_ms"] for t in trials),
        }
    return metrics


def _validate_prices(prices):
    if prices is not None and (
        len(prices) != 2
        or any(p < 0 or not math.isfinite(p * 2 * 10**12) for p in prices)
    ):
        raise ValueError(
            "Provide nonnegative input and output prices that yield finite costs"
        )


def _model_record(db, project, model):
    if (
        not isinstance(model, str)
        or not model.strip()
        or len(model) > 160
        or redact(model, pii=False) != model
    ):
        raise ValueError(
            "Provide a model ID of up to 160 characters without credentials"
        )
    row = db.execute(
        "SELECT * FROM models WHERE project=? AND id=?", (project, model)
    ).fetchone()
    if row is None:
        return {"id": model, "registered": False}
    record = dict(row)
    del record["project"]
    return record | {"registered": True}


def run_study(
    path,
    project,
    cluster,
    dataset,
    model,
    endpoint,
    token,
    budget,
    repeats=1,
    challenger=None,
    *,
    minimum_success=1.0,
    baseline_prices=None,
    challenger_prices=None,
):
    if type(repeats) is not int or not 1 <= repeats <= 5:
        raise ValueError("Choose 1 to 5 repetitions")
    if type(budget) is not int or budget < 1:
        raise ValueError("Set a positive inference call budget")
    if not 0 <= minimum_success <= 1 or (challenger is None and minimum_success != 1.0):
        raise ValueError("The challenger task-success floor must be between 0 and 1")
    if challenger is None and challenger_prices is not None:
        raise ValueError("Provide challenger prices only for a model comparison")
    _validate_prices(baseline_prices)
    _validate_prices(challenger_prices)
    url = validate_endpoint(endpoint)
    exp = uid()
    with study_lock(path, exp) as acquired:
        if not acquired:
            raise RuntimeError("Could not acquire ownership of the new study")
        return _run_study(
            path, project, cluster, dataset, model, endpoint, token, budget, repeats,
            challenger, minimum_success, baseline_prices, challenger_prices, exp,
            f"{url.scheme}://{url.netloc}",
        )


def _run_study(
    path, project, cluster, dataset, model, endpoint, token, budget, repeats,
    challenger, minimum_success, baseline_prices, challenger_prices, exp, endpoint_origin,
):
    with connection(path, write=True) as db:
        if project_workload(db, project) != "support":
            raise ValueError("Live-model studies require a support project")
        issue = db.execute(
            "SELECT * FROM clusters WHERE project=? AND id=? AND status='reviewed'",
            (project, cluster),
        ).fetchone()
        if not issue or issue["agent"] != "support-fixture":
            raise ValueError("Review a support-fixture issue first")
        rows = sorted(cases(), key=lambda r: r["id"])
        exists = db.execute(
            "SELECT 1 FROM datasets WHERE project=? AND id=?", (project, dataset)
        ).fetchone()
        if not exists or dataset != digest(canonical(rows)):
            raise ValueError(
                "Only the bundled synthetic dataset is authorized for this provider path"
            )
        check_partitions(db, project, rows)
        require_available_final(db, project, dataset, rows)
        target = {key: issue[key] for key in ("category", "intent", "tool")}
        training = [
            r
            for r in rows
            if r["partition"] == "train"
            and r["label"] == target["category"]
            and r["intent"] == target["intent"]
        ]
        development = [r for r in rows if r["partition"] == "dev"]
        held_out = [r for r in rows if r["partition"] == "test"]
        if not training:
            raise ValueError("No training labels match the reviewed category")
        evidence = source_evidence(db, project, cluster, target, training, held_out)
        required = 2 * repeats * (len(development) + len(held_out))
        if required > budget:
            raise ValueError(f"Study needs up to {required} inference calls")
        artifact = db.execute(
            "SELECT version,body FROM artifacts WHERE project=? ORDER BY version DESC LIMIT 1",
            (project,),
        ).fetchone()
        base = json.loads(artifact["body"])
        baseline_model = _model_record(db, project, base.get("model_id") or model)
        training_cases = []
        if challenger is not None:
            kind = "model-comparison"
            candidate_model = _model_record(db, project, challenger)
            if not candidate_model["registered"]:
                raise ValueError("Register the challenger with its provenance first")
            if challenger == baseline_model["id"]:
                raise ValueError("Choose a different challenger")
            candidate = base | {"model_id": challenger}
            candidate_prices = challenger_prices
        else:
            kind = "prompt-example-selection"
            example = training[0]
            training_cases.append(example["id"])
            candidate_model = baseline_model
            candidate_prices = baseline_prices
            prompt = (base.get("system_prompt") or DEFAULT_PROMPT) + (
                "\nReference response for a similar, verified tool result:\n"
                + canonical(
                    {
                        "request": example["input"],
                        "answer": example["expected"]["answer"],
                    }
                )
            )
            candidate = base | {
                "system_prompt": prompt,
                "model_id": baseline_model["id"],
            }
        report = {
            "mode": "live-model fixture replay",
            "runner": baseline_model["id"],
            "endpoint_origin": endpoint_origin,
            "optimizer": kind,
            "models": {"baseline": baseline_model, "candidate": candidate_model},
            "baseline": base,
            "candidate": candidate,
            "diff": patch(base, candidate),
            "dataset": dataset,
            "evaluator": EVALUATOR_VERSION,
            "hypothesis": RULES[issue["category"]][1],
            "baseline_version": artifact["version"],
            "target": target,
            "evidence": evidence,
            "training_cases": training_cases,
            "budget": budget,
            "planned_calls": required,
            "attempted_calls": 0,
            "completed_calls": 0,
            "repeats": repeats,
            "max_output_tokens_per_call": MAX_OUTPUT_TOKENS,
            "temperature": 0,
            "minimum_candidate_task_success": minimum_success
            if challenger is not None
            else None,
            "usd_per_million_input_output_tokens": {
                "baseline": baseline_prices,
                "candidate": candidate_prices,
            },
            "history": [{"status": "running", "at": now()}],
            "limitations": (
                "Synthetic exact-answer workload. Models generate replies to fixed sandbox tool receipts. "
                "Trials share cases. Cost estimates exclude serving, fallback, training and operational overhead. "
                "Production outcomes and model-directed tool selection require independent measurement."
            ),
        }
        db.execute(
            "INSERT INTO experiments VALUES(?,?,?,?,?,?,?,?)",
            (
                project,
                exp,
                cluster,
                dataset,
                artifact["version"],
                "running",
                now(),
                canonical(report),
            ),
        )
        audit(db, project, "study.started", exp)

    def checkpoint():
        # Reserve the attempt before network I/O; a process loss may leave it unanswered.
        with connection(path, write=True) as db:
            db.execute(
                "UPDATE experiments SET report=? WHERE project=? AND id=?",
                (canonical(report), project, exp),
            )

    def paired(partition, label):
        for name, config, prices in (
            ("baseline", base, baseline_prices),
            ("candidate", candidate, candidate_prices),
        ):
            results = report[label + "_" + name] = []
            measure(
                partition,
                config,
                endpoint,
                model,
                token,
                repeats,
                prices,
                report,
                results,
                checkpoint,
            )
        report[label] = live_metrics(
            report[label + "_baseline"],
            report[label + "_candidate"],
            kind,
            minimum_success,
            target,
        )
        return report[label]["passes_gate"]

    try:
        success = paired(development, "development")
        if success:
            with connection(path, write=True) as db:
                row = db.execute(
                    "SELECT * FROM experiments WHERE project=? AND id=?", (project, exp)
                ).fetchone()
                final_rows = reserve_final(db, project, row, exp)
                report["history"].append({"status": "final-running", "at": now()})
                db.execute(
                    "UPDATE experiments SET report=?,status='final-running' WHERE project=? AND id=?",
                    (canonical(report), project, exp),
                )
                audit(db, project, "study.candidate_locked", exp)
            success = paired(final_rows, "final")
            report["final"].update(SHARED_FINAL_ORACLE)
        status = "pending" if success else "failed"
        report["history"].append({"status": status, "at": now()})
    except BaseException as exc:
        # Never persist provider error bodies. A committed final reservation survives an interruption.
        with connection(path, write=True) as db:
            interrupt_study(db, project, exp, report, type(exc).__name__)
        raise
    with connection(path, write=True) as db:
        db.execute(
            "UPDATE experiments SET report=?,status=? WHERE project=? AND id=?",
            (canonical(report), status, project, exp),
        )
        audit(db, project, "study." + status, exp)
    return exp


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("project", "cluster", "dataset"):
        parser.add_argument(name)
    parser.add_argument("--db", type=Path, default=database())
    parser.add_argument("--call-budget", required=True, type=int)
    parser.add_argument("--repeats", default=1, type=int)
    parser.add_argument(
        "--challenger", help="Registered model served at the same endpoint"
    )
    parser.add_argument(
        "--minimum-success",
        type=float,
        default=1.0,
        help="Challenger task-success floor [0, 1]",
    )
    for name in ("baseline", "challenger"):
        parser.add_argument(
            f"--{name}-prices",
            type=float,
            nargs=2,
            metavar=("INPUT", "OUTPUT"),
            help="USD per million input and output tokens",
        )
    args = parser.parse_args(argv)
    if not os.getenv("MODEL_ID") or not os.getenv("MODEL_BASE_URL"):
        parser.error("Set MODEL_ID and MODEL_BASE_URL to opt into provider requests")
    try:
        experiment = run_study(
            args.db,
            args.project,
            args.cluster,
            args.dataset,
            os.environ["MODEL_ID"],
            os.environ["MODEL_BASE_URL"],
            os.getenv("MODEL_API_KEY"),
            args.call_budget,
            args.repeats,
            args.challenger,
            minimum_success=args.minimum_success,
            baseline_prices=args.baseline_prices,
            challenger_prices=args.challenger_prices,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(experiment)


if __name__ == "__main__":
    main()
