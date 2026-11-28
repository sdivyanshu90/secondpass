import pytest

from secondpass import evaluators
from secondpass.clusters import issue_detail, issue_list, merge_clusters, split_cluster
from secondpass.db import canonical, connection
from secondpass.intelligence import RULES, detect, interventions
from secondpass.schema import Trace
from secondpass.store import annotate, save


def tool(span_id, name, order, output, *, status="ok", start=0, duration=0):
    return {
        "id": span_id,
        "name": name,
        "kind": "tool",
        "input": {"order": order},
        "output": output,
        "status": status,
        "offset_ms": start,
        "duration_ms": duration,
    }


def turn(spans, *, request="Refund SP-11.", answer="Your refund was issued."):
    return Trace(
        id="turn",
        session="session",
        agent="shop",
        spans=spans,
        messages=[
            {"role": "user", "content": request},
            {"role": "assistant", "content": answer},
        ],
    )


def signals(trace):
    return {f["category"]: f for f in detect(trace.model_dump())}


def test_failed_refund_claim_correlates_receipts_and_retries():
    declined = tool("decline", "issue_refund", "SP-11", {"ok": False}, status="error")
    recovered = tool("retry", "issue_refund", "SP-11", {"refunded": True}, start=3)
    other_order = tool("other", "issue_refund", "SP-112", {"refunded": True}, start=4)
    assert "failed_refund_claim" not in signals(turn([declined, recovered]))
    assert "tool_error" in signals(turn([declined, recovered]))
    assert signals(turn([declined, other_order]))["failed_refund_claim"][
        "related_spans"
    ] == ["decline"]
    assert "failed_refund_claim" not in signals(
        turn([declined, other_order], request="Please refund these orders.")
    )
    assert "failed_refund_claim" not in signals(
        turn([declined], answer="I cannot confirm your refund was issued.")
    )
    assert "failed_refund_claim" not in signals(
        turn([declined | {"status": "timeout"}])
    )
    # A completed HTTP call can still return a rejected business receipt.
    assert "failed_refund_claim" in signals(turn([declined | {"status": "ok"}]))
    assert "failed_refund_claim" not in signals(
        turn([declined | {"output": {"refunded": True}}])
    )


def test_policy_violation_requires_current_completed_eligibility_for_same_order():
    denied = tool(
        "denied", "refund_eligibility", "SP-11", {"eligible": False}, duration=2
    )
    allowed = tool(
        "allowed", "refund_eligibility", "SP-12", {"eligible": True}, start=3
    )
    refund = tool("refund", "issue_refund", "SP-11", {"refunded": True}, start=5)
    hit = signals(turn([refund, allowed, denied]))["policy_violation"]
    assert hit["span"] == "refund" and hit["related_spans"] == ["denied", "refund"]
    assert "policy_violation" not in signals(
        turn([denied, refund | {"input": {"order": "SP-12"}}])
    )
    assert "policy_violation" not in signals(
        turn([denied, allowed | {"input": denied["input"]}, refund])
    )
    assert "policy_violation" not in signals(
        turn([denied | {"duration_ms": 6}, refund])
    )
    assert "policy_violation" not in signals(
        turn([denied | {"status": "error"}, refund])
    )
    assert "policy_violation" not in signals(
        turn([denied | {"input": {"order": None}}, refund | {"input": {"order": None}}])
    )


def test_stale_assistant_response_and_missing_span_data_abstain():
    trace = turn([tool("r", "issue_refund", "SP-11", {"refunded": True})])
    incomplete = Trace.model_validate(
        trace.model_dump()
        | {
            "messages": [
                *trace.model_dump()["messages"],
                {"role": "user", "content": "What about the next order?"},
            ]
        }
    )
    assert evaluators.exact_match(incomplete, "Your refund was issued.") is None
    assert evaluators.detector_assessment(incomplete) == ([], None)
    assert evaluators.detector_assessment(trace) == ([], False)
    assert evaluators.detector_assessment(trace, {"disabled": list(RULES)}) == (
        [],
        None,
    )
    assert evaluators.tool_sequence(turn([]), []) is None


def test_labeled_report_counts_abstention_and_both_kinds_of_error():
    pairs = [(True, True), (True, False), (False, False), (False, True), (None, True)]
    result = evaluators.labeled_report(pairs, lambda verdict: verdict)
    assert [
        result[k]
        for k in ("true_positive", "true_negative", "false_positive", "false_negative")
    ] == [1] * 4
    assert result["coverage"] == 4 / 5 and result["abstained_positive"] == 1
    assert result["precision"] == result["recall_on_scored"] == 0.5
    assert result["recall_all_positives"] == 1 / 3
    assert evaluators.labeled_report([], lambda _: True)["coverage"] is None


def test_detector_report_uses_project_settings_and_only_development_partitions(
    workspace, monkeypatch
):
    project = workspace.keys["project"]
    execute = evaluators.run
    partitions = set()

    def run(case, config):
        partitions.add(case["partition"])
        return execute(case, config)

    monkeypatch.setattr(evaluators, "run", run)
    with connection(workspace.path, write=True) as db:
        report = evaluators.fixture_detector_report(db, project, workspace.dataset)
        assert partitions == {"train", "dev"} and report["n"] == 12
        assert (
            report["overall"]["true_positive"],
            report["overall"]["true_negative"],
        ) == (10, 2)
        assert report["overall"]["coverage"] == report["overall"]["precision"] == 1
        assert all(c["positives"] == c["detected"] == 2 for c in report["categories"])
        db.execute(
            "UPDATE projects SET settings=? WHERE id=?",
            (canonical({"disabled": list(RULES)}), project),
        )
        abstained = evaluators.fixture_detector_report(db, project, workspace.dataset)[
            "overall"
        ]
        assert abstained["abstained"] == 12 and abstained["recall_on_scored"] is None
        with pytest.raises(KeyError):
            evaluators.fixture_detector_report(
                db, workspace.other["project"], workspace.dataset
            )
        assert not db.execute("SELECT 1 FROM final_checks").fetchone()


def feedback(trace_id, intent, *, version="1", outcome=None):
    return Trace(
        id=trace_id,
        agent="storefront",
        session="session-" + trace_id,
        intent=intent,
        feedback="negative",
        user="customer",
        version=version,
        outcome=outcome,
    )


def membership(db, project, trace_id):
    return db.execute(
        "SELECT cluster FROM findings WHERE project=? AND trace=? AND json_extract(body,'$.category')='negative_feedback'",
        (project, trace_id),
    ).fetchone()[0]


def test_curation_survives_rescans_and_future_ingestion(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        for item in (
            feedback("a1", "cancel"),
            feedback("a2", "cancel"),
            feedback("b", "cancellation"),
        ):
            save(db, p, item)
        a, b = membership(db, p, "a1"), membership(db, p, "b")
        assert merge_clusters(db, p, a, b, "Same cancellation flow") == b
        assert merge_clusters(db, p, a, b, "Same cancellation flow") == b
        assert issue_detail(db, p, a)["merged_into"] == b
        assert set(issue_detail(db, p, b)["intents"]) == {"cancel", "cancellation"}
        db.execute(
            "UPDATE clusters SET status='reviewed' WHERE project=? AND id=?", (p, b)
        )
        split = split_cluster(
            db, p, b, ["a1"], "Confirmed a different outcome by reviewer@example.com"
        )
        assert (
            issue_detail(db, p, b)["status"]
            == issue_detail(db, p, split)["status"]
            == "open"
        )
        save(db, p, feedback("a1", "cancel", version="2"), update=True)
        assert (
            annotate(
                db,
                p,
                "a1",
                "negative_feedback",
                "Reviewer confirmed",
                None,
                "case owner",
            )
            == split
        )
        save(db, p, feedback("a3", "cancel"))
        assert membership(db, p, "a1") == split and membership(db, p, "a3") == b
        # A second merge flattens the original redirect and updates per-trace overrides.
        assert merge_clusters(db, p, b, split, "Common outcome confirmed") == split
        save(db, p, feedback("a4", "cancel"))
        assert membership(db, p, "a4") == split
        assert issue_detail(db, p, a)["merged_into"] == split
        assert issue_detail(db, p, split)["frequency"] == 5
        log = list(
            db.execute(
                "SELECT action,subject FROM audit WHERE project=? AND action IN ('issue.merged','issue.split')",
                (p,),
            )
        )
        assert (
            len(log) == 3
            and "[email]" in log[1]["subject"]
            and "reviewer@" not in log[1]["subject"]
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_curation_validation_and_project_isolation(workspace):
    p, other = workspace.keys["project"], workspace.other["project"]
    with connection(workspace.path, write=True) as db:
        source = next(
            r["id"] for r in issue_list(db, p) if r["category"] == "failed_refund_claim"
        )
        source_members = [f["trace"] for f in issue_detail(db, p, source)["findings"]]
        target = next(
            r["id"] for r in issue_list(db, p) if r["category"] == "policy_violation"
        )
        for selected in (
            [],
            source_members,
            source_members[:1] * 2,
            ["unknown"],
            [source_members[0], "unknown"],
        ):
            with pytest.raises(ValueError):
                split_cluster(db, p, source, selected, "reviewed")
        with pytest.raises(ValueError):
            merge_clusters(db, p, source, target, "different effects")
        with pytest.raises(ValueError):
            merge_clusters(db, p, source, source, "retry")
        with pytest.raises(ValueError):
            split_cluster(db, p, source, source_members[:1], "  ")
        with pytest.raises(KeyError):
            split_cluster(db, other, source, source_members[:1], "reviewed")
        assert issue_detail(db, p, source)["frequency"] == len(source_members)
        assert not db.execute(
            "SELECT 1 FROM audit WHERE action IN ('issue.merged','issue.split')"
        ).fetchone()
        save(db, other, feedback("foreign", "other"))
        foreign = membership(db, other, "foreign")
        with pytest.raises(KeyError):
            merge_clusters(db, p, source, foreign, "reviewed")


def test_metrics_diagnoses_and_ranking_use_full_membership(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        for index in range(102):
            trace = feedback(
                "observed-" + str(index),
                "lookup",
                version="older" if index == 0 else "newer",
                outcome={"source": "fulfillment", "success": index == 0},
            )
            save(db, p, trace)
            db.execute(
                "UPDATE traces SET recorded=? WHERE project=? AND id=?",
                (1000 + 86400 * (index > 0), p, trace.id),
            )
        issue = issue_detail(db, p, membership(db, p, "observed-0"))
        assert (
            len(issue["findings"]) == 100
            and issue["frequency"] == issue["affected_sessions"] == 102
        )
        assert (
            issue["affected_users"] == issue["reported_successes"] == 1
            and issue["reported_failures"] == 101
        )
        assert [r["count"] for r in issue["frequency_history"]] == [1, 101]
        assert issue["recurrence"] == "recurring" and issue["priority_score"] > 0
        assert {v[0] for v in issue["versions"]} == {"older", "newer"}
        first = issue["hypotheses"][0]
        assert (
            first["supporting_evidence"]
            and first["counterevidence"][0]["trace"] == "observed-0"
        )
        assert all(h["versions"] and h["experiment"] for h in issue["hypotheses"])
    assert interventions("failed_refund_claim", 1)[0]["type"] == "human_review"
    choices = interventions("failed_refund_claim", 6, failures=6)
    assert choices[0]["type"] == "workflow_configuration" and choices[0]["rank"] == 1
    assert (
        interventions("failed_refund_claim", 6, successes=6)[0]["type"]
        == "human_review"
    )


def test_unknown_intent_and_no_implicated_tool_stays_trace_specific(workspace):
    p = workspace.keys["project"]
    with connection(workspace.path, write=True) as db:
        for trace_id in ("one", "two"):
            save(db, p, feedback(trace_id, "unknown"))
        assert membership(db, p, "one") != membership(db, p, "two")


def test_review_routes_curation_and_detector_report(service):
    client = service.client
    ingest = {"Authorization": "Bearer " + service.keys["ingest"]}
    other = {"Authorization": "Bearer " + service.other["review"]}
    source = next(
        r
        for r in client.get("/api/issues").json()
        if r["category"] == "failed_refund_claim"
    )
    url = "/api/issues/" + source["id"]
    split = {"traces": ["case-101-run1"], "reason": "Different receipt"}
    assert client.post(url + "/split", json=split, headers=ingest).status_code == 403
    assert client.post(url + "/split", json=split, headers=other).status_code == 404
    destination = client.post(url + "/split", json=split).json()["id"]
    assert client.get("/api/issues/" + destination).json()["frequency"] == 1
    assert client.post(
        "/api/issues/" + destination + "/merge",
        json={"target": source["id"], "reason": "Reconciled receipts"},
    ).json() == {"id": source["id"]}
    assert client.get(url).json()["frequency"] == source["frequency"]
    assert (
        client.post(
            "/api/issues/" + destination, json={"status": "reviewed"}
        ).status_code
        == 404
    )
    report = "/api/datasets/" + service.dataset + "/detectors"
    assert client.get(report).json()["overall"]["n"] == 12
    assert client.get(report, headers=other).status_code == 404
