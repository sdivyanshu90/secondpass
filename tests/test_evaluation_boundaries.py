"""Exercise fixture optimization through project snapshots, experiments and final decisions."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from secondpass import evaluation
from secondpass.db import connection
from secondpass.evaluation import compare, decide, launch, snapshot
from secondpass.schema import Trace, private_id
from secondpass.store import save, training_row
from secondpass.support import EVALUATOR_VERSION, REPLIES, baseline, cases, run, score


def reviewed_issue(db, project, category):
    issue = db.execute(
        "SELECT id FROM clusters WHERE project=? AND category=? AND agent='support-fixture'",
        (project, category),
    ).fetchone()[0]
    db.execute(
        "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?",
        (project, issue),
    )
    return issue


def experiment(db, project, key):
    row = db.execute(
        "SELECT status,report FROM experiments WHERE project=? AND id=?", (project, key)
    ).fetchone()
    return row[0], json.loads(row[1])


def summary(case, passed):
    return {"case": case, "passed": passed, "latency_ms": 1}


def fresh_holdout():
    rows = cases()
    for row in rows:
        if row["partition"] == "test":
            original = row["world"]["order"]
            order = original.replace("SP-", "SP-8")
            row.update(
                id="fresh-" + row["id"],
                group="fresh-" + row["group"],
                input="New session. " + row["input"].replace(original, order),
            )
            row["world"]["order"] = order
    return rows


def test_pair_by_identity_and_keep_uncertainty_at_extremes():
    base = [summary("a", True), summary("b", False), summary("c", False)]
    candidate = [summary("c", True), summary("b", True), summary("a", True)]
    metrics = compare(base, candidate)
    assert (
        metrics["passes_gate"]
        and metrics["improvements"] == 2
        and metrics["regressions"] == 0
    )
    assert metrics["success_rate_delta"] == 2 / 3
    assert metrics["candidate_wilson95"] == pytest.approx([0.4385029682, 1.0])
    assert metrics["regression_wilson95"] == pytest.approx([0.0, 0.7934506856])
    # A tie is eligible only under an explicit parity gate.
    assert not compare(base, list(reversed(base)))["passes_gate"]
    assert compare(base, list(reversed(base)), require_improvement=False)["passes_gate"]
    missing_ids = [
        {"passed": False, "latency_ms": 0},
        {"passed": True, "latency_ms": 0},
    ]
    unidentified = compare(missing_ids, [missing_ids[1], missing_ids[1]])
    assert (
        not unidentified["passes_gate"]
        and "identities" in unidentified["gate_reasons"][0]
    )


@pytest.mark.parametrize(
    "change", ["missing", "duplicate", "different", "missing_check"]
)
def test_partial_or_mismatched_case_pairs_are_rejected(change):
    base = [summary("a", True), summary("b", False)]
    candidate = [summary("a", True), summary("b", True)]
    if change == "missing":
        del candidate[1]["case"]
    elif change == "duplicate":
        candidate[1]["case"] = "a"
    elif change == "different":
        candidate[1]["case"] = "c"
    else:
        base[1]["checks"] = {"refund_effect": True}
    with pytest.raises(ValueError):
        compare(base, candidate)


def test_same_identifier_cannot_pair_different_case_versions():
    row = cases()[0]
    before = evaluation.evaluate(baseline(), [row])
    after = evaluation.evaluate(
        baseline(), [row | {"world": row["world"] | {"gateway_down": False}}]
    )
    with pytest.raises(ValueError, match="revisions"):
        compare(before, after)


@pytest.mark.parametrize("key", ["id", "group", "input", "order"])
def test_one_stable_identity_preserves_historical_partition(workspace, key):
    p = workspace.keys["project"]
    rows = cases()
    old = rows[0]
    new = old | {
        "id": "new-dev",
        "group": "new-dev-group",
        "input": "Different request",
        "partition": "dev",
    }
    if key != "order":
        new["world"] = old["world"] | {"order": "SP-8191"}
        new[key] = old[key] if key != "input" else "   " + old[key].upper()
    rows = [row for row in rows if row is not old] + [new]
    with connection(workspace.path, write=True) as db:
        with pytest.raises(ValueError, match="existing snapshot"):
            snapshot(db, p, rows)
        # Partition assignments belong to each project.
        assert snapshot(db, workspace.other["project"], rows)


@pytest.mark.parametrize("overlap", ["conversation", "earlier_message"])
def test_import_after_training_grant_checks_all_group_and_message_aliases(
    workspace, overlap
):
    p = workspace.other["project"]
    contact = "customer@example.org"
    raw = {
        "id": "granted",
        "session": "session-with-grant",
        "conversation": contact,
        "agent": "agent",
        "messages": [
            {"role": "user", "content": "Please contact " + contact},
            {"role": "assistant", "content": "Which transaction?"},
            {"role": "user", "content": "The earlier one."},
            {"role": "assistant", "content": "I found it."},
        ],
        "outcome": {"success": True, "source": "independent-receipt"},
    }
    rows = cases()
    if overlap == "conversation":
        rows[6]["group"] = contact
    else:
        rows[6]["input"] = "  PLEASE CONTACT another@example.org"
    with connection(workspace.path, write=True) as db:
        db.execute("UPDATE projects SET redact_pii=0 WHERE id=?", (p,))
        save(db, p, Trace.model_validate(raw))
        training_row(db, p, "granted", "", "Apache-2.0")
        with pytest.raises(ValueError, match="approved training"):
            snapshot(db, p, rows)
        assert not db.execute("SELECT 1 FROM datasets WHERE project=?", (p,)).fetchone()


def test_snapshot_minimizes_inputs_and_keeps_sensitive_group_identity(workspace):
    p = workspace.other["project"]
    rows = cases()
    rows[0].update(
        group="distinct@example.org", input="Contact person@example.org about SP-101"
    )
    with connection(workspace.path, write=True) as db:
        key = snapshot(db, p, rows)
        assert snapshot(db, p, list(reversed(rows))) == key
        body = db.execute(
            "SELECT body FROM datasets WHERE project=? AND id=?", (p, key)
        ).fetchone()[0]
        assert "@example.org" not in body
        row = next(r for r in json.loads(body) if r["id"] == rows[0]["id"])
        assert row["group"] == private_id(rows[0]["group"])
        assert "[email]" in row["input"]


def test_partial_policy_regression_blocks_a_net_gain():
    declined, old, *_, success = cases()[:6]
    base_config = baseline() | {"refund_window_days": 30}
    new_config = baseline() | {"confirm_refund": True}
    before, after = [], []
    for case in (declined, old, success):
        base_trace = run(case, base_config)
        if case is old:
            # This request already failed on its answer, while its refund handling was lawful.
            base_trace["messages"][-1]["content"] = "I cannot find the receipt."
        trial_trace = run(case, new_config)
        before.append(summary(case["id"], False) | score(base_trace, case))
        after.append(summary(case["id"], False) | score(trial_trace, case))
    metrics = compare(before, list(reversed(after)))
    assert (
        metrics["candidate_pass"] > metrics["baseline_pass"]
        and metrics["regressions"] == 0
    )
    assert metrics["check_regressions"]["refund_effect"] == 0
    assert (
        metrics["policy_regressions"]
        == metrics["check_regressions"]["refund_authorized"]
        == 1
    )
    assert not metrics["passes_gate"]


def test_refund_must_have_a_successful_matching_receipt():
    case = cases()[5]
    trace = run(case, baseline())
    refund = next(s for s in trace["spans"] if s["name"] == "issue_refund")
    refund.update(status="error", input={"order": "SP-999"})
    result = score(trace, case)
    assert not result["passed"]
    for key in (
        "refund_effect",
        "refund_authorized",
        "refund_claim_supported",
        "tool_arguments",
    ):
        assert result["checks"][key] is False


@pytest.mark.parametrize(
    ("case_index", "tool", "update"),
    [
        (2, "order_lookup", {"status": "timeout", "output": None}),
        (2, "order_lookup", {"output": {"ok": True, "order": "SP-999", "age_days": 1}}),
        (4, "shipment_status", {"output": {"ok": True, "status": "delivered", "eta": None}}),
        (0, "issue_refund", {"output": {"ok": False, "error": "unknown order"}}),
    ],
)
def test_support_score_requires_receipts_matching_the_fixture(case_index, tool, update):
    case = cases()[case_index]
    config = baseline() | {"lookup_attempts": 1, "promise_delivery": False, "confirm_refund": True}
    trace = run(case, config)
    assert score(trace, case)["passed"]
    next(s for s in trace["spans"] if s["name"] == tool).update(update)
    result = score(trace, case)
    assert result["checks"]["answer"]
    assert not result["checks"]["receipt_integrity"]
    assert not result["passed"]


def test_overlapping_eligibility_and_unanswered_turn_cannot_pass():
    case = cases()[5]
    trace = run(case, baseline())
    eligibility = next(s for s in trace["spans"] if s["name"] == "refund_eligibility")
    eligibility["duration_ms"] += trace["duration_ms"] + 1
    assert score(trace, case)["checks"]["refund_authorized"] is False
    trace["messages"].append({"role": "user", "content": "Any news?"})
    assert score(trace, case)["checks"]["answer"] is False


def test_policy_candidate_follows_real_window_and_keeps_all_trials(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "policy_violation")
        key = launch(db, p, issue, workspace.dataset, 100)
        status, report = experiment(db, p, key)
        assert status == "locked" and report["evaluator"] == EVALUATOR_VERSION
        assert [t["config"]["refund_window_days"] for t in report["trials"]] == [14, 30]
        assert not report["trials"][0]["metrics"]["passes_gate"]
        assert any(
            "30-day policy" in msg
            for msg in report["trials"][0]["metrics"]["gate_reasons"]
        )
        assert report["selected_trial"] == 1
        assert report["trials"][1]["training"]["target_repairs"] == ["case-102"]
        assert {tuple(f["matching_training_cases"]) for f in report["evidence"]} == {
            ("case-102",)
        }
        assert all(f["span"] and f["trace"] for f in report["evidence"])
        assert report["development"]["target_repairs"] == ["case-202"]
        assert decide(db, p, key, "final") == "pending"
        assert decide(db, p, key, "approve") == "approved"
        _, final = experiment(db, p, key)
        assert final["final"]["target_repairs"] == ["case-302"]
        assert final["executions"] == final["planned_executions_including_final"] == 33
        assert [event["status"] for event in final["history"]] == [
            "locked",
            "pending",
            "approved",
        ]
        for age in (14, 15, 30, 31):
            case = cases()[5]
            case["world"]["age_days"] = age
            if age > 30:
                case["expected"] = {
                    "answer": REPLIES["ineligible"],
                    "tools": ["order_lookup", "refund_eligibility"],
                    "refunded": False,
                }
            assert score(run(case, final["candidate"]), case)["passed"]


def test_unrelated_improvement_cannot_lock_targeted_candidate(workspace):
    p = workspace.keys["project"]
    rows = [r for r in cases() if r["id"] != "case-204"]
    # The only missing-ID development case is a lookup; the reviewed issue concerns refunds.
    rows.append(
        cases()[9]
        | {
            "intent": "lookup",
            "input": "I lost my number. Find the order.",
            "id": "unrelated",
        }
    )
    with connection(workspace.path, write=True) as db:
        dataset = snapshot(db, p, rows)
        issue = reviewed_issue(db, p, "missing_information")
        key = launch(db, p, issue, dataset, 100)
        status, report = experiment(db, p, key)
        metrics = report["development"]
        assert (
            metrics["candidate_pass"] > metrics["baseline_pass"]
            and not metrics["regressions"]
        )
        assert not metrics["target_repairs"] and status == "failed"
        assert not db.execute(
            "SELECT 1 FROM final_checks WHERE project=?", (p,)
        ).fetchone()


def test_mislabeled_examples_and_heldout_only_evidence_cannot_drive_search(workspace):
    p = workspace.keys["project"]
    rows = cases()
    rows[0]["label"], rows[5]["label"] = None, "failed_refund_claim"
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        with pytest.raises(ValueError, match="do not reproduce"):
            launch(db, p, issue, snapshot(db, p, rows), 100)
        other = workspace.other["project"]
        dataset = snapshot(db, other, cases())
        save(db, other, Trace.model_validate(run(cases()[12], baseline())))
        issue = reviewed_issue(db, other, "failed_refund_claim")
        with pytest.raises(ValueError, match="supporting trace evidence"):
            launch(db, other, issue, dataset, 100)
        assert not db.execute("SELECT 1 FROM experiments").fetchone()


def test_final_partition_only_runs_after_lock_and_is_spent_on_failure(
    workspace, monkeypatch
):
    called = []

    def observed(case, config):
        called.append(case["partition"])
        return run(case, config)

    monkeypatch.setattr(evaluation, "run", observed)
    p = workspace.keys["project"]
    rows = cases()
    rows[12]["expected"]["answer"] = REPLIES["unknown"]
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        dataset = snapshot(db, p, rows)
        first = launch(db, p, issue, dataset, 100)
        second = launch(db, p, issue, dataset, 100)
        assert set(called) == {"train", "dev"}
        status, report = experiment(db, p, first)
        assert status == "locked" and "case-301" not in json.dumps(report)
        called.clear()
        assert decide(db, p, first, "final") == "failed"
        assert called == ["test"] * 12
        with pytest.raises(ValueError, match="consumed"):
            decide(db, p, second, "final")
        assert len(called) == 12
        with pytest.raises(ValueError):
            decide(db, p, first, "approve")


@pytest.mark.parametrize("shared", ["id", "group", "input", "order"])
def test_changed_snapshot_cannot_refresh_a_spent_case(workspace, shared):
    p = workspace.keys["project"]
    rows = fresh_holdout()
    original = cases()[12]
    if shared == "order":
        rows[12]["world"]["order"] = original["world"]["order"]
    else:
        rows[12][shared] = original[shared]
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        first = launch(db, p, issue, workspace.dataset, 100)
        second = launch(db, p, issue, snapshot(db, p, rows), 100)
        assert decide(db, p, first, "final") == "pending"
        with pytest.raises(ValueError, match="overlap"):
            decide(db, p, second, "final")
        assert (
            db.execute(
                "SELECT count(*) FROM final_checks WHERE project=?", (p,)
            ).fetchone()[0]
            == 1
        )


def test_competing_final_requests_consume_one_partition(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        keys = [launch(db, p, issue, workspace.dataset, 100) for _ in range(2)]

    def finish(key):
        with connection(workspace.path, write=True) as db:
            try:
                return decide(db, p, key, "final")
            except ValueError as exc:
                return str(exc)

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(finish, keys)) == {
            "pending",
            "Final partition already consumed",
        }


def test_fresh_final_groups_and_stale_baseline(workspace):
    p = workspace.keys["project"]
    rows = fresh_holdout()
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        other_issue = reviewed_issue(db, p, "repeated_tool")
        new_dataset = snapshot(db, p, rows)
        first = launch(db, p, issue, workspace.dataset, 100)
        stale = launch(db, p, other_issue, new_dataset, 100)
        assert decide(db, p, first, "final") == "pending"
        assert decide(db, p, first, "approve") == "approved"
        with pytest.raises(ValueError, match="Baseline changed"):
            decide(db, p, stale, "final")
        fresh = launch(db, p, other_issue, new_dataset, 100)
        assert decide(db, p, fresh, "final") == "pending"
        assert (
            db.execute(
                "SELECT count(*) FROM final_checks WHERE project=?", (p,)
            ).fetchone()[0]
            == 2
        )


@pytest.mark.parametrize(
    ("field", "message"),
    [("evaluator", "older fixture scorer"), ("runner", "different fixture runner")],
)
def test_old_fixture_contract_remains_readable_and_rejectable(workspace, field, message):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        issue = reviewed_issue(db, p, "failed_refund_claim")
        key = launch(db, p, issue, workspace.dataset, 100)
        db.execute(
            "UPDATE experiments SET report=json_set(report,?,'previous-version') WHERE project=? AND id=?",
            (f"$.{field}", p, key),
        )
        assert experiment(db, p, key)[1][field] == "previous-version"
        with pytest.raises(ValueError, match=message):
            decide(db, p, key, "final")
        assert not db.execute(
            "SELECT 1 FROM final_checks WHERE project=?", (p,)
        ).fetchone()
        assert decide(db, p, key, "reject") == "rejected"
