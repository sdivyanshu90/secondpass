"""GitHub REST contract backed by local Git objects and real SQLite worker tests."""

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from secondpass import github, jobs
from secondpass.cli import seed
from secondpass.db import ROOT, audit, connection, create_project, migrate
from secondpass.evaluation import decide, launch
from secondpass.store import issue_list

REPO = "Parcel/support"
PREFIX = "/repos/" + REPO


def http_error(code):
    return urllib.error.HTTPError("fixture", code, "fixture", {}, None)


class LocalGitHub:
    """Serve the subset of GitHub REST supported by the adapter, using a temporary Git repo."""

    def __init__(self, folder):
        self.folder = folder
        self.branch = None
        self.pulls = []
        self.writes = []
        self.after_write = lambda method, route: None
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "fixture@example.test")
        self.git("config", "user.name", "Offline fixture")
        artifact = folder / github.FILE
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes((ROOT / "fixtures/baseline.json").read_bytes())
        (folder / "unrelated.txt").write_text("preserved\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")

    def git(self, *args, stdin=None, alternate_index=False):
        env = os.environ | {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        if alternate_index:
            env["GIT_INDEX_FILE"] = str(self.folder / ".git/fixture-index")
        return subprocess.run(
            ["git", *args],
            cwd=self.folder,
            input=stdin,
            text=True,
            capture_output=True,
            check=True,
            env=env,
        ).stdout

    def file_tree(self, root, change):
        blob = self.git("hash-object", "-w", "--stdin", stdin=change["content"]).strip()
        self.git("read-tree", root, alternate_index=True)
        self.git(
            "update-index",
            "--add",
            "--cacheinfo",
            change["mode"],
            blob,
            change["path"],
            alternate_index=True,
        )
        return self.git("write-tree", alternate_index=True).strip()

    def edit(self, branch, path, content, mode="100644"):
        parent = self.git("rev-parse", branch).strip()
        tree = self.file_tree(parent, {"path": path, "content": content, "mode": mode})
        commit = self.git(
            "commit-tree", tree, "-p", parent, "-m", "Repository edit"
        ).strip()
        self.git("update-ref", "refs/heads/" + branch, commit)
        return commit

    def commit(self, sha):
        return {
            "sha": sha,
            "tree": {"sha": self.git("rev-parse", sha + "^{tree}").strip()},
            "parents": [
                {"sha": p}
                for p in self.git("rev-list", "--parents", "-n1", sha).split()[1:]
            ],
        }

    def __call__(self, method, path, payload=None):
        assert path.startswith(PREFIX + "/")
        parsed = urllib.parse.urlsplit(path[len(PREFIX) :])
        route = urllib.parse.unquote(parsed.path)
        if method == "GET" and route.startswith("/git/ref/heads/"):
            branch = route.removeprefix("/git/ref/heads/")
            try:
                sha = self.git(
                    "show-ref", "--verify", "--hash", "refs/heads/" + branch
                ).strip()
            except subprocess.CalledProcessError:
                raise http_error(404) from None
            return {
                "ref": "refs/heads/" + branch,
                "object": {"type": "commit", "sha": sha},
            }
        if method == "GET" and route.startswith("/git/commits/"):
            return self.commit(route.rsplit("/", 1)[1])
        if method == "GET" and route.startswith("/git/trees/"):
            entries = []
            for line in self.git("ls-tree", route.rsplit("/", 1)[1]).splitlines():
                meta, name = line.split("\t", 1)
                mode, kind, sha = meta.split()
                entries.append({"mode": mode, "type": kind, "path": name, "sha": sha})
            return {"tree": entries}
        if method == "GET" and route == "/pulls":
            query = urllib.parse.parse_qs(parsed.query)
            assert query["state"] == ["all"]
            return [
                p
                for p in self.pulls
                if query["base"] == [p["base"]["ref"]]
                and query["head"] == [REPO.split("/")[0] + ":" + p["head"]["ref"]]
            ]
        if method == "GET" and route.startswith("/pulls/"):
            return self.pulls[int(route.rsplit("/", 1)[1]) - 1]

        assert method == "POST"
        self.writes.append(route)
        if route == "/git/trees":
            (change,) = payload["tree"]
            assert change["type"] == "blob" and change["path"] == github.FILE
            result = {"sha": self.file_tree(payload["base_tree"], change)}
        elif route == "/git/commits":
            (parent,) = payload["parents"]
            sha = self.git(
                "commit-tree", payload["tree"], "-p", parent, "-m", payload["message"]
            ).strip()
            result = self.commit(sha)
        elif route == "/git/refs":
            assert payload["ref"].startswith("refs/heads/secondpass/")
            try:
                self.git("update-ref", payload["ref"], payload["sha"], "0" * 40)
            except subprocess.CalledProcessError:
                raise http_error(422) from None
            self.branch = payload["ref"].removeprefix("refs/heads/")
            result = self("GET", PREFIX + "/git/ref/heads/" + self.branch)
        elif route == "/pulls":
            assert payload["draft"] is True and payload["head"] == self.branch
            if self.pulls:
                raise http_error(422)
            result = {
                "number": 1,
                "draft": payload["draft"],
                "state": "open",
                "body": payload["body"],
            }
            for side in ("base", "head"):
                ref = payload[side]
                result[side] = {
                    "repo": {"full_name": REPO},
                    "ref": ref,
                    "sha": self.git("rev-parse", ref).strip(),
                }
            self.pulls.append(result)
        else:
            pytest.fail(f"Unexpected mutation {route}")
        self.after_write(method, route)
        return result


@pytest.fixture
def remote(tmp_path):
    folder = tmp_path / "remote"
    folder.mkdir()
    return LocalGitHub(folder)


def reviewed(workspace):
    project = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = next(
            i for i in issue_list(db, project) if i["category"] == "failed_refund_claim"
        )["id"]
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?",
            (project, issue),
        )
    return issue


@pytest.fixture
def approved(workspace):
    project = workspace.keys["project"]
    issue = reviewed(workspace)
    with connection(workspace.path, write=True) as db:
        exp = launch(db, project, issue, workspace.dataset, 100)
        decide(db, project, exp, "final")
        decide(db, project, exp, "approve")
        report = json.loads(
            db.execute(
                "SELECT report FROM experiments WHERE project=? AND id=?",
                (project, exp),
            ).fetchone()[0]
        )
    return SimpleNamespace(
        project=project, experiment=exp, report=report, path=workspace.path
    )


def publish(approved, remote, **kwargs):
    return github.publish(
        approved.project,
        approved.experiment,
        REPO,
        "main",
        remote,
        approved.path,
        **kwargs,
    )


class ArtifactRemote:
    """In-memory repository exposing one artifact and the draft it receives."""

    def __init__(self, path, source):
        self.base = "1" * 40
        self.root = "2" * 40
        self.candidate_tree = "3" * 40
        self.head = "4" * 40
        self.refs = {"main": self.base}
        self.writes = []
        self.pull = None
        self.change = None
        oid = hashlib.sha1(f"blob {len(source)}\0".encode() + source, usedforsecurity=False).hexdigest()
        parts = path.split("/")
        trees = [self.root, "5" * 40, "6" * 40]
        entries = [
            {"path": parts[0], "sha": trees[1], "mode": "040000", "type": "tree"},
            {"path": parts[1], "sha": trees[2], "mode": "040000", "type": "tree"},
            {"path": parts[2], "sha": oid, "mode": "100644", "type": "blob"},
        ]
        self.trees = {tree: {"tree": [entry]} for tree, entry in zip(trees, entries, strict=True)}

    def __call__(self, method, path, data):
        assert path.startswith(PREFIX + "/")
        route = urllib.parse.urlsplit(path[len(PREFIX):]).path
        if method == "GET":
            if route.startswith("/git/ref/heads/"):
                name = route.removeprefix("/git/ref/heads/")
                if name not in self.refs:
                    raise http_error(404)
                return {"ref": "refs/heads/" + name, "object": {"type": "commit", "sha": self.refs[name]}}
            if route == "/git/commits/" + self.base:
                return {"tree": {"sha": self.root}}
            if route.startswith("/git/trees/"):
                return self.trees[route.rsplit("/", 1)[1]]
            if route == "/pulls":
                return [self.pull] if self.pull else []
            if route == "/pulls/1":
                return self.pull
        assert method == "POST"
        self.writes.append(route)
        if route == "/git/trees":
            self.change, = data["tree"]
            assert data["base_tree"] == self.root
            return {"sha": self.candidate_tree}
        if route == "/git/commits":
            assert data["parents"] == [self.base] and data["tree"] == self.candidate_tree
            return {"sha": self.head, "parents": [{"sha": self.base}], "tree": {"sha": self.candidate_tree}}
        if route == "/git/refs":
            assert data["ref"].startswith("refs/heads/secondpass/") and data["sha"] == self.head
            self.refs[data["ref"].removeprefix("refs/heads/")] = self.head
            return {}
        assert route == "/pulls" and data["draft"] is True
        self.pull = {"state": "open", "draft": True, "number": 1, "title": data["title"], "body": data["body"]}
        for side in ("head", "base"):
            name = data[side]
            self.pull[side] = {"ref": name, "sha": self.refs[name], "repo": {"full_name": REPO}}
        return self.pull


def assert_workload_publication(approved, expected_path, workload):
    source = (Path(__file__).resolve().parents[1] / expected_path).read_bytes()
    remote = ArtifactRemote(expected_path, source)
    assert publish(approved, remote) == publish(approved, remote) == "https://github.com/Parcel/support/pull/1"
    assert remote.writes == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
    assert remote.change == {"path": expected_path, "type": "blob", "mode": "100644",
                             "content": json.dumps(approved.report["candidate"], indent=2, sort_keys=True) + "\n"}
    assert approved.report["diff"].startswith(f"--- a/{expected_path}\n+++ b/{expected_path}\n")
    assert workload + "-agent" in remote.pull["title"] and expected_path in remote.pull["body"]


def test_booking_approval_publishes_only_its_reviewed_configuration(workspace):
    project = create_project(workspace.path, "Room reservations", workload="booking")["project"]
    with connection(workspace.path, write=True) as db:
        dataset = seed(db, project)
        issue = next(i for i in issue_list(db, project) if i["category"] == "failed_booking_claim")["id"]
        db.execute("UPDATE clusters SET status='reviewed' WHERE project=? AND id=?", (project, issue))
        experiment = launch(db, project, issue, dataset, 1000)
        assert decide(db, project, experiment, "final") == "pending"
        assert decide(db, project, experiment, "approve") == "approved"
        report = json.loads(db.execute("SELECT report FROM experiments WHERE project=? AND id=?",
                                       (project, experiment)).fetchone()[0])
    approved = SimpleNamespace(project=project, experiment=experiment, path=workspace.path, report=report)
    expected_path = "examples/room-booking/agent.json"
    wrong = ArtifactRemote(expected_path, (ROOT / "fixtures/baseline.json").read_bytes())
    with pytest.raises(ValueError, match="Remote baseline"):
        publish(approved, wrong)
    assert not wrong.writes
    assert_workload_publication(approved, expected_path, "booking")


def test_older_support_report_keeps_its_original_destination(approved):
    approved.report.pop("workload", None)
    approved.report.pop("artifact_path", None)
    with connection(approved.path, write=True) as db:
        db.execute("UPDATE experiments SET report=? WHERE project=? AND id=?",
                   (json.dumps(approved.report), approved.project, approved.experiment))
    assert_workload_publication(approved, "examples/customer-support/agent.json", "support")


@pytest.mark.parametrize("field", ["workload", "artifact_path", "baseline", "candidate", "approved_version", "diff"])
def test_changed_local_approval_fails_before_contacting_github(approved, field):
    report = approved.report
    if field == "workload":
        report[field] = "booking"
    elif field == "artifact_path":
        report[field] = "examples/room-booking/agent.json"
    elif field == "approved_version":
        report[field] += 1
    elif field == "diff":
        report[field] = report[field].replace("customer-support", "room-booking")
    else:
        report[field]["lookup_attempts"] = 4
        report["diff"] = github.patch(report["baseline"], report["candidate"])
    with connection(approved.path, write=True) as db:
        db.execute("UPDATE experiments SET report=? WHERE project=? AND id=?",
                   (json.dumps(report), approved.project, approved.experiment))

    def unexpected(*_):
        pytest.fail("Mismatched evidence must be rejected before a remote call")

    with pytest.raises(ValueError):
        publish(approved, unexpected)


def test_support_artifacts_cannot_be_relabelled_as_a_booking_approval(approved):
    report = approved.report
    report.update(workload="booking", artifact_path="examples/room-booking/agent.json",
                  diff=github.patch(report["baseline"], report["candidate"], "booking"))
    with connection(approved.path, write=True) as db:
        db.execute("UPDATE projects SET workload='booking' WHERE id=?", (approved.project,))
        db.execute("UPDATE experiments SET report=? WHERE project=? AND id=?",
                   (json.dumps(report), approved.project, approved.experiment))
    with pytest.raises(ValueError, match="invalid for the booking workload"):
        publish(approved, lambda *_: pytest.fail("Invalid workload policy reached transport"))


def test_publish_cli_and_retry_identical_reviewed_diff(
    approved, remote, monkeypatch, capsys
):
    monkeypatch.setenv("SECONDPASS_DB", str(approved.path))
    monkeypatch.setenv("SECONDPASS_GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("SECONDPASS_GITHUB_TOKEN", "fixture-only")
    base = remote.git("rev-parse", "main").strip()

    def open_request(req, timeout):
        assert (
            req.full_url.startswith("https://api.github.com" + PREFIX + "/")
            and timeout == 20
        )
        assert req.get_header("Authorization") == "Bearer fixture-only"
        assert req.get_header("X-github-api-version") == "2022-11-28"
        data = json.loads(req.data) if req.data else None
        return io.BytesIO(json.dumps(remote(req.method, req.selector, data)).encode())

    def opener(handler):
        assert handler is github.NoRedirect
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(github.urllib.request, "build_opener", opener)
    args = [
        approved.project,
        approved.experiment,
        REPO,
        "main",
        "--create-draft",
        "--base-sha",
        base,
    ]
    for _ in range(2):
        github.main(args)
        assert (
            capsys.readouterr().out.strip() == "https://github.com/" + REPO + "/pull/1"
        )
    assert remote.writes == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
    assert remote.git("rev-parse", "main").strip() == base
    assert remote.git("rev-parse", remote.branch + "^").strip() == base
    diff = remote.git("diff", "--no-color", "--no-ext-diff", "main..." + remote.branch)
    assert diff[diff.index("--- a/") :] == approved.report["diff"]
    assert remote.git(
        "diff", "--name-only", "main..." + remote.branch
    ).splitlines() == [github.FILE]
    assert "held-out cases (simulated fixture replay)" in remote.pulls[0]["body"]
    assert "The final check uses the development scorer." in remote.pulls[0]["body"]
    with connection(approved.path) as db:
        row = db.execute("SELECT * FROM github_publications").fetchone()
        assert (row["base_sha"], row["head_sha"], row["pull_number"]) == (
            base,
            remote.git("rev-parse", remote.branch).strip(),
            1,
        )
        actions = db.execute(
            "SELECT action FROM audit WHERE project=? AND action LIKE 'github.%' ORDER BY seq",
            (approved.project,),
        ).fetchall()
        assert [a[0] for a in actions] == ["github.pinned", "github.draft"]


@pytest.mark.parametrize("stage", ["/git/commits", "/git/refs", "/pulls"])
def test_retry_after_remote_success_and_lost_response(approved, remote, stage):
    def lose_response(method, route):
        if route == stage:
            raise TimeoutError("lost response")

    remote.after_write = lose_response
    with pytest.raises(TimeoutError):
        publish(approved, remote)
    remote.after_write = lambda *_: None
    assert publish(approved, remote).endswith("/pull/1")
    assert remote.writes.count("/git/refs") == remote.writes.count("/pulls") == 1


def test_concurrent_ref_and_pull_creation_conflicts_reconcile(approved, remote):
    def concurrent_create(method, route):
        if route in ("/git/refs", "/pulls"):
            raise http_error(422)

    remote.after_write = concurrent_create
    assert publish(approved, remote).endswith("/pull/1")
    assert remote.writes == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]


def test_legacy_draft_requires_full_matching_tree(approved, remote):
    url = publish(approved, remote)
    with connection(approved.path, write=True) as db:
        db.execute("DELETE FROM github_publications")
        db.execute("DELETE FROM audit WHERE action LIKE 'github.%'")
        audit(db, approved.project, "github.draft", approved.experiment)
    remote.writes.clear()
    original = remote.git("rev-parse", remote.branch).strip()
    # Same candidate bytes and single parent as the reviewed commit, with an extra file change.
    tree = remote.file_tree(
        original, {"mode": "100644", "path": "unrelated.txt", "content": "other change"}
    )
    foreign = remote.git(
        "commit-tree", tree, "-p", "main", "-m", "Another change"
    ).strip()
    remote.git("update-ref", "refs/heads/" + remote.branch, foreign)
    with pytest.raises(ValueError, match="different commit tree"):
        publish(approved, remote)
    remote.git("update-ref", "refs/heads/" + remote.branch, original)
    assert publish(approved, remote) == url
    assert remote.writes == ["/git/trees", "/git/trees"]
    assert len(remote.pulls) == 1


@pytest.mark.parametrize(
    "edit", ["formatting", "symlink", "preexisting_branch", "base_pin"]
)
def test_publication_refuses_unreviewed_remote_state_before_mutation(
    approved, remote, edit
):
    expected = {}
    if edit == "formatting":
        remote.edit("main", github.FILE, json.dumps(approved.report["baseline"]))
    elif edit == "symlink":
        remote.edit("main", github.FILE, "/tmp/example", mode="120000")
    elif edit == "preexisting_branch":
        remote.git("branch", "secondpass/" + approved.experiment, "main")
    else:
        expected["base_sha"] = "0" * 40
    with pytest.raises(ValueError):
        publish(approved, remote, **expected)
    assert not remote.writes


def test_drift_during_publication_and_diverged_retry(approved, remote):
    def move_review_branch(method, route):
        if route == "/git/refs":
            remote.edit(remote.branch, "unrelated.txt", "unreviewed edit\n")

    remote.after_write = move_review_branch
    with pytest.raises(ValueError, match="moved"):
        publish(approved, remote)
    assert remote.writes == ["/git/trees", "/git/commits", "/git/refs"]
    assert (
        json.loads(remote.git("show", remote.branch + ":" + github.FILE))
        == approved.report["candidate"]
    )
    with pytest.raises(ValueError, match="moved"):
        publish(approved, remote)
    assert remote.writes == ["/git/trees", "/git/commits", "/git/refs"]
    assert not remote.pulls


def test_base_movement_and_closed_draft_are_observed_without_republication(
    approved, remote
):
    publish(approved, remote)
    original = list(remote.writes)
    remote.pulls[0]["state"] = "closed"
    with pytest.raises(ValueError, match="closed"):
        publish(approved, remote)
    remote.pulls[0]["state"] = "open"
    remote.pulls[0]["head"]["repo"] = {"full_name": "someone-else/fork"}
    with pytest.raises(ValueError, match="pinned repository"):
        publish(approved, remote)
    remote.edit("main", "unrelated.txt", "new base\n")
    with pytest.raises(ValueError, match="pinned publication"):
        publish(approved, remote)
    assert remote.writes == original


def test_authorization_and_path_boundaries(approved, workspace, monkeypatch):
    def no_transport(*_):
        pytest.fail("Authorization and invalid inputs must be handled locally")

    for project, experiment, repo, base in [
        (workspace.other["project"], approved.experiment, REPO, "main"),
        (approved.project, "../main", REPO, "main"),
        (approved.project, approved.experiment, "../repos", "main"),
        (approved.project, approved.experiment, REPO, "group/../../main"),
        (
            approved.project,
            approved.experiment,
            REPO,
            "secondpass/" + approved.experiment,
        ),
    ]:
        with pytest.raises(ValueError):
            github.publish(project, experiment, repo, base, no_transport, approved.path)
    monkeypatch.setenv("SECONDPASS_GITHUB_REPOSITORY", "other/repo")
    monkeypatch.setattr(github.urllib.request, "build_opener", no_transport)
    args = [approved.project, approved.experiment, REPO, "main"]
    with pytest.raises(SystemExit):
        github.main([*args, "--create-draft"])
    monkeypatch.setenv("SECONDPASS_GITHUB_REPOSITORY", REPO)
    with pytest.raises(SystemExit):
        github.main(args)
    monkeypatch.delenv("SECONDPASS_GITHUB_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        github.main([*args, "--create-draft"])


def test_schedule_api_concurrent_worker_and_cancel(service):
    workspace = service
    app = service.client
    project = workspace.keys["project"]
    issue = reviewed(workspace)
    data = {
        "cluster": issue,
        "dataset": workspace.dataset,
        "interval_seconds": 600,
        "budget": 100,
    }

    def auth(key):
        return {"Authorization": "Bearer " + key}

    assert (
        app.post(
            "/api/schedules", json=data, headers=auth(workspace.keys["ingest"])
        ).status_code
        == 403
    )
    assert (
        app.post(
            "/api/schedules", json=data, headers=auth(workspace.other["review"])
        ).status_code
        == 400
    )
    assert app.post("/api/schedules", json=data | {"budget": 0}).status_code == 422
    created = app.post("/api/schedules", json=data)
    assert created.status_code == 200, created.text
    key = created.json()["id"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(jobs.tick, [workspace.path] * 3)) == [False, False, True]
    (row,) = app.get("/api/schedules").json()
    assert (row["id"], row["budget"], row["last_error"]) == (key, 100, None)
    report = app.get("/api/experiments/" + row["last_run"]).json()
    assert report["status"] == "locked" and "final" not in report["report"]
    assert report["report"]["budget"] == 100
    with connection(workspace.path) as db:
        assert db.execute("SELECT count(*) FROM final_checks").fetchone()[0] == 0
        assert (
            db.execute(
                "SELECT count(*) FROM experiments WHERE project=?", (project,)
            ).fetchone()[0]
            == 1
        )
    assert (
        app.get("/api/schedules", headers=auth(workspace.other["review"])).json() == []
    )
    endpoint = "/api/schedules/" + key
    assert (
        app.delete(endpoint, headers=auth(workspace.other["review"])).status_code == 404
    )
    assert app.put(endpoint, json={"interval_seconds": 90}).status_code == 200
    assert app.get("/api/schedules").json()[0]["interval_seconds"] == 90
    assert app.delete(endpoint).status_code == 200
    assert not jobs.tick(workspace.path)


def test_schedule_rejects_ineligible_snapshots_before_queueing(workspace):
    from secondpass.evaluation import snapshot
    from secondpass.support import cases

    project = workspace.keys["project"]
    issue = reviewed(workspace)
    with connection(workspace.path, write=True) as db:
        rows = cases()
        for row in rows:
            if row["partition"] == "train":
                row.pop("label", None)
        unlabeled = snapshot(db, project, rows)
        with pytest.raises(ValueError, match="No labeled training examples"):
            jobs.schedule(db, project, issue, unlabeled, 60)
        experiment = launch(db, project, issue, workspace.dataset, 100)
        decide(db, project, experiment, "final")
        with pytest.raises(ValueError, match="Final partition already consumed"):
            jobs.schedule(db, project, issue, workspace.dataset, 60)
        with pytest.raises(ValueError, match="overlap a previous final check"):
            jobs.schedule(db, project, issue, unlabeled, 60)
        assert db.execute("SELECT count(*) FROM schedules").fetchone()[0] == 0


def test_schedule_rechecks_held_out_overlap_when_it_becomes_due(workspace, monkeypatch):
    from secondpass import evaluation
    from secondpass.support import cases

    project = workspace.keys["project"]
    issue = reviewed(workspace)
    with connection(workspace.path, write=True) as db:
        rows = cases()
        rows[-1]["review_note"] = "Reviewed again for the scheduled evaluation"
        alternate = evaluation.snapshot(db, project, rows)
        assert alternate != workspace.dataset
        key = jobs.schedule(db, project, issue, alternate, 60)
        first = launch(db, project, issue, workspace.dataset, 100)
        assert decide(db, project, first, "final") == "pending"

    def unexpected_execution(*_):
        pytest.fail("The worker ran fixture cases after their holdout became unavailable")

    monkeypatch.setattr(evaluation, "evaluate", unexpected_execution)
    assert jobs.tick(workspace.path)
    with connection(workspace.path) as db:
        row = db.execute(
            "SELECT last_run,last_error FROM schedules WHERE project=? AND id=?",
            (project, key),
        ).fetchone()
        assert tuple(row) == (None, "Held-out examples overlap a previous final check")
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1


def test_schedule_failure_keeps_last_success_and_clears_partial_writes(
    workspace, monkeypatch
):
    project = workspace.keys["project"]
    issue = reviewed(workspace)
    clock = 1_000
    monkeypatch.setattr(jobs, "now", lambda: clock)
    with connection(workspace.path, write=True) as db:
        key = jobs.schedule(db, project, issue, workspace.dataset, interval_seconds=60)
    assert jobs.tick(workspace.path)

    def row():
        with connection(workspace.path) as db:
            return db.execute(
                "SELECT * FROM schedules WHERE project=? AND id=?", (project, key)
            ).fetchone()

    first = row()["last_run"]
    assert first and row()["due"] == 1_060 and row()["budget"] == 1000
    actual_launch = jobs.launch

    def partial_failure(*args):
        actual_launch(*args)
        raise ValueError("Fixture domain failure after writing an experiment")

    clock = 10_000  # Coalesce intervals missed while the worker was stopped.
    monkeypatch.setattr(jobs, "launch", partial_failure)
    assert jobs.tick(workspace.path)
    assert (row()["last_run"], row()["due"], row()["last_error"]) == (
        first,
        clock + 60,
        "Fixture domain failure after writing an experiment",
    )
    with connection(workspace.path) as db:
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1
    assert not jobs.tick(workspace.path)
    monkeypatch.setattr(jobs, "launch", actual_launch)
    clock += 60
    assert jobs.tick(workspace.path)
    assert row()["last_error"] is None and row()["last_run"] != first


def test_existing_schedule_migrates_and_respects_consumed_final(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        for migration in sorted((ROOT / "migrations").glob("*.sql")):
            if int(migration.name[:3]) <= 6:
                db.executescript(migration.read_text())
        db.execute("PRAGMA user_version=6")
    project = create_project(path, "Earlier workspace")["project"]
    with connection(path, write=True) as db:
        dataset = seed(db, project)
        cluster = next(
            i for i in issue_list(db, project) if i["category"] == "failed_refund_claim"
        )["id"]
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?",
            (project, cluster),
        )
        db.execute(
            "INSERT INTO schedules VALUES(?,?,?,?,?,?,NULL,NULL)",
            (project, "legacy", cluster, dataset, 60, 0),
        )
    migrate(path)
    assert jobs.tick(path)
    with connection(path, write=True) as db:
        row = db.execute("SELECT * FROM schedules WHERE id='legacy'").fetchone()
        assert row["budget"] == 1000
        experiment = row["last_run"]
        decide(db, project, experiment, "final")
        db.execute("UPDATE schedules SET due=0 WHERE id='legacy'")
    assert jobs.tick(path)
    with connection(path) as db:
        row = db.execute(
            "SELECT last_run,last_error FROM schedules WHERE id='legacy'"
        ).fetchone()
        assert tuple(row) == (experiment, "Final partition already consumed")
        assert db.execute("SELECT count(*) FROM final_checks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1


def test_interrupted_worker_rolls_back_and_can_restart(workspace, monkeypatch):
    issue = reviewed(workspace)
    with connection(workspace.path, write=True) as db:
        jobs.schedule(
            db, workspace.keys["project"], issue, workspace.dataset, interval_seconds=60
        )
    actual_launch = jobs.launch

    def interrupt(*args):
        actual_launch(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(jobs, "launch", interrupt)
    with pytest.raises(KeyboardInterrupt):
        jobs.tick(workspace.path)
    with connection(workspace.path) as db:
        assert db.execute("SELECT last_run,last_error FROM schedules").fetchone()[
            :
        ] == (None, None)
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 0
    env = os.environ | {"SECONDPASS_DB": str(workspace.path)}
    subprocess.run(
        [sys.executable, "-m", "secondpass.jobs", "--once"], check=True, env=env
    )
    with connection(workspace.path) as db:
        assert db.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1
        assert db.execute("SELECT last_run FROM schedules").fetchone()[0]
