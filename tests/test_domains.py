import json
import subprocess

import pytest
from pydantic import ValidationError

from secondpass.db import ROOT, canonical, connection, migrate
from secondpass.evaluation import compare, decide, evaluate, launch, snapshot
from secondpass.intelligence import detect
from secondpass.schema import Trace
from secondpass.store import export_training, issue_list, training_row
from secondpass.support import baseline, cases, run, score
from secondpass.training import prepare


@pytest.mark.parametrize("case", cases(), ids=lambda x: x["id"])
def test_fixture_detection_and_oracle(case):
    trace = Trace.model_validate(run(case, baseline())).model_dump()
    findings = detect(trace)
    categories = {f["category"] for f in findings}
    if case["label"]:
        assert case["label"] in categories
        assert not score(trace, case)["passed"]
    else:
        assert not findings
        assert score(trace, case)["passed"]
    assert all(f["trace"] == trace["id"] and f["evidence"] for f in findings)


def test_abstention_and_thresholds():
    t = Trace(id="a", session="b", agent="agent").model_dump()
    assert detect(t) == []
    t["duration_ms"] = 150
    assert detect(t, {"duration_ms": 100})[0]["category"] == "latency_budget"
    assert not detect(t, {"duration_ms": 100, "disabled": ["latency_budget"]})


@pytest.mark.parametrize(
    "kind", ["same_input", "same_group", "same_id", "missing_partition"]
)
def test_leakage_rejected(workspace, kind):
    rows = cases()
    if kind == "same_input":
        rows[-1]["input"] = " " + rows[0]["input"].upper()
    elif kind == "same_group":
        rows[-1]["group"] = rows[0]["group"]
    elif kind == "same_id":
        rows[-1]["id"] = rows[0]["id"]
    else:
        rows = [r for r in rows if r["partition"] != "test"]
    with connection(workspace.path, write=True) as db, pytest.raises(ValueError):
        snapshot(db, workspace.keys["project"], rows)


def test_migration_idempotency(workspace):
    migrate(workspace.path)
    migrate(workspace.path)
    with connection(workspace.path) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM traces").fetchone()[0] == 18


def test_regression_gate_even_if_net_win():
    base = [{"passed": i < 2, "latency_ms": 1} for i in range(6)]
    trial = [{"passed": i > 0, "latency_ms": 1} for i in range(6)]
    metrics = compare(base, trial)
    assert (
        metrics["regressions"] == 1
        and metrics["candidate_pass"] > metrics["baseline_pass"]
    )
    assert not metrics["passes_gate"]


def test_harmful_config_and_reproducible_scores():
    rows = [r for r in cases() if r["partition"] == "dev"]
    first = evaluate(baseline(), rows)
    again = evaluate(baseline(), rows)
    assert [t["checks"] for t in first] == [t["checks"] for t in again]
    metrics = compare(first, evaluate(baseline() | {"refund_window_days": 0}, rows))
    assert metrics["regressions"] == 1 and not metrics["passes_gate"]


def test_experiment_review_budget_final_once_and_patch(workspace, tmp_path):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        i = next(
            r["id"] for r in issue_list(db, p) if r["category"] == "failed_refund_claim"
        )
        with pytest.raises(ValueError, match="Review"):
            launch(db, p, i, workspace.dataset, 100)
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE id=? AND project=?", (i, p)
        )
        with pytest.raises(ValueError, match="budget"):
            launch(db, p, i, workspace.dataset, 1)
        e = launch(db, p, i, workspace.dataset, 100)
        other = launch(db, p, i, workspace.dataset, 100)
        with pytest.raises(ValueError):
            decide(db, p, e, "approve")
        assert decide(db, p, e, "final") == "pending"
        with pytest.raises(ValueError, match="consumed"):
            decide(db, p, other, "final")
        assert decide(db, p, e, "approve") == "approved"
        r = json.loads(
            db.execute("SELECT report FROM experiments WHERE id=?", (e,)).fetchone()[0]
        )
        assert r["final"]["baseline_pass"] == 1 and r["final"]["candidate_pass"] == 2
        assert len(r["baseline_dev"]) == 6 and len(r["final_candidate"]) == 6
        artifact = tmp_path / "examples/customer-support/agent.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes((ROOT / "fixtures/baseline.json").read_bytes())
        subprocess.run(
            ["git", "apply", "-"], input=r["diff"], text=True, cwd=tmp_path, check=True
        )
        assert json.loads(artifact.read_text()) == r["candidate"]
        subprocess.run(
            ["git", "apply", "-R", "-"],
            input=r["diff"],
            text=True,
            cwd=tmp_path,
            check=True,
        )
        assert json.loads(artifact.read_text()) == r["baseline"]


def test_training_eligibility_and_preparation(workspace, tmp_path):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        assert export_training(db, p) == []
        with pytest.raises(ValueError, match="correction"):
            training_row(db, p, "case-101-run1", "", "Apache-2.0")
        training_row(
            db, p, "case-101-run1", "The refund could not be issued.", "Apache-2.0"
        )
        training_row(db, p, "case-106-run1", "", "Apache-2.0")
        training_row(db, p, "case-106-run2", "", "Apache-2.0")
        rows = export_training(db, p)
        assert len(rows) == 2
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(canonical(r) + "\n" for r in rows))
    (tmp_path / "config.json").write_text("{}")
    dataset, config = prepare(path, tmp_path)
    assert len(dataset) == config["examples"] == 2
    assert config["dataset_sha256"] and config["method"] == "sft-lora"


def test_span_cycles_and_unique_ids():
    for spans in (
        [{"id": "s", "parent": "s", "name": "x"}],
        [{"id": "s", "name": "x"}] * 2,
    ):
        with pytest.raises(ValidationError):
            Trace(id="one", session="s", agent="a", spans=spans)
