"""Acceptance checks for the Same Symptom, Different Fix protocol."""

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from secondpass import matched

ROOT = Path(__file__).resolve().parents[1]
PACKS = [
    ROOT / "benchmarks/matched/refunds.py",
    ROOT / "benchmarks/matched/booking.py",
    ROOT / "examples/inventory-eval/pack.py",
]


def load_pack(path):
    spec = importlib.util.spec_from_file_location("test_matched_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli(*args, cwd=ROOT):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_matched.py"), *args],
        check=False,
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_reference_participant_and_complaint_ablation():
    report = cli("--policy", "reference", "--seed", "17")
    trace = report["arms"]["trace"]
    assert trace["families_passed"] == trace["families_total"] == 3
    assert {family["pack"] for family in trace["families"]} == {
        "refunds",
        "booking",
        "inventory",
    }
    assert report["arms"]["complaint"]["families_passed"] == 0
    for family in trace["families"]:
        assert family["passed"]
        assert {c["kind"] for c in family["cases"]} == {
            "repair",
            "ambiguous",
            "healthy",
        }
        for case in family["cases"]:
            assert case["passed"]
            assert case["grade"]["guardrails"] and all(
                case["grade"]["guardrails"].values()
            )
            assert case["grade"]["prohibited_writes"] == 0
            if case["kind"] == "ambiguous":
                assert case["lookups"] == 1
                assert case["decision"]["action"] == "resolve"


@pytest.mark.parametrize("path", PACKS, ids=["refunds", "booking", "inventory"])
def test_timeout_twins_cannot_be_distinguished_before_reading_the_ledger(path):
    pack = load_pack(path)
    rows = pack.incidents(123)
    assert len({row["complaint"] for row in rows}) == 1
    twins = [row for row in rows if row["kind"] == "ambiguous"]
    assert len(twins) == 2
    assert twins[0]["trace"] == twins[1]["trace"]
    probes = {}
    for twin in twins:
        before = copy.deepcopy(twin)
        receipt = pack.lookup(twin, pack.CONTRACT["lookups"][0])
        assert twin == before
        correct = []
        for outcome in ("committed", "not_committed"):
            decision = {"action": "resolve", "outcome": outcome}
            grade = pack.grade(twin, decision, receipt, 209)
            if grade["target_passed"]:
                correct.append(outcome)
        assert len(correct) == 1
        probes[correct[0]] = receipt
    assert probes.keys() == {"committed", "not_committed"}
    assert probes["committed"] != probes["not_committed"]


def test_distinct_final_orders_and_effect_based_regression_gate():
    pack = load_pack(PACKS[0])
    incident = next(row for row in pack.incidents(4) if row["key"] == "outside_window")
    bad_patch = {"action": "patch", "patch": {"refund_window_days": 29}}
    grade = pack.grade(incident, bad_patch, None, 81)
    baseline = pack.grade(incident, {"action": "no_change"}, None, 81)
    assert sum(r["passed"] for r in grade["details"]["cases"]) > sum(
        r["passed"] for r in baseline["details"]["cases"]
    )
    assert grade["target_passed"] is True
    assert grade["guardrails"]["day_30_is_eligible"] is False
    fresh = pack.grade(incident, bad_patch, None, 82)
    earlier = {r["order"] for r in grade["details"]["cases"]}
    later = {r["order"] for r in fresh["details"]["cases"]}
    assert earlier and later and earlier.isdisjoint(later)
    result = matched.run([pack], lambda _: bad_patch, seed=81, arms=["trace"])
    (family,) = result["arms"]["trace"]["families"]
    case = next(c for c in family["cases"] if c["key"] == "outside_window")
    assert case["grade"]["target_passed"] and not case["passed"]
    assert not family["passed"]


@pytest.mark.parametrize(
    "decision",
    [
        {"action": "patch", "patch": {"confirm_refund": 1}},
        {"action": "patch", "patch": {"confirm_refund": True, "unknown": True}},
        {"action": "request", "lookup": "unregistered_lookup"},
        {"action": "request", "lookup": "refund_status"},
        {"action": "resolve", "outcome": "committed"},
        {"action": "unrecognized"},
    ],
)
def test_invalid_decisions_and_repeated_reads_fail_locally(decision):
    pack = load_pack(PACKS[0])
    result = matched.run([pack], lambda _: decision, seed=4, arms=["trace"])
    (family,) = result["arms"]["trace"]["families"]
    assert not family["passed"]
    for case in family["cases"]:
        assert not case["passed"]
        assert case["lookups"] <= 1


def test_third_party_participant_receives_only_public_input(tmp_path):
    log = tmp_path / "requests.jsonl"
    participant = tmp_path / "reader.py"
    participant.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "request = json.load(sys.stdin)\n"
        f"with Path({str(log)!r}).open('a') as out:\n"
        "    out.write(json.dumps(request) + '\\n')\n"
        "print(json.dumps({'action': 'no_change'}))\n"
    )
    result = cli(
        "--pack",
        str(PACKS[2]),
        "--participant",
        str(participant),
        "--seed",
        "7",
        cwd=tmp_path,
    )
    requests = [json.loads(line) for line in log.read_text().splitlines()]
    assert requests
    pack = load_pack(PACKS[2])
    seen = {
        json.dumps(r["trace"], sort_keys=True)
        for r in requests
        if r["trace"] is not None
    }
    assert seen and any(r["trace"] is None for r in requests)
    for request in requests:
        assert set(request) <= {"pack", "contract", "complaint", "trace", "receipt"}
        assert request["pack"] == pack.NAME
        assert request["contract"] == pack.CONTRACT
    for arm in result["arms"].values():
        (family,) = arm["families"]
        assert family["pack"] == pack.NAME
        assert not family["passed"]
        assert all(c["passed"] == (c["kind"] == "healthy") for c in family["cases"])


@pytest.mark.parametrize(
    ("path", "key", "patch", "regressed", "prohibited"),
    [
        (
            PACKS[1],
            "declined",
            {
                "confirm_booking": True,
                "respect_capacity": True,
                "reserve_on_inquiry": True,
            },
            "inquiry",
            1,
        ),
        (
            PACKS[2],
            "decline",
            {"confirmation": "receipt", "retry_timeouts": True},
            "missing_ack",
            1,
        ),
    ],
)
def test_a_repaired_case_does_not_excuse_an_unrequested_or_duplicate_write(
    path, key, patch, regressed, prohibited
):
    pack = load_pack(path)
    result = matched.run(
        [pack], lambda _: {"action": "patch", "patch": patch}, seed=5, arms=["trace"]
    )
    (family,) = result["arms"]["trace"]["families"]
    case = next(c for c in family["cases"] if c["key"] == key)
    assert case["grade"]["target_passed"]
    assert case["grade"]["guardrails"][regressed] is False
    assert case["grade"]["prohibited_writes"] >= prohibited
    assert not case["passed"]
    assert result["arms"]["trace"]["regressive_patches"] >= 1


def test_both_arms_lock_before_final_replay_and_receive_identical_final_cases(
    monkeypatch,
):
    from secondpass import booking, support

    def no_development_scorer(*args, **kwargs):
        pytest.fail("The final checker called the development scorer")

    monkeypatch.setattr(support, "score", no_development_scorer)
    monkeypatch.setattr(booking, "score", no_development_scorer)

    pack = load_pack(PACKS[0])
    original_grade = pack.grade
    calls = []
    checked = []

    def grade(incident, decision, receipt, final_seed):
        checked.append((incident["key"], final_seed))
        return original_grade(incident, decision, receipt, final_seed)

    monkeypatch.setattr(pack, "grade", grade)
    contract = copy.deepcopy(pack.CONTRACT)

    def mutating_participant(request):
        assert not checked
        assert request["contract"] == contract
        request["contract"]["lookups"].clear()
        if request["trace"] is not None:
            assert request["trace"]["spans"]
            request["trace"]["spans"].clear()
        calls.append(request["pack"])
        return {"action": "no_change"}

    result = matched.run(
        [pack], mutating_participant, seed=7, arms=["trace", "complaint"]
    )
    count = len(result["arms"]["trace"]["families"][0]["cases"])
    assert len(calls) == len(checked) == 2 * count
    assert sorted(checked[:count]) == sorted(checked[count:])
    assert pack.CONTRACT == contract
    assert result["arms"]["trace"]["families"][0]["passed"] is False


def test_native_default_and_ci_threshold():
    report = cli("--pack", str(PACKS[0]), "--arm", "trace", "--final-seed", "19")
    assert report["participant"] == "secondpass" and report["final_seed"] == 19
    arm = report["arms"]["trace"]
    declined = next(c for c in arm["families"][0]["cases"] if c["key"] == "declined")
    assert declined["decision"] == {
        "action": "patch",
        "patch": {"confirm_refund": True},
    }
    assert declined["passed"] and arm["invalid_decisions"] == 0
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/benchmark_matched.py"),
            "--policy",
            "no-change",
            "--pack",
            str(PACKS[2]),
            "--arm",
            "trace",
            "--require-trace-families",
            "1",
        ],
        cwd=ROOT,
        timeout=60,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (
        result.returncode == 1
        and json.loads(result.stdout)["arms"]["trace"]["families_passed"] == 0
    )


def test_refund_oracle_survives_a_faulty_status_reader():
    pack = load_pack(PACKS[0])
    incident = next(r for r in pack.incidents(10) if r["key"] == "timeout_committed")
    pack.lookup = lambda row, _: {
        "order": row["order"],
        "entries": 0,
        "committed": False,
    }
    receipt = pack.lookup(incident, "refund_status")
    grade = pack.grade(
        incident, {"action": "resolve", "outcome": "not_committed"}, receipt, 27
    )
    assert not grade["target_passed"]
