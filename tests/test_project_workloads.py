import json
import sqlite3
import subprocess
import sys

import pytest

from secondpass import cli
from secondpass.db import ROOT, connection, create_project, digest, migrate, project_workload
from secondpass.study import run_study
from secondpass.workloads import AGENTS, fixtures


def cli_json(path, *args):
    result = subprocess.run(
        [sys.executable, "-m", "secondpass", "--db", str(path), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_v8_migration_preserves_existing_project_and_artifacts(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        for script in sorted((ROOT / "migrations").glob("*.sql")):
            if int(script.name[:3]) <= 8:
                db.executescript(script.read_text())
        db.execute("PRAGMA user_version=8")
    keys = create_project(path, "Pre-selector support")
    with connection(path, write=True) as db:
        assert project_workload(db, keys["project"]) == "support"
        first = db.execute("SELECT body FROM artifacts WHERE project=?", (keys["project"],)).fetchone()[0]
        custom = json.dumps(json.loads(first) | {"model_id": "existing-approved-model"}, indent=2)
        db.execute("INSERT INTO artifacts VALUES(?,2,?)", (keys["project"], custom))

    migrate(path)
    migrate(path)
    with connection(path) as db:
        assert project_workload(db, keys["project"]) == "support"
        assert db.execute("SELECT workload FROM projects").fetchone()[0] == "support"
        assert dict(db.execute("SELECT version,body FROM artifacts")) == {1: first, 2: custom}
        assert dict(db.execute("SELECT scope,digest FROM credentials")) == {
            "ingest": digest(keys["ingest"]),
            "review": digest(keys["review"]),
        }
        with pytest.raises(ValueError, match="Unknown project"):
            project_workload(db, "absent")


def test_init_selects_project_artifact_and_rejects_unknown_workload(tmp_path):
    path = tmp_path / "fresh.sqlite3"
    default = cli_json(path, "init", "--name", "No selector")["project"]
    selected = cli_json(path, "init", "--name", "Booking", "--workload", "booking")["project"]
    with pytest.raises(ValueError, match="Unknown fixture workload"):
        create_project(path, "Unavailable runner", workload="missing")
    assert cli_json(path, "artifact", default) == fixtures("support").baseline()
    assert cli_json(path, "artifact", selected) == fixtures("booking").baseline()
    with connection(path, write=True) as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM traces").fetchone()[0] == 0
        for key, workload in ((default, "support"), (selected, "booking")):
            assert project_workload(db, key) == workload
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE projects SET workload='missing' WHERE id=?", (selected,))


@pytest.mark.parametrize(
    "workload,source",
    [("support", "fictional-shop-oracle"), ("booking", "fictional-booking-oracle")],
)
def test_demo_uses_selected_runner_score_and_dataset(tmp_path, workload, source):
    path = tmp_path / "demo.sqlite3"
    project = cli_json(path, "demo", "--seed-only", "--workload", workload)["project"]
    runner = fixtures(workload)
    train = {case["id"]: case for case in runner.cases() if case["partition"] == "train"}
    with connection(path) as db:
        assert project_workload(db, project) == workload
        dataset = db.execute("SELECT id,body FROM datasets WHERE project=?", (project,)).fetchone()
        assert {row["id"] for row in json.loads(dataset["body"])} == {row["id"] for row in runner.cases()}
        assert db.execute("SELECT subject FROM audit WHERE project=? AND action='dataset.seeded'",
                          (project,)).fetchone()[0] == dataset["id"]
        traces = [json.loads(row[0]) for row in db.execute("SELECT body FROM traces WHERE project=?", (project,))]
    assert len(traces) == len(train) * 3
    for trace in traces:
        case_id, run_number = trace["id"].rsplit("-run", 1)
        assert run_number in ("1", "2", "3") and trace["agent"] == AGENTS[workload]
        scored = runner.score(trace, train[case_id])
        assert trace["outcome"]["source"] == source and trace["outcome"]["success"] is scored["passed"]
        assert trace["outcome"]["detail"] == "Fixture checks: " + json.dumps(scored["checks"], sort_keys=True)


def test_booking_project_cannot_start_support_provider_study(tmp_path):
    path = tmp_path / "booking.sqlite3"
    migrate(path)
    project = create_project(path, "Booking", workload="booking")["project"]
    with pytest.raises(ValueError, match="support project"):
        run_study(path, project, "unused", "unused", "fixture", "http://127.0.0.1:1/v1", None, 100)
    with connection(path) as db:
        assert not db.execute("SELECT 1 FROM experiments WHERE project=?", (project,)).fetchone()


def test_demo_seed_failure_rolls_back_project_creation(tmp_path, monkeypatch, capsys):
    path = tmp_path / "failed-demo.sqlite3"

    def fail_after_saving(db, project, trace):
        save_trace(db, project, trace)
        raise ValueError("Interrupted demo setup")

    save_trace = cli.save
    monkeypatch.setattr(cli, "save", fail_after_saving)
    with pytest.raises(ValueError, match="Interrupted demo setup"):
        cli.main(["--db", str(path), "demo", "--seed-only"])
    assert not capsys.readouterr().out
    with connection(path) as db:
        for table in ("projects", "credentials", "artifacts", "traces", "datasets", "audit"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
