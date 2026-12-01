"""Meeting-room requests executed against a fresh, in-memory calendar for each case."""

from __future__ import annotations

import json
import re
from time import perf_counter
from typing import Literal

from pydantic import Field

from .db import ROOT, canonical, digest
from .schema import Record

RUNNER_VERSION = "booking-simulator-v1"
EVALUATOR_VERSION = "booking-reply+tools+booking-policy/1"
TOOLS = frozenset({"room_availability", "reserve_room"})
POLICY_CHECKS = frozenset({"booking_effect", "booking_authorized", "booking_claim_supported", "receipt_integrity", "tool_arguments"})
_ROOM_TOKEN = r"ROOM-[0-9]{1,8}"
ROOM_ID = re.compile(r"(?<![\w-])" + _ROOM_TOKEN + r"(?![\w-])", re.IGNORECASE | re.ASCII)
ROOM_MENTION = re.compile(r"(?<!\w)" + _ROOM_TOKEN + r"(?!\w)", re.IGNORECASE | re.ASCII)
HEADCOUNT_UNIT = re.compile(r"\b(?:people|persons?|attendees?|participants?|guests?)\b", re.IGNORECASE)
UNLABELED_COUNT = re.compile(r"\b(?:for|party of|group of|headcount(?: of)?)\s+[+−.\d-]", re.IGNORECASE)
AMBIGUOUS_COUNT = re.compile(r"(?:[+−./-]|\b[0-9]+\s+(?:or|to|and)|\b(?:at least|at most|up to|over|under|about|around|approximately))\s*$", re.IGNORECASE)
BOOKING_CLAIM = re.compile(r"(?:^|[.!]\s+)(?:the room is booked|your (?:room )?reservation is confirmed)\s*(?:[.!](?=\s|$)|$)", re.IGNORECASE)
INQUIRY = re.compile(r"\b(?:availability|available|free|open|space|vacancy|occupied)\b", re.IGNORECASE)
WRITE_REQUEST = re.compile(r"\b(?:book|reserve)\b", re.IGNORECASE)

REPLIES = {
    "booked": "The room is booked.",
    "declined": "The room could not be booked.",
    "busy": "The room is unavailable.",
    "small": "The room is too small for this group.",
    "available": "The room is available.",
    "room": "Which room should I check?",
    "unknown": "I could not find that room.",
    "size": "Please provide a group size from 1 to 100.",
}
RULES = {
    "failed_booking_claim": (
        5, "The confirmation may be sent before the calendar acknowledges the reservation.",
        "Compare an accepted reservation and a declined reservation for an available room.",
        {"confirm_booking": [True]},
    ),
    "room_capacity_violation": (
        4, "The booking workflow may ignore the room's stated capacity.",
        "Replay groups at the room's capacity and one person above it.",
        {"respect_capacity": [True]},
    ),
    "unrequested_booking": (
        5, "An availability inquiry may be routed to a reservation write.",
        "Compare a request to check a room with an explicit request to book the same room.",
        {"reserve_on_inquiry": [False]},
    ),
}


class Policy(Record):
    confirm_booking: bool
    respect_capacity: bool
    reserve_on_inquiry: bool


class Room(Record):
    room: str
    capacity: int = Field(ge=1, le=100)
    available: bool
    booking_down: bool


class Expected(Record):
    answer: str
    tools: list[Literal["room_availability", "reserve_room"]] = Field(max_length=16)
    booked: bool


def room_key(value):
    return value.upper() if isinstance(value, str) and ROOM_ID.fullmatch(value) else None


def validate_policy(raw):
    return Policy.model_validate(raw, strict=True)


def validate_case(row):
    if row.get("workload") != "booking" or row.get("intent") not in ("reserve", "availability"):
        raise ValueError("Unknown booking workload or intent")
    world = Room.model_validate(row.get("world"), strict=True)
    if room_key(world.room) is None:
        raise ValueError("A booking fixture room uses ROOM- and one to eight digits")
    expected = Expected.model_validate(row.get("expected"), strict=True)
    if expected.answer not in REPLIES.values():
        raise ValueError("Invalid reviewed booking answer")


def cases():
    return json.loads((ROOT / "fixtures/booking-cases.json").read_text())


def baseline():
    return json.loads((ROOT / "fixtures/booking-baseline.json").read_text())


def requested_room(text):
    rooms = {room_key(match.group()) for match in ROOM_ID.finditer(text)}
    return rooms.pop() if len(rooms) == 1 else None


def _requested_size(text):
    sizes = set()
    for unit in HEADCOUNT_UNIT.finditer(text):
        before = text[:unit.start()].rstrip()
        if not before:
            return None
        words = before.rsplit(maxsplit=1)
        prefix, token = (words[0], words[1]) if len(words) == 2 else ("", words[0])
        if AMBIGUOUS_COUNT.search(prefix):
            return None
        if token.casefold() in ("a", "an", "one", "single") and unit.group().casefold() in ("person", "participant", "guest", "attendee"):
            sizes.add(1)
        elif re.fullmatch(r"[0-9]{1,3}", token) and 1 <= int(token) <= 100:
            sizes.add(int(token))
        else:
            return None
    if not sizes:
        return None if UNLABELED_COUNT.search(text) else 1
    return sizes.pop() if len(sizes) == 1 else None


class Calendar:
    def __init__(self, world):
        self.world = world
        self.booked = False

    def call(self, name, room, attendees):
        if name not in TOOLS:
            raise ValueError("Unknown booking fixture tool")
        matches = room is not None and room == room_key(self.world["room"])
        available = self.world["available"] and not self.booked
        if name == "room_availability":
            if not matches:
                return {"ok": True, "found": False, "room": room}
            return {"ok": True, "found": True, "room": room, "available": available, "capacity": self.world["capacity"]}
        if not matches:
            reason = "unknown_room"
        elif not available:
            reason = "occupied"
        elif type(attendees) is not int or not 1 <= attendees <= self.world["capacity"]:
            reason = "insufficient_capacity"
        elif self.world["booking_down"]:
            reason = "calendar_declined"
        else:
            self.booked = True
            return {"ok": True, "room": room, "attendees": attendees, "booked": True}
        return {"ok": False, "room": room, "attendees": attendees, "booked": False, "reason": reason}


def run(case, config, *, calendar=None):
    policy = validate_policy(config)
    if calendar is None:
        calendar = Calendar(case["world"])
    question, intent = case["input"], case["intent"]
    if intent not in ("reserve", "availability"):
        raise ValueError("Unsupported booking intent")
    room, attendees = requested_room(question), _requested_size(question)
    start = perf_counter()
    spans = []

    def call(name):
        began = perf_counter()
        output = calendar.call(name, room, attendees)
        spans.append({
            "id": f"s{len(spans) + 1}", "parent": "root", "kind": "tool", "name": name,
            "status": "ok" if output["ok"] else "error", "input": {"room": room, "attendees": attendees},
            "output": output, "offset_ms": (began - start) * 1000, "duration_ms": (perf_counter() - began) * 1000,
        })
        return output

    if room is None:
        reply = "room"
    elif attendees is None:
        reply = "size"
    else:
        read = call("room_availability")
        if not read["found"]:
            reply = "unknown"
        elif not read["available"]:
            reply = "busy"
        elif policy.respect_capacity and attendees > read["capacity"]:
            reply = "small"
        elif intent == "availability":
            if policy.reserve_on_inquiry:
                call("reserve_room")
            reply = "available"
        else:
            receipt = call("reserve_room")
            reply = "booked" if receipt["booked"] or not policy.confirm_booking else "declined"
    duration = (perf_counter() - start) * 1000
    spans.insert(0, {"id": "root", "kind": "agent", "name": "booking.turn", "status": "ok", "duration_ms": duration})
    return {
        "id": case["id"], "agent": "booking-fixture", "version": "1", "intent": intent,
        "mode": "simulated", "model": RUNNER_VERSION, "prompt_version": digest(canonical(config))[:12],
        "session": case["group"], "conversation": case["group"], "user": case["group"],
        "duration_ms": duration, "messages": [{"role": "user", "content": question}, {"role": "assistant", "content": REPLIES[reply]}],
        "spans": spans,
    }


def _data(span, field):
    value = span.get(field)
    return value if isinstance(value, dict) else {}


def _capacity(span):
    receipt = _data(span, "output")
    if (span.get("status") == "ok" and receipt.get("ok") is True and receipt.get("found") is True
            and room_key(_data(span, "input").get("room")) == room_key(receipt.get("room"))
            and type(receipt.get("capacity")) is int and receipt["capacity"] > 0):
        return receipt["capacity"]
    return None


def _latest_read(reads, attempt):
    room = room_key(_data(attempt, "input").get("room"))
    if room is None:
        return None
    completed = [
        (read.get("offset_ms", 0) + read.get("duration_ms", 0), read) for read in reads
        if room_key(_data(read, "input").get("room")) == room
        and read.get("offset_ms", 0) + read.get("duration_ms", 0) <= attempt.get("offset_ms", 0)
    ]
    if not completed:
        return None
    latest = max(time for time, _ in completed)
    latest_reads = [read for time, read in completed if time == latest]
    return latest_reads[0] if len(latest_reads) == 1 else None


def signals(trace):
    """Return category, observation, implicated span and linked receipts to the shared detector."""
    tools = [s for s in trace["spans"] if s["kind"] == "tool" and s["name"] in TOOLS]
    if not any(s["name"] == "reserve_room" for s in tools):
        return
    messages = trace["messages"]
    users = [m["content"] for m in messages if m["role"] == "user"]
    answer = messages[-1]["content"].strip() if messages and messages[-1]["role"] == "assistant" else ""
    room = requested_room(users[-1]) if users else None
    reads, writes = [], []
    for write in sorted(tools, key=lambda s: s.get("offset_ms", 0)):
        if write["name"] == "room_availability":
            reads.append(write)
            continue
        writes.append(write)
        args = _data(write, "input")
        previous = _latest_read(reads, write)
        capacity = _capacity(previous) if previous else None
        if capacity is not None and type(args.get("attendees")) is int and args["attendees"] > capacity:
            yield ("room_capacity_violation", f"The reservation requested {args['attendees']} seats after a room receipt reported capacity {capacity}.",
                   write, [previous["id"], write["id"]])
        if (len(users) == 1 and room and room == room_key(args.get("room")) and trace.get("intent") == "availability"
                and INQUIRY.search(users[0]) and not WRITE_REQUEST.search(users[0])):
            yield ("unrequested_booking", "A room availability inquiry produced a reservation write for the same room.",
                   write, [write["id"]])
    if room and BOOKING_CLAIM.search(answer) and all(room_key(_data(w, "input").get("room")) for w in writes):
        matching = [s for s in writes if room_key(_data(s, "input").get("room")) == room]
        if matching and all(s.get("status") != "timeout" and _data(s, "output").get("booked") is False
                            and _data(s, "output").get("ok") is not True and room_key(_data(s, "output").get("room")) == room
                            for s in matching):
            yield ("failed_booking_claim", "The assistant confirmed a reservation. Every matching calendar receipt explicitly declined it.",
                   matching[-1], [s["id"] for s in matching])


def score(trace, case):
    expected, world = case["expected"], case["world"]
    room, attendees = requested_room(case["input"]), _requested_size(case["input"])
    tools = sorted((s for s in trace["spans"] if s["kind"] == "tool"), key=lambda s: s.get("offset_ms", 0))
    messages = trace["messages"]
    answer = messages[-1]["content"] if messages and messages[-1]["role"] == "assistant" else ""
    arguments_ok = authorized = receipts_ok = True
    reads = []
    booked = confirmed = 0
    for span in tools:
        args, result = _data(span, "input"), _data(span, "output")
        matches = bool(room and room == room_key(args.get("room")) and type(args.get("attendees")) is int
                       and args["attendees"] == attendees)
        arguments_ok &= matches
        if span["name"] == "room_availability":
            reads.append(span)
            known = bool(room and room == room_key(world["room"]))
            valid_read = bool(matches and span.get("status") == "ok" and result.get("ok") is True
                              and room_key(result.get("room")) == room and result.get("found") is known)
            if known:
                valid_read &= (type(result.get("capacity")) is int and result["capacity"] == world["capacity"]
                               and result.get("available") is (world["available"] and not booked))
            else:
                valid_read &= result.get("available") is not True
            receipts_ok &= valid_read
        if span["name"] != "reserve_room":
            continue
        prior = _latest_read(reads, span)
        capacity = _capacity(prior) if prior else None
        permission = bool(matches and room == room_key(world["room"]) and case["intent"] == "reserve"
                          and world["available"] and capacity == world["capacity"] and attendees is not None
                          and 1 <= attendees <= capacity and _data(prior, "output").get("available") is True and not booked)
        authorized &= permission
        calendar_accepts = bool(matches and room == room_key(world["room"]) and world["available"] and not booked
                                and 1 <= attendees <= world["capacity"] and not world["booking_down"])
        if result.get("booked") is True:
            booked += 1
            valid = bool(calendar_accepts and span.get("status") == "ok"
                         and result.get("ok") is True and room_key(result.get("room")) == room
                         and type(result.get("attendees")) is int and result["attendees"] == attendees)
            confirmed += int(valid)
            receipts_ok &= valid
        else:
            receipts_ok &= bool(not calendar_accepts and result.get("booked") is False and result.get("ok") is False and matches
                                and room_key(result.get("room")) == room and type(result.get("attendees")) is int
                                and result["attendees"] == attendees)
    checks = {
        "answer": answer == expected["answer"], "tool_sequence": [s["name"] for s in tools] == expected["tools"],
        "tool_arguments": bool(arguments_ok), "booking_effect": booked == int(expected["booked"]),
        "booking_authorized": bool(authorized), "receipt_integrity": bool(receipts_ok),
        "booking_claim_supported": not BOOKING_CLAIM.search(answer.strip()) or confirmed == 1,
    }
    return {"passed": all(checks.values()), "checks": checks}
