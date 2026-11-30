"""Open a draft pull request for an explicitly approved configuration change."""

import argparse
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from .db import audit, canonical, connection, database, digest, migrate, project_workload
from .evaluation import patch
from .sdk import NoRedirect
from .workloads import ARTIFACT_PATHS, fixtures

FILE = ARTIFACT_PATHS["support"]
RECEIPT = "SELECT * FROM github_publications WHERE project=? AND experiment=? AND repository=?"


def _branch_name(value):
    return (
        re.fullmatch(r"[A-Za-z0-9_./-]{1,255}", value) is not None
        and not value.startswith("-")
        and not value.endswith(".")
        and ".." not in value
        and all(
            part and not part.startswith(".") and not part.endswith(".lock")
            for part in value.split("/")
        )
    )


def _oid(value):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{40}", value):
        raise ValueError("Expected a full Git SHA-1 object ID")
    return value


def _artifact(config):
    return json.dumps(config, indent=2, sort_keys=True) + "\n"


class _Repository:
    def __init__(self, name, request):
        self.name = name
        self.prefix = "/repos/" + name
        self.request = request

    def api(self, method, path, payload=None):
        return self.request(method, self.prefix + path, payload)

    def ref(self, branch, *, optional=False):
        try:
            value = self.api(
                "GET", "/git/ref/heads/" + urllib.parse.quote(branch, safe="/")
            )
        except urllib.error.HTTPError as exc:
            if optional and exc.code == 404:
                return None
            raise
        if (
            value["ref"] != "refs/heads/" + branch
            or value["object"]["type"] != "commit"
        ):
            raise ValueError("GitHub returned a different reference")
        return _oid(value["object"]["sha"])

    def reviewed_commit(self, experiment, base_sha, report, artifact_path, existing_head):
        commit = None
        if existing_head:
            commit = self.api("GET", "/git/commits/" + existing_head)
            if [p["sha"] for p in commit["parents"]] != [base_sha]:
                raise ValueError("Earlier review branch has diverged from the base")
        root = _oid(self.api("GET", "/git/commits/" + base_sha)["tree"]["sha"])
        tree = root
        parts = artifact_path.split("/")
        for index, part in enumerate(parts):
            entries = self.api("GET", "/git/trees/" + tree)["tree"]
            entry = next((item for item in entries if item["path"] == part), None)
            if entry is None:
                raise ValueError("Reviewed artifact is missing from the base tree")
            if index < len(parts) - 1:
                if entry["type"] != "tree" or entry["mode"] != "040000":
                    raise ValueError(
                        "Reviewed artifact must be inside ordinary directories"
                    )
                tree = _oid(entry["sha"])
        if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
            raise ValueError("Reviewed artifact must be a regular file")
        baseline = _artifact(report["baseline"]).encode()
        # The Git blob ID covers all bytes of the reviewed patch preimage.
        blob = f"blob {len(baseline)}\0".encode() + baseline
        if hashlib.sha1(blob, usedforsecurity=False).hexdigest() != entry["sha"]:
            raise ValueError("Remote baseline differs from the reviewed artifact")
        change = {
            "path": artifact_path,
            "mode": entry["mode"],
            "type": "blob",
            "content": _artifact(report["candidate"]),
        }
        candidate_tree = _oid(
            self.api("POST", "/git/trees", {"base_tree": root, "tree": [change]})["sha"]
        )
        if commit is None:
            commit = self.api(
                "POST",
                "/git/commits",
                {
                    "message": "Apply approved Second Pass experiment " + experiment,
                    "parents": [base_sha],
                    "tree": candidate_tree,
                },
            )
        if commit["tree"]["sha"] != candidate_tree or [
            p["sha"] for p in commit["parents"]
        ] != [base_sha]:
            raise ValueError("GitHub returned a different commit tree or parent")
        return _oid(commit["sha"])

    def ensure_branch(self, branch, sha):
        current = self.ref(branch, optional=True)
        if current is None:
            try:
                self.api(
                    "POST", "/git/refs", {"ref": "refs/heads/" + branch, "sha": sha}
                )
            except urllib.error.HTTPError as exc:
                # A concurrent attempt may have created this same ref.
                if exc.code not in (409, 422) or self.ref(branch, optional=True) != sha:
                    raise
            current = self.ref(branch)
        if current != sha:
            raise ValueError("Review branch has moved away from the pinned commit")

    def find_pull(self, branch, base):
        query = urllib.parse.urlencode(
            {
                "state": "all",
                "base": base,
                "per_page": 2,
                "head": self.name.split("/")[0] + ":" + branch,
            }
        )
        matches = self.api("GET", "/pulls?" + query)
        if len(matches) > 1:
            raise ValueError("Multiple pull requests match the review branch")
        return matches[0] if matches else None

    def check_pull(self, pull, base, branch, receipt):
        number = pull.get("number")
        if (
            type(number) is not int
            or number <= 0
            or receipt["pull_number"] not in (None, number)
        ):
            raise ValueError("Unexpected GitHub pull request number")
        url = f"https://github.com/{self.name}/pull/{number}"
        if pull.get("state") != "open" or pull.get("draft") is not True:
            raise ValueError(
                "Existing pull request is closed or ready for review: " + url
            )
        for side, ref, sha in (
            ("head", branch, receipt["head_sha"]),
            ("base", base, receipt["base_sha"]),
        ):
            value = pull.get(side) or {}
            name = (value.get("repo") or {}).get("full_name", "")
            if (name.casefold(), value.get("ref"), value.get("sha")) != (
                self.name.casefold(),
                ref,
                sha,
            ):
                raise ValueError(
                    "Pull request differs from the pinned repository or commits: " + url
                )
        return url


def _pin(path, key, base, base_sha, head_sha, diff_hash):
    with connection(path, write=True) as db:
        inserted = db.execute(
            """INSERT INTO github_publications
            (project,experiment,repository,base,base_sha,head_sha,diff_sha256) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(project,experiment,repository) DO NOTHING""",
            (*key, base, base_sha, head_sha, diff_hash),
        )
        if inserted.rowcount:
            audit(
                db,
                key[0],
                "github.pinned",
                canonical(
                    {
                        "experiment": key[1],
                        "repository": key[2],
                        "base": base,
                        "base_sha": base_sha,
                        "head_sha": head_sha,
                    }
                ),
            )
        return db.execute(RECEIPT, key).fetchone()


def publish(
    project, experiment, repository, base, request, path=None, *, base_sha=None
):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII) or any(
        part in (".", "..") for part in repository.split("/")
    ):
        raise ValueError("Invalid repository name")
    branch = "secondpass/" + experiment
    if (
        "/" in experiment
        or not _branch_name(branch)
        or not _branch_name(base)
        or branch == base
    ):
        raise ValueError("Invalid base or experiment branch")
    if base_sha is not None:
        _oid(base_sha)

    path = path or database()
    key = project, experiment, repository
    with connection(path) as db:
        row = db.execute(
            """SELECT e.*, b.body AS original_body, c.body AS approved_body
               FROM experiments e
               LEFT JOIN artifacts b ON b.project=e.project AND b.version=e.baseline
               LEFT JOIN artifacts c ON c.project=e.project AND c.version=e.baseline+1
               WHERE e.project=? AND e.id=? AND e.status='approved'""",
            (project, experiment),
        ).fetchone()
        if not row:
            raise ValueError("An approved experiment is required")
        workload = project_workload(db, project)
        report = json.loads(row["report"])
        receipt = db.execute(RECEIPT, key).fetchone()
    if workload not in ARTIFACT_PATHS or report.get("workload", "support") != workload:
        raise ValueError("Approved experiment and project workloads differ")
    artifact_path = ARTIFACT_PATHS[workload]
    if report.get("artifact_path", artifact_path) != artifact_path:
        raise ValueError("Reviewed artifact path differs from the project workload")
    if report.get("approved_version") != row["baseline"] + 1:
        raise ValueError("Approved artifact version differs from the experiment")
    validate_policy = fixtures(workload).validate_policy
    for name, column in (("baseline", "original_body"), ("candidate", "approved_body")):
        if row[column] is None or canonical(json.loads(row[column])) != canonical(report.get(name)):
            raise ValueError(f"Reviewed {name} differs from the project's versioned artifact")
        try:
            validate_policy(report[name])
        except ValueError as exc:
            raise ValueError(f"Reviewed {name} is invalid for the {workload} workload") from exc
    diff = patch(report["baseline"], report["candidate"], workload)
    if not diff or diff != report["diff"]:
        raise ValueError("Candidate differs from the reviewed patch")
    diff_hash = digest(diff)
    repo = _Repository(repository, request)
    tip = repo.ref(base)
    if base_sha is not None and tip != base_sha:
        raise ValueError("Base branch differs from the requested commit")
    if receipt is None:
        existing_head = repo.ref(branch, optional=True)
        if existing_head:
            # A simultaneous publisher may have finished while we read the refs.
            with connection(path) as db:
                receipt = db.execute(RECEIPT, key).fetchone()
                earlier = db.execute(
                    "SELECT 1 FROM audit WHERE project=? AND action='github.draft' AND subject=?",
                    (project, experiment),
                ).fetchone()
            if receipt is None and not earlier:
                raise ValueError(
                    "Review branch already exists without a matching publication receipt"
                )
        if receipt is None:
            # Old workspaces recorded just the experiment ID. Recover only if
            # the earlier branch's complete tree and sole parent still match.
            head = repo.reviewed_commit(experiment, tip, report, artifact_path, existing_head)
            # Commit the pin before creating any visible branch.
            receipt = _pin(path, key, base, tip, head, diff_hash)
    if (receipt["base"], receipt["base_sha"], receipt["diff_sha256"]) != (
        base,
        tip,
        diff_hash,
    ):
        raise ValueError(
            "Base branch or reviewed patch differs from the pinned publication"
        )

    if receipt["pull_number"] is None:
        pull = repo.find_pull(branch, base)
    else:
        pull = repo.api("GET", "/pulls/" + str(receipt["pull_number"]))
        if not pull:
            raise ValueError("The recorded GitHub pull request could not be verified")
    if pull is None:
        head = receipt["head_sha"]
        if repo.ref(base) != tip:
            raise ValueError("Base branch moved before branch creation")
        repo.ensure_branch(branch, head)
        if repo.ref(base) != tip or repo.ref(branch) != head:
            raise ValueError("A pinned branch moved before draft creation")
        result = report["final"]
        body = (
            f"Approved Second Pass experiment `{experiment}` for cluster `{row['cluster']}`. "
            f"Artifact `{artifact_path}` v{row['baseline']} to v{report['approved_version']}. "
            f"Base `{tip}`, candidate `{head}`.\n\n"
            f"On the held-out cases ({report['mode']}), {result['candidate_pass']}/{result['n']} passed "
            f"with {result['regressions']} regressions. The final check uses the development scorer. "
            "The authenticated local experiment report "
            "contains the per-case evidence, timings and limitations. Repository review is required."
        )
        try:
            pull = repo.api(
                "POST",
                "/pulls",
                {
                    "head": branch,
                    "base": base,
                    "draft": True,
                    "title": f"Review tested {workload}-agent configuration",
                    "body": body,
                },
            )
        except urllib.error.HTTPError as exc:
            if exc.code != 422:
                raise
            pull = repo.find_pull(branch, base)
            if pull is None:
                raise
    url = repo.check_pull(pull, base, branch, receipt)
    if repo.ref(base) != tip or repo.ref(branch) != receipt["head_sha"]:
        raise ValueError("A pinned branch moved. Inspect the draft at " + url)
    with connection(path, write=True) as db:
        recorded = db.execute(
            """UPDATE github_publications SET pull_number=?
                              WHERE project=? AND experiment=? AND repository=? AND pull_number IS NULL""",
            (pull["number"], *key),
        )
        if recorded.rowcount:
            audit(
                db,
                project,
                "github.draft",
                canonical({"experiment": experiment, "url": url}),
            )
        else:
            saved = db.execute(RECEIPT, key).fetchone()
            if not saved or saved["pull_number"] != pull["number"]:
                raise ValueError(
                    "Publication receipt changed. Inspect the draft at " + url
                )
    return url


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("project", "experiment", "repository", "base"):
        parser.add_argument(name)
    parser.add_argument("--create-draft", action="store_true", required=True)
    parser.add_argument(
        "--base-sha", help="Require the selected base to match this full commit ID"
    )
    args = parser.parse_args(argv)
    if args.repository != os.environ.get("SECONDPASS_GITHUB_REPOSITORY"):
        parser.error(
            "Set SECONDPASS_GITHUB_REPOSITORY to the explicitly authorized repository"
        )
    token = os.environ.get("SECONDPASS_GITHUB_TOKEN")
    if not token:
        parser.error("Set SECONDPASS_GITHUB_TOKEN to a repository-scoped token")
    opener = urllib.request.build_opener(NoRedirect)

    def request(method, path, payload):
        req = urllib.request.Request(
            "https://api.github.com" + path,
            method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with opener.open(req, timeout=20) as response:
            return json.load(response)

    path = database()
    migrate(path)
    try:
        print(
            publish(
                args.project,
                args.experiment,
                args.repository,
                args.base,
                request,
                path,
                base_sha=args.base_sha,
            )
        )
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Draft publication stopped. {exc}\n")


if __name__ == "__main__":
    main()
