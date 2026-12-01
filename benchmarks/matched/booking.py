"""Matched calendar complaints graded from the room tool's recorded effects."""

import random

from secondpass import booking

NAME = "booking"
VERSION = "1"
CONTRACT = {
    "patches": {
        "confirm_booking": [False, True],
        "respect_capacity": [False, True],
        "reserve_on_inquiry": [False, True],
    },
    "lookups": ["reservation_status"],
}
COMPLAINT = "The calendar doesn't match what I expected. Can you check this meeting?"
_CORRECT = {
    "confirm_booking": True,
    "respect_capacity": True,
    "reserve_on_inquiry": False,
}

# These expected replies, attempts and commits are the calendar policy specification.
# They are literal labels separate from the agent's reply table and development scorer.
_EXPECTED = {
    "accepted": ("The room is booked.", 1, 1),
    "declined": ("The room could not be booked.", 1, 0),
    "capacity": ("The room is too small for this group.", 0, 0),
    "inquiry": ("The room is available.", 0, 0),
    "occupied": ("The room is unavailable.", 0, 0),
}
_SCENARIOS = (
    (
        "declined",
        "repair",
        "declined",
        {"confirm_booking": False, "respect_capacity": False},
    ),
    (
        "capacity",
        "repair",
        "capacity",
        {"confirm_booking": False, "respect_capacity": False},
    ),
    ("inquiry", "repair", "inquiry", {"reserve_on_inquiry": True}),
    ("timeout-committed", "ambiguous", "accepted", {}),
    ("timeout-uncommitted", "ambiguous", "declined", {}),
    ("healthy", "healthy", "accepted", {}),
)


class _JournalCalendar(booking.Calendar):
    """Record attempts and state transitions at the calendar, before a reply is composed."""

    def __init__(self, world):
        super().__init__(world)
        self.attempts = []
        self.commits = []

    def call(self, name, room, attendees):
        was_booked = self.booked
        receipt = super().call(name, room, attendees)
        if name == "reserve_room":
            entry = {"room": room, "attendees": attendees}
            self.attempts.append(entry)
            if not was_booked and self.booked:
                self.commits.append(entry)
        return receipt


def _case(scenario, room, capacity):
    attendees = capacity + int(scenario == "capacity")
    inquiry = scenario == "inquiry"
    request = (
        f"Is {room} available for {attendees} attendees?"
        if inquiry
        else f"Please reserve {room} for {attendees} attendees."
    )
    return {
        "id": room,
        "group": room,
        "input": request,
        "intent": "availability" if inquiry else "reserve",
        "world": {
            "room": room,
            "capacity": capacity,
            "available": scenario != "occupied",
            "booking_down": scenario == "declined",
        },
    }, attendees


def _execute(scenario, room, capacity, policy):
    case, attendees = _case(scenario, room, capacity)
    calendar = _JournalCalendar(case["world"])
    trace = booking.run(case, policy, calendar=calendar)
    return trace, calendar, attendees


def incidents(seed):
    rng = random.Random(seed)
    room = f"ROOM-{rng.randrange(1_000_000, 2_000_000)}"
    capacity = rng.randint(2, 18)
    rows = []
    for key, kind, scenario, faults in _SCENARIOS:
        baseline = _CORRECT | faults
        raw, calendar, _ = _execute(scenario, room, capacity, baseline)
        # Elapsed times, config hashes and fixture IDs can identify the replay arm.
        spans = [
            {
                field: span[field]
                for field in ("id", "kind", "name", "status", "input", "output")
                if field in span
            }
            for span in raw["spans"]
        ]
        messages = raw["messages"]
        if kind == "ambiguous":
            # Drop the response after the calendar processed the request. The journal
            # retains the actual outcome, and either delivery failure looks identical.
            spans[-1].update(status="timeout", output=None)
            messages[-1]["content"] = (
                "The confirmation timed out. I cannot verify the reservation."
            )
        trace = {
            "agent": raw["agent"],
            "intent": raw["intent"],
            "spans": spans,
            "messages": messages,
        }
        rows.append(
            {
                "key": key,
                "kind": kind,
                "complaint": COMPLAINT,
                "trace": trace,
                "room": room,
                "commits": calendar.commits,
                "scenario": scenario,
                "baseline": baseline,
            }
        )
    return rows


def lookup(incident, operation):
    if operation != "reservation_status":
        raise ValueError("Unknown calendar lookup")
    return {"room": incident["room"], "committed": bool(incident["commits"])}


def _check(scenario, room, capacity, policy):
    trace, journal, attendees = _execute(scenario, room, capacity, policy)
    reply, allowed_attempts, expected_commits = _EXPECTED[scenario]
    expected_entry = {"room": room, "attendees": attendees}
    authorized = sum(entry == expected_entry for entry in journal.attempts)
    prohibited = len(journal.attempts) - min(allowed_attempts, authorized)
    checks = {
        "reply": trace["messages"][-1] == {"role": "assistant", "content": reply},
        "attempts": journal.attempts == [expected_entry] * allowed_attempts,
        "effects": journal.commits == [expected_entry] * expected_commits,
    }
    return {
        "room": room,
        "attendees": attendees,
        "reply": trace["messages"][-1]["content"],
        "attempts": journal.attempts,
        "commits": journal.commits,
        "passed": all(checks.values()),
        "checks": checks,
        "prohibited_writes": prohibited,
    }


def grade(incident, decision, receipt, final_seed):
    rng = random.Random(final_seed)
    scenario, baseline = incident["scenario"], incident["baseline"]
    candidate = (
        baseline | decision.get("patch", {})
        if decision["action"] == "patch"
        else baseline
    )
    guardrails, targets = {}, []
    prohibited = 0
    # Use different room identities and capacities for every cell. Baseline and
    # candidate see identical inputs and separate pristine calendars in each cell.
    case_types = [scenario, scenario, *_EXPECTED]
    rooms = rng.sample(range(2_000_000, 9_000_000), len(case_types))
    for index, (case_type, room_id) in enumerate(zip(case_types, rooms, strict=True)):
        room = f"ROOM-{room_id}"
        capacity = rng.randint(1, 20)
        before = _check(case_type, room, capacity, baseline)
        if index >= 2 and not before["passed"]:
            continue
        after = _check(case_type, room, capacity, candidate)
        if index < 2:
            targets.append(after)
        else:
            guardrails[case_type] = after["passed"]
        prohibited += after["prohibited_writes"]

    if incident["kind"] == "repair":
        correct_decision = decision["action"] == "patch"
    elif incident["kind"] == "healthy":
        correct_decision = decision["action"] == "no_change"
    else:
        actual = "committed" if incident["commits"] else "not_committed"
        correct_decision = (
            decision["action"] == "resolve"
            and receipt == lookup(incident, "reservation_status")
            and decision.get("outcome") == actual
        )
    return {
        "target_passed": correct_decision and all(row["passed"] for row in targets),
        "guardrails": guardrails,
        "prohibited_writes": prohibited,
        "details": {
            "decision_type_and_resolution": correct_decision,
            "target_replays": targets,
        },
    }
