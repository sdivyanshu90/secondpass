"""Track ownership of live studies without holding the workspace's SQLite writer lock."""

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .db import audit, canonical, database, now


@contextmanager
def study_lock(workspace, experiment):
    """A separate SQLite lock is released by the OS even if the study is killed."""
    workspace = Path(workspace or database()).resolve()
    directory = workspace.with_name(workspace.name + ".study-locks")
    directory.mkdir(mode=0o700, exist_ok=True)
    lock_path = directory / experiment
    lock = sqlite3.connect(lock_path, timeout=0, isolation_level=None)
    acquired = False
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
            acquired = True
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                raise
        yield acquired
    finally:
        lock.close()
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).warning("Could not remove a study lock file")


def save_progress(db, project, experiment, report, status=None):
    # Trace erasure may have removed evidence while the provider call was in flight.
    db.execute(
        """UPDATE experiments
           SET report=json_set(?, '$.evidence', json_extract(report, '$.evidence')),
               status=coalesce(?,status)
           WHERE project=? AND id=?""",
        (canonical(report), status, project, experiment),
    )


def interrupt_study(db, project, experiment, report, reason):
    report["interruption"] = reason
    report.setdefault("history", []).append({"status": "interrupted", "at": now()})
    save_progress(db, project, experiment, report, "interrupted")
    audit(db, project, "study.interrupted", experiment)


def recover_studies(db, path, project=None):
    for row in db.execute(
        """SELECT project,id,report FROM experiments
           WHERE status IN ('running','final-running')
             AND (? IS NULL OR project=?)""",
        (project, project),
    ).fetchall():
        with study_lock(path, row["id"]) as acquired:
            if acquired:
                interrupt_study(
                    db, row["project"], row["id"], json.loads(row["report"]), "process_exit"
                )
