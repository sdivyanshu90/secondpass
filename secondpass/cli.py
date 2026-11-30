import argparse
import json
from pathlib import Path

from .db import (
    audit, connection, database, insert_project, issue_key, issue_reviewer, migrate,
    project_workload, revoke_reviewer,
)
from .evaluation import snapshot
from .schema import Trace
from .store import save
from .workloads import AGENTS, fixtures


def seed(db, project):
    workload = project_workload(db, project)
    runner = fixtures(workload)
    rows = runner.cases()
    config = runner.baseline()
    version = snapshot(db, project, rows)
    source = {"support": "fictional-shop-oracle", "booking": "fictional-booking-oracle"}[workload]
    # Production-style sample sessions are separate from the evaluator's dev and test cases.
    for i in range(3):
        for case in (r for r in rows if r["partition"] == "train"):
            t = runner.run(case, config)
            result = runner.score(t, case)
            t["id"] += f"-run{i + 1}"
            t["session"] += f"-run{i + 1}"
            t["conversation"] = t["session"]
            t["outcome"] = {
                "source": source,
                "success": result["passed"],
                "detail": "Fixture checks: "
                + json.dumps(result["checks"], sort_keys=True),
            }
            save(db, project, Trace.model_validate(t))
    audit(db, project, "dataset.seeded", version)
    return version


def main(argv=None):
    parser = argparse.ArgumentParser(prog="secondpass")
    parser.add_argument("--db", type=Path, default=database())
    cmds = parser.add_subparsers(dest="cmd", required=True)
    init = cmds.add_parser("init", help="Create a project and issue keys once")
    init.add_argument("--name", default="My project")
    demo = cmds.add_parser(
        "demo", help="Create a separate seeded project and start the workbench"
    )
    for p in (init, demo):
        p.add_argument("--workload", choices=tuple(AGENTS), default="support",
                       help="Select the fixture runner and initial project artifact (default: support)")
    demo.add_argument(
        "--seed-only",
        action="store_true",
        help="Create the sample project without starting a server",
    )
    serve = cmds.add_parser("serve")
    for p in (demo, serve):
        p.add_argument("--port", type=int, default=8040)
        p.add_argument("--host", default="127.0.0.1")
    purge = cmds.add_parser(
        "delete-project", help="Permanently remove one project and its stored artifacts"
    )
    purge.add_argument("project")
    purge.add_argument(
        "--confirm", required=True, help="Repeat the project ID to confirm deletion"
    )
    key = cmds.add_parser("rotate-key")
    key.add_argument("project")
    key.add_argument("scope", choices=["ingest", "review"])
    reviewers = cmds.add_parser("reviewers", help="List a project's named reviewers")
    reviewers.add_argument("project")
    issue = cmds.add_parser("issue-reviewer", help="Issue an individual review credential")
    issue.add_argument("project")
    issue.add_argument("name")
    revoke = cmds.add_parser("revoke-reviewer", help="Revoke an individual review credential")
    revoke.add_argument("project")
    revoke.add_argument("reviewer")
    artifact = cmds.add_parser(
        "artifact",
        help="Print the approved project configuration for an artifact version",
    )
    artifact.add_argument("project")
    artifact.add_argument(
        "--version", type=int, help="Defaults to latest approved version"
    )
    load = cmds.add_parser("dataset")
    load.add_argument("project")
    load.add_argument("path", type=Path, help="Reviewed JSON cases for the project's workload")
    for name in ("prune", "projects", "migrate"):
        cmds.add_parser(name)
    args = parser.parse_args(argv)
    migrate(args.db)
    if args.cmd in ("init", "demo"):
        demo_names = {"support": "Parcel Support", "booking": "Office Booking"}
        name = args.name if args.cmd == "init" else demo_names[args.workload]
        with connection(args.db, write=True) as db:
            credentials = insert_project(db, name, args.workload)
            if args.cmd == "demo":
                seed(db, credentials["project"])
        print(json.dumps(credentials, indent=2), flush=True)
    if args.cmd == "serve" or (args.cmd == "demo" and not args.seed_only):
        import uvicorn

        from .api import create_app

        uvicorn.run(
            create_app(args.db),
            host=args.host,
            port=args.port,
            access_log=False,
            limit_concurrency=64,
        )
    elif args.cmd == "projects":
        with connection(args.db) as db:
            for r in db.execute("SELECT id,name FROM projects"):
                print(r["id"], r["name"])
    elif args.cmd == "delete-project":
        if args.confirm != args.project:
            parser.error("--confirm must exactly match the project ID")
        with connection(args.db, write=True) as db:
            for table in ("schedules", "final_checks", "experiments"):
                db.execute(f"DELETE FROM {table} WHERE project=?", (args.project,))
            if not db.execute(
                "DELETE FROM projects WHERE id=?", (args.project,)
            ).rowcount:
                parser.error("Unknown project")
        print("Project deleted")
    elif args.cmd == "rotate-key":
        with connection(args.db, write=True) as db:
            if not db.execute(
                "SELECT 1 FROM projects WHERE id=?", (args.project,)
            ).fetchone():
                parser.error("Unknown project")
            db.execute(
                "DELETE FROM credentials WHERE project=? AND scope=?",
                (args.project, args.scope),
            )
            token = issue_key(db, args.project, args.scope)
            audit(db, args.project, "credential.rotated", args.scope)
        print(token)
    elif args.cmd in ("issue-reviewer", "revoke-reviewer", "reviewers"):
        try:
            with connection(args.db, write=args.cmd != "reviewers") as db:
                if args.cmd == "issue-reviewer":
                    result = issue_reviewer(db, args.project, args.name)
                elif args.cmd == "revoke-reviewer":
                    revoke_reviewer(db, args.project, args.reviewer)
                    result = {"revoked": args.reviewer}
                else:
                    project_workload(db, args.project)
                    result = [
                        dict(row) for row in db.execute(
                            """SELECT id,name,revoked_at FROM reviewers
                               WHERE project=? ORDER BY name,id""",
                            (args.project,),
                        )
                    ]
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, indent=2))
    elif args.cmd == "artifact":
        with connection(args.db) as db:
            row = db.execute(
                """SELECT body FROM artifacts WHERE project=? AND (? IS NULL OR version=?)
                                ORDER BY version DESC LIMIT 1""",
                (args.project, args.version, args.version),
            ).fetchone()
            if not row:
                parser.error("Unknown project or artifact version")
            print(json.dumps(json.loads(row[0]), sort_keys=True, indent=2))
    elif args.cmd == "dataset":
        if args.path.stat().st_size > 524288:
            parser.error("Maximum dataset size is 512 KiB")
        with connection(args.db, write=True) as db:
            version = snapshot(db, args.project, json.loads(args.path.read_text()))
            audit(db, args.project, "dataset.imported", version)
        print(version)
    elif args.cmd == "prune":
        from .api import prune

        with connection(args.db, write=True) as db:
            print(prune(db))


if __name__ == "__main__":
    main()
