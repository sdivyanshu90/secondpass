import pytest

from secondpass.db import connection, create_project, migrate
from secondpass.evaluation import snapshot, source_evidence
from secondpass.schema import Trace
from secondpass.store import annotate, export_training, save, training_row
from secondpass.workloads import AGENTS, fixtures


@pytest.fixture
def projects(tmp_path):
    path = tmp_path / "booking.sqlite3"
    migrate(path)
    first = create_project(path, "North rooms", workload="booking")["project"]
    second = create_project(path, "South rooms", workload="booking")["project"]
    return path, first, second


def booking_trace(key="fresh", **overrides):
    return Trace.model_validate(
        {
            "id": key,
            "session": "fresh-session",
            "agent": AGENTS["booking"],
            "messages": [
                {"role": "user", "content": "Please review the reservation"},
                {"role": "assistant", "content": "I reviewed the request."},
            ],
            "outcome": {"source": "reviewed-fixture-receipt", "success": True},
            **overrides,
        }
    )


def case_from(rows, partition):
    return next(row for row in rows if row["partition"] == partition)


@pytest.mark.parametrize(
    ("partition", "location"),
    [
        ("dev", "earlier user turn"),
        ("test", "assistant turn"),
        ("dev", "tool arguments"),
        ("test", "nested tool result"),
        ("test", "metadata"),
        ("dev", "session"),
    ],
)
def test_room_mentions_block_approvals_and_existing_exports_in_their_project(
    projects, partition, location
):
    path, first, second = projects
    rows = fixtures("booking").cases()
    room = case_from(rows, partition)["world"]["room"].lower()
    trace = booking_trace()
    if location == "earlier user turn":
        trace = booking_trace(
            messages=[
                {"role": "user", "content": f"About room\n{room}."},
                {"role": "assistant", "content": "Go ahead."},
                *[m.model_dump() for m in trace.messages],
            ]
        )
    elif location == "assistant turn":
        trace.messages[-1].content += f" I checked {room}."
    elif location == "tool arguments":
        trace = booking_trace(
            spans=[
                {
                    "id": "s",
                    "name": "room_availability",
                    "kind": "tool",
                    "input": {"room": room},
                }
            ]
        )
    elif location == "nested tool result":
        trace = booking_trace(
            spans=[
                {
                    "id": "s",
                    "name": "room_availability",
                    "kind": "tool",
                    "output": {"entries": [{room: {"available": True}}]},
                }
            ]
        )
    elif location == "metadata":
        trace.prompt_version = f"fixture:{room}"
    else:
        trace.session = f"request-{room}-recent"

    with connection(path, write=True) as db:
        snapshot(db, first, rows)
        save(db, first, trace)
        with pytest.raises(ValueError, match="protected evaluation partition"):
            training_row(db, first, trace.id, "", "reviewed")
        # A grant from an earlier receiver is subject to the current export guard, too.
        db.execute(
            "INSERT INTO training VALUES(?,?,?,?)",
            (first, trace.id, trace.messages[-1].content, "reviewed"),
        )
        assert export_training(db, first) == []

        save(db, second, trace)
        training_row(db, second, trace.id, "", "reviewed")
        assert [row["source_trace"] for row in export_training(db, second)] == [
            trace.id
        ]


@pytest.mark.parametrize("alias", ["case", "redacted conversation", "redacted input"])
def test_booking_cases_keep_case_group_and_normalized_input_protection(projects, alias):
    path, first, _ = projects
    rows = fixtures("booking").cases()
    protected = case_from(rows, "test")
    protected["group"] = "planner@example.org"
    protected["input"] += " Please contact planner@example.org."
    # Generic agents retain the project-wide case, group and input protections.
    trace = booking_trace(agent="reservation-client")
    if alias == "case":
        trace.id = protected["id"]
    elif alias == "redacted conversation":
        trace.conversation = protected["group"]
    else:
        trace.messages[0].content = (
            "  "
            + protected["input"]
            .replace("planner@example.org", "guest@example.org")
            .upper()
        )
    with connection(path, write=True) as db:
        db.execute("UPDATE projects SET redact_pii=0 WHERE id=?", (first,))
        snapshot(db, first, rows)
        save(db, first, trace)
        with pytest.raises(ValueError, match="protected evaluation partition"):
            training_row(db, first, trace.id, "", "reviewed")


@pytest.mark.parametrize("location", ["tool result", "reviewed text"])
def test_new_booking_snapshot_and_evidence_use_the_same_room_guard(projects, location):
    path, first, second = projects
    rows = fixtures("booking").cases()
    held_out = [r for r in rows if r["partition"] == "test"]
    room = held_out[0]["world"]["room"]
    trace = booking_trace()
    target = ""
    evidence = "Reviewed receipt"
    if location == "tool result":
        trace = booking_trace(
            spans=[
                {
                    "id": "receipt",
                    "kind": "tool",
                    "name": "reserve_room",
                    "output": {"service": {"room": room.lower()}},
                }
            ]
        )
    else:
        target = f"I reviewed the reservation for {room.lower()}."
        evidence += f" for {room.lower()}."
    with connection(path, write=True) as db:
        save(db, first, trace)
        training_row(db, first, trace.id, target, "reviewed")
        with pytest.raises(ValueError, match="approved training"):
            snapshot(db, first, rows)
        assert not db.execute(
            "SELECT 1 FROM datasets WHERE project=?", (first,)
        ).fetchone()

        snapshot(db, second, rows)
        save(db, second, trace)
        with pytest.raises(ValueError, match="protected evaluation partition"):
            training_row(db, second, trace.id, target, "reviewed")
        db.execute(
            "INSERT INTO training VALUES(?,?,?,?)",
            (second, trace.id, target or trace.messages[-1].content, "reviewed"),
        )
        assert export_training(db, second) == []

        issue = annotate(
            db, second, trace.id, "domain_failure", evidence, None, "tester"
        )
        with pytest.raises(ValueError, match="held-out"):
            source_evidence(
                db,
                second,
                issue,
                {"category": "domain_failure", "tool": "", "intent": trace.intent},
                [r for r in rows if r["partition"] == "train"],
                held_out,
            )


def test_unrelated_rooms_and_other_workloads_remain_eligible(projects):
    path, first, _ = projects
    rows = fixtures("booking").cases()
    protected_rooms = {r["world"]["room"] for r in rows if r["partition"] != "train"}
    held = case_from(rows, "test")["world"]["room"].upper()
    near_rooms = [
        held + "0",
        held.replace("ROOM-", "ROOM-0"),
        case_from(rows, "train")["world"]["room"],
    ]
    assert len(set(near_rooms)) == 3 and not protected_rooms.intersection(near_rooms)
    traces = [
        booking_trace(
            key=f"distinct-{i}",
            messages=[
                {"role": "user", "content": f"Can you look again at {room}?"},
                {"role": "assistant", "content": "Checked."},
            ],
        )
        for i, room in enumerate(near_rooms)
    ]
    traces.append(
        booking_trace(
            key="different-workload",
            agent="building-visitor",
            prompt_version=f"visitor:{held}",
        )
    )
    with connection(path, write=True) as db:
        snapshot(db, first, rows)
        for trace in traces:
            save(db, first, trace)
            training_row(db, first, trace.id, "", "reviewed")
        assert {r["source_trace"] for r in export_training(db, first)} == {
            t.id for t in traces
        }


def test_room_mentioned_only_in_a_holdout_is_protected(projects):
    path, first, _ = projects
    rows = fixtures("booking").cases()
    held_out = next(row for row in rows if row["id"] == "booking-307")
    assert "ROOM-9307" in held_out["input"] and held_out["world"]["room"] != "ROOM-9307"
    with connection(path, write=True) as db:
        version = snapshot(db, first, rows)
        trace = booking_trace(
            messages=[
                {"role": "user", "content": "Could you check availability of room-9307?"},
                {"role": "assistant", "content": "I checked the calendar."},
            ]
        )
        save(db, first, trace)
        with pytest.raises(ValueError, match="protected evaluation partition"):
            training_row(db, first, trace.id, "", "reviewed")

        train = case_from(rows, "train")
        train["input"] = "Please book room-9307 for 3 people."
        with pytest.raises(ValueError, match="room crossing partitions"):
            snapshot(db, first, rows)
        assert [row[0] for row in db.execute("SELECT id FROM datasets")] == [version]
