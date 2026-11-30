# Draft pull requests and scheduled evaluations

Both integrations use the same SQLite workspace as the API. Set `SECONDPASS_DB` to that database's path when running either CLI outside the workbench's working directory.

## Review a patch locally

Open the experiment in the console and inspect its failure evidence, baseline version, candidate diff, development results and independent final results. Download the patch from the experiment, or use the authenticated API with the experiment ID and project review key.

```sh
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $REVIEW_KEY" \
  "$SECONDPASS_URL/api/experiments/$EXPERIMENT/patch" -o agent.patch
git apply --check agent.patch
git apply agent.patch
git diff -- examples/customer-support/agent.json examples/room-booking/agent.json
```

Run the Git commands from the repository root. To undo the uncommitted change, run `git apply --reverse --check agent.patch` followed by `git apply --reverse agent.patch`. An exported patch is available for inspection at any review stage. Draft publication requires a passing final gate and an explicit approval recorded in the experiment.

## Open a draft on GitHub

Use a fine-grained token restricted to the target repository or a repository-scoped GitHub App installation token. Grant **Contents, read and write** for Git objects and the review branch, and **Pull requests, read and write** for draft creation and lookup. Repository rules must permit creating the review branch. GitHub's metadata read permission accompanies these grants. The CLI uses GitHub.com's REST API version `2022-11-28`. [Git references](https://docs.github.com/en/rest/git/refs?apiVersion=2022-11-28) · [Git trees](https://docs.github.com/en/rest/git/trees?apiVersion=2022-11-28) · [Git commits](https://docs.github.com/en/rest/git/commits?apiVersion=2022-11-28) · [Pull requests](https://docs.github.com/en/rest/pulls/pulls?apiVersion=2022-11-28) · [API versions](https://docs.github.com/en/rest/about-the-rest-api/api-versions)

Set `SECONDPASS_GITHUB_TOKEN` through your shell's secret manager. Set `PROJECT` and `EXPERIMENT` to IDs from the approved local experiment. The repository must match the allowlist exactly. To pin a previously inspected base, supply its full 40-character commit ID.

```sh
export SECONDPASS_GITHUB_REPOSITORY=your-organization/your-agent
python -m secondpass.github "$PROJECT" "$EXPERIMENT" \
  "$SECONDPASS_GITHUB_REPOSITORY" main \
  --base-sha "$REVIEWED_BASE_COMMIT" --create-draft
```

Omit `--base-sha "$REVIEWED_BASE_COMMIT"` to pin the current tip on the first attempt. The support workload uses `examples/customer-support/agent.json` and booking uses `examples/room-booking/agent.json`. The publisher checks the experiment against the project's workload and the saved baseline and approved artifact versions. The base must contain the exact reviewed bytes at that workload's fixed path as a regular file. Older support reports retain their original path. The CLI constructs one commit on that base, preserving other files and the artifact's file mode. It records the base, proposed commit and SHA-256 of the reviewed diff in SQLite before creating `secondpass/<experiment-id>`. It then requests a draft PR and prints the URL. Existing branches are read-only to the publisher.

The destination receives the candidate configuration, the experiment and cluster IDs, artifact versions, commit IDs and aggregate final pass and regression counts. The local report contains the trace evidence and per-case results. Repository reviewers control merging and deployment.

### Recover or revert

- **Lost response or interrupted process.** Run the same command with the same workspace, repository and base. The stored commit IDs let the CLI recognize its branch and draft. A failure during object preparation can leave an unreferenced Git object. The GitHub branch becomes visible only after the local receipt exists.
- **Changed base, changed review branch or occupied branch name.** Inspect the reported refs and the reviewed local patch. The CLI stops if either tip has moved, the base file differs byte-for-byte or the review name belongs to an unrecognized branch. When upgrading an older workspace, an existing draft audit entry can be recovered only if the branch has the exact expected parent and complete file tree. Use repository review to apply the downloaded patch to a revised base. A fresh evaluation and approval can publish a new experiment against its matching base.
- **Existing draft closed, merged or marked ready.** Follow its existing review history. Publication does not open a replacement or change the decision. Reviewers can push after a draft is opened. Recheck the recorded head and current PR diff before merging.
- **Authentication, permissions or rate limits.** Check the selected repository, token validity, Contents and Pull requests grants, branch rules and GitHub's retry interval. Retry the same command once the cause is resolved. The `github.pinned` audit event identifies the intended commits. A confirmed draft adds `github.draft` with the PR URL.
- **Rollback.** Close an unmerged draft on GitHub. For a squash merge, open a reviewed revert using `git revert "$SQUASH_COMMIT"`. For a merge commit whose first parent is the target branch, use `git revert -m 1 "$MERGE_COMMIT"`. Deploy the revert through the repository's normal process. Local experiment and approval records preserve the historical decision.

The contract test runs the real publication CLI against a local transport backed by Git commits, trees and refs. It checks the complete Git diff and exercises interrupted publications. A live GitHub installation, repository rules, and account-specific permissions require an operator-owned acceptance run.

## Schedule development evaluations

Use a project review key, a reviewed failure cluster and an immutable snapshot from that project. A new schedule is due immediately. Intervals range from 60 seconds to 365 days. The optional per-run budget allows 1 to 10,000 fixture executions and defaults to 1,000. The shared optimizer checks the development and reserved final execution budget before running. Each scheduled occurrence executes only the local training and development cases. A person chooses whether to evaluate a locked candidate on the final partition and whether to approve it.

```sh
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $REVIEW_KEY" -H 'Content-Type: application/json' \
  --data "{\"cluster\":\"$CLUSTER\",\"dataset\":\"$DATASET\",\"interval_seconds\":3600,\"budget\":1000}" \
  "$SECONDPASS_URL/api/schedules"
```

The response contains the schedule ID. Start the worker in the same environment as the API. With Compose, `docker compose exec workbench python -m secondpass.jobs --once` uses the service's workspace volume.

```sh
python -m secondpass.jobs
```

The worker checks every five seconds while idle. An operator-managed timer can run `python -m secondpass.jobs --once` to process at most one due schedule per invocation. Each occurrence and its next due time commit together. Concurrent workers serialize on SQLite's write lock. A restart runs one overdue occurrence, then schedules the next for one interval after completion. A missed interval never creates a backlog of repeated replays for the same schedule.

Use the same review key to inspect or change the schedule.

| Method and path | Effect |
| --- | --- |
| `GET /api/schedules` | Lists this project's schedules, next due time in Unix seconds, last committed experiment ID and most recent domain error. |
| `PUT /api/schedules/<id>` with `{"interval_seconds":900}` | Changes the interval and schedules the next run 900 seconds from the update. |
| `DELETE /api/schedules/<id>` | Cancels future runs. Prior experiment reports and audit entries remain available. |
| `GET /api/experiments/<last_run>` | Opens the results from the most recent committed run, including a candidate that failed its development gate. |

When the issue has been dismissed, the budget is too small, or the snapshot's final partition has already been consumed, the worker records a domain error and retries at the next interval. It preserves the previous experiment ID. Correct the cause or cancel and recreate the schedule with the appropriate snapshot or budget. An unexpected interruption rolls back the occurrence and leaves it due for the next worker invocation. The `schedule.ran` and `schedule.failed` audit events identify individual outcomes.
