"""Durable scheduled development evaluations. Execute with an operator-owned timer."""

import argparse
import time

from .db import audit, canonical, connection, database, migrate, now, uid
from .evaluation import launch


def schedule(db, project, cluster, dataset, interval_seconds, budget=1000):
    if type(interval_seconds) is not int or not 60 <= interval_seconds <= 365 * 86400:
        raise ValueError("Interval must be between one minute and one year")
    if type(budget) is not int or not 1 <= budget <= 10000:
        raise ValueError("Budget must be between 1 and 10000 fixture executions")
    if not db.execute(
        "SELECT 1 FROM clusters WHERE project=? AND id=? AND status='reviewed'",
        (project, cluster),
    ).fetchone():
        raise ValueError("Review the issue before scheduling evaluation")
    if not db.execute(
        "SELECT 1 FROM datasets WHERE project=? AND id=?", (project, dataset)
    ).fetchone():
        raise ValueError("Unknown snapshot")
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
