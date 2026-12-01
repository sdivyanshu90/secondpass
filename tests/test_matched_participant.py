import json

from scripts.matched_participant import decide
from secondpass import evaluation, support


def test_native_participant_uses_observed_evidence_and_only_development(monkeypatch):
    case = next(c for c in support.cases() if c.get("label") == "failed_refund_claim")
    case = dict(case, id="observed", group="observed-session", input="Please refund SP-7523.",
                world={**case["world"], "order": "SP-7523"})
    request = {
        "pack": "refunds", "contract": {"patches": {"confirm_refund": [True]}, "lookups": []},
        "complaint": "I can't find my refund.", "trace": support.run(case, support.baseline()),
    }
    launch = evaluation.launch
    experiments = []

    def observe_launch(db, project, issue, dataset, budget):
        assert [r[0] for r in db.execute("SELECT id FROM traces")] == ["observed"]
        result = launch(db, project, issue, dataset, budget)
        status, report = db.execute(
            "SELECT status,report FROM experiments WHERE id=?", (result,)
        ).fetchone()
        assert status == "locked"
        assert {e["trace"] for e in json.loads(report)["evidence"]} == {"observed"}
        assert db.execute("SELECT COUNT(*) FROM final_checks").fetchone()[0] == 0
        assert db.execute("SELECT MAX(version) FROM artifacts").fetchone()[0] == 1
        experiments.append(result)
        return result

    monkeypatch.setattr(evaluation, "launch", observe_launch)
    assert decide(request, "secondpass") == {"action": "patch", "patch": {"confirm_refund": True}}
    assert decide({**request, "trace": None}, "secondpass") == {"action": "no_change"}
    request["trace"]["agent"] = "operator-warehouse"
    assert decide(request, "secondpass") == {"action": "no_change"}
    assert len(experiments) == 1
