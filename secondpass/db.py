"""SQLite workspace, migration and credential boundaries."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).parent


def canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def now():
    return int(time.time())


def uid():
    return uuid.uuid4().hex


def database():
    return Path(os.getenv("SECONDPASS_DB", ".secondpass/workspace.sqlite3"))


@contextmanager
def connection(path=None, *, write=False):
    db = sqlite3.connect(path or database(), timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def migrate(path=None):
    path = Path(path or database())
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        # The rollback-to-WAL transition can return SQLITE_BUSY immediately
        # during concurrent first startup, even with SQLite's busy timeout.
        deadline = time.monotonic() + 10
        while True:
            try:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if (
                    code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.025)
        db.execute("BEGIN EXCLUSIVE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        files = sorted((ROOT / "migrations").glob("*.sql"))
        numbers = [int(f.name.split("_", 1)[0]) for f in files]
        if numbers != list(range(1, len(files) + 1)):
            raise ValueError("Workspace migration sequence contains a gap or duplicate")
        if version > len(files):
            raise ValueError("Workspace was created by a newer release")
        for index, file in enumerate(files, 1):
            if index > version:
                sql = ""
                for line in file.read_text().splitlines(keepends=True):
                    sql += line
                    if sqlite3.complete_statement(sql):
                        db.execute(sql)
                        sql = ""
                if sql.strip():
                    raise ValueError(f"Incomplete SQL in {file.name}")
                db.execute(f"PRAGMA user_version={index}")
        db.commit()
    finally:
        db.close()


def audit(db, project, action, subject, *, actor=None):
    if actor is None:
        db.execute(
            "INSERT INTO audit(project,at,action,subject) VALUES(?,?,?,?)",
            (project, now(), action, subject),
        )
    else:
        db.execute(
            "INSERT INTO audit(project,at,action,subject,actor) VALUES(?,?,?,?,?)",
            (project, now(), action, subject, actor),
        )


def issue_key(db, project, scope):
    token = "sp_" + secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO credentials VALUES (?,?,?)", (digest(token), project, scope)
    )
    return token


def issue_reviewer(db, project, name):
    from .schema import redact

    name = redact(name.strip())
    if not 1 <= len(name) <= 160:
        raise ValueError("Reviewer name must have 1 to 160 characters")
    project_workload(db, project)
    identifier = uid()
    token = "sp_" + secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO reviewers(project,id,name,digest) VALUES(?,?,?,?)",
        (project, identifier, name, digest(token)),
    )
    audit(db, project, "reviewer.issued", identifier)
    return {"id": identifier, "name": name, "review": token}


def revoke_reviewer(db, project, identifier):
    if not db.execute(
        "UPDATE reviewers SET revoked_at=? WHERE project=? AND id=? AND revoked_at IS NULL",
        (now(), project, identifier),
    ).rowcount:
        raise ValueError("Unknown or already revoked reviewer")
    audit(db, project, "reviewer.revoked", identifier)


def project_workload(db, project):
    cursor = db.execute("SELECT * FROM projects WHERE id=?", (project,))
    row = cursor.fetchone()
    if row is None:
        raise ValueError("Unknown project")
    # Earlier schemas contained only support projects.
    fields = dict(zip((column[0] for column in cursor.description), row))
    return fields.get("workload", "support")


def create_project(path, name, workload="support"):
    with connection(path, write=True) as db:
        return insert_project(db, name, workload)


def insert_project(db, name, workload="support"):
    """Create the project, its keys and its baseline in the caller's transaction."""
    from .schema import redact
    from .workloads import fixtures

    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 160:
        raise ValueError("Project name must have 1 to 160 characters")
    name = redact(name.strip())
    initial = fixtures(workload).baseline()
    project = uid()
    if workload == "support":
        db.execute("INSERT INTO projects(id,name) VALUES(?,?)", (project, name))
    else:
        db.execute(
            "INSERT INTO projects(id,name,workload) VALUES(?,?,?)", (project, name, workload)
        )
    keys = {scope: issue_key(db, project, scope) for scope in ("ingest", "review")}
    db.execute("INSERT INTO artifacts VALUES(?,1,?)", (project, canonical(initial)))
    audit(db, project, "project.created", project)
    return {"project": project, **keys}
