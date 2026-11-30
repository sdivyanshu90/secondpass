"""Durable scheduled development evaluations. Execute with an operator-owned timer."""

import argparse
import json
import time

from .db import (
    audit, canonical, connection, database, migrate, now, project_workload, uid,
)
from .evaluation import can_optimize, final_unavailability, launch, target_training


def schedule(db, project, cluster, dataset, interval_seconds, budget=1000):
    if type(interval_seconds) is not int or not 60 <= interval_seconds <= 365 * 86400:
        raise ValueError("Interval must be between one minute and one year")
    if type(budget) is not int or not 1 <= budget <= 10000:
        raise ValueError("Budget must be between 1 and 10000 fixture executions")
    issue = db.execute(
        "SELECT * FROM clusters WHERE project=? AND id=? AND status='reviewed'",
        (project, cluster),
    ).fetchone()
    if not issue:
        raise ValueError("Review the issue before scheduling evaluation")
    if not can_optimize(project_workload(db, project), issue):
        raise ValueError("This issue requires a workload-specific runner")
    data = db.execute(
        "SELECT body FROM datasets WHERE project=? AND id=?", (project, dataset)
    ).fetchone()
    if not data:
        raise ValueError("Unknown snapshot")
    rows = json.loads(data["body"])
    unavailable = final_unavailability(db, project, dataset, rows)
    if unavailable:
        raise ValueError(unavailable)
    if not target_training(rows, issue):
        raise ValueError("No labeled training examples for this category and intent")
    key = uid()
    db.execute(
        """INSERT INTO schedules(project,id,cluster,dataset,interval_seconds,budget,due)
                  VALUES(?,?,?,?,?,?,?)""",
        (project, key, cluster, dataset, interval_seconds, budget, now()),
    )
    audit(db, project, "schedule.created", key)
    return key


def tick(path):
    # BEGIN IMMEDIATE serializes the claim, experiment and next due time. A killed
    # worker leaves the occurrence due and SQLite rolls back its experiment.
    with connection(path, write=True) as db:
        job = db.execute(
            "SELECT * FROM schedules WHERE due<=? ORDER BY due,id LIMIT 1", (now(),)
        ).fetchone()
        if not job:
            return False
        project, key = job["project"], job["id"]
        experiment = error = None
        db.execute("SAVEPOINT scheduled_evaluation")
        try:
            experiment = launch(
                db, project, job["cluster"], job["dataset"], job["budget"]
            )
        except ValueError as exc:
            db.execute("ROLLBACK TO scheduled_evaluation")
            error = str(exc)
        db.execute("RELEASE scheduled_evaluation")
        db.execute(
            """UPDATE schedules SET due=?,last_run=COALESCE(?,last_run),last_error=?
                      WHERE project=? AND id=?""",
            (now() + job["interval_seconds"], experiment, error, project, key),
        )
        if error is None:
            audit(
                db,
                project,
                "schedule.ran",
                canonical({"schedule": key, "experiment": experiment}),
            )
        else:
            audit(
                db,
                project,
                "schedule.failed",
                canonical({"schedule": key, "error": error}),
            )
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once", action="store_true", help="Process at most one due schedule and exit"
    )
    args = parser.parse_args()
    path = database()
    migrate(path)
    while True:
        worked = tick(path)
        if args.once:
            return
        if not worked:
            time.sleep(5)


if __name__ == "__main__":
    main()
