"""Normalize the supported OTLP/HTTP trace attributes inside the ingestion transaction."""

import json
import math
import re

from .db import canonical
from .schema import Trace, private_id, redact
from .store import Conflict, save

MAX_SPANS = 256
MAX_TRACE_BYTES = 512 * 1024
ATTRIBUTES = {
    "service.name",
    "openinference.span.kind",
    "gen_ai.operation.name",
    "gen_ai.tool.name",
    "input.value",
    "output.value",
    "session.id",
    "gen_ai.conversation.id",
    "user.id",
    "gen_ai.response.model",
    "gen_ai.request.model",
    "llm.model_name",
    "gen_ai.usage.input_tokens",
    "llm.token_count.prompt",
    "gen_ai.usage.output_tokens",
    "llm.token_count.completion",
}
WIRE_TYPES = {
    "stringValue",
    "intValue",
    "doubleValue",
    "boolValue",
    "arrayValue",
    "kvlistValue",
    "bytesValue",
}


def _items(container, key):
    if not isinstance(container, dict):
        raise TypeError("Expected an OTLP object")
    items = container.get(key, [])
    if not isinstance(items, list):
        raise TypeError("Expected an OTLP array")
    return items


def _integer(value, minimum, maximum):
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Invalid OTLP integer")
    return value


def _any_value(data, depth=0):
    if not isinstance(data, dict) or depth > 32:
        raise ValueError("Invalid OTLP attribute value")
    known = WIRE_TYPES.intersection(data)
    if len(known) > 1:
        raise ValueError("An OTLP attribute must have one value")
    if not known:
        return None
    kind = known.pop()
    value = data[kind]
    if kind == "intValue":
        return _integer(value, -(2**63), 2**63 - 1)
    if kind == "doubleValue" and type(value) in (float, int) and math.isfinite(value):
        return value
    if kind == "boolValue" and isinstance(value, bool):
        return value
    if kind == "stringValue" and isinstance(value, str):
        return value
    if kind == "kvlistValue":
        return _attributes(value, "values", None, depth + 1)
    if kind == "arrayValue":
        return [_any_value(item, depth + 1) for item in _items(value, "values")]
    if kind == "bytesValue":
        # Opaque bytes have no reliable text-redaction boundary.
        return None
    raise ValueError("Invalid OTLP attribute type")


def _attributes(container, field, allowed, depth=0):
    result = {}
    for item in _items(container, field):
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            raise TypeError("Invalid OTLP attribute key")
        key = item["key"]
        if allowed is not None and key not in allowed:
            continue
        if key in result:
            raise ValueError("Duplicate OTLP attribute")
        result[key] = _any_value(item["value"], depth)
    return result


def attributes(container):
    return _attributes(container, "attributes", ATTRIBUTES)


def identifier(value, size):
    if (
        not isinstance(value, str)
        or not re.fullmatch(f"[a-fA-F0-9]{{{size}}}", value)
        or not int(value, 16)
    ):
        raise ValueError("Invalid OTLP identifier")
    return value.lower()


def _content(value):
    # OpenInference exporters commonly encode tool objects in input.value and output.value.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def parse_span(span, resource, pii):
    sid = identifier(span["spanId"], 16)
    tid = identifier(span["traceId"], 32)
    parent = span.get("parentSpanId")
    parent = None if parent in (None, "", "0" * 16) else identifier(parent, 16)
    start = _integer(span["startTimeUnixNano"], 0, 2**64 - 1)
    end = _integer(span["endTimeUnixNano"], start, 2**64 - 1)
    a = attributes(span)
    typ = a.get(
        "openinference.span.kind", a.get("gen_ai.operation.name", "other")
    ).lower()
    typ = {
        "chain": "agent",
        "invoke_agent": "agent",
        "chat": "llm",
        "generate_content": "llm",
        "execute_tool": "tool",
        "retriever": "retrieval",
    }.get(typ, typ)
    code = span.get("status", {}).get("code", 0)
    if type(code) is not int or code not in (0, 1, 2):
        raise ValueError("Invalid OTLP status code")
    status = ("unknown", "ok", "error")[code]
    conversation = a.get("gen_ai.conversation.id")
    normalized = {
        "name": a.get("gen_ai.tool.name", span["name"]),
        "kind": typ if typ in ("agent", "tool", "llm", "retrieval") else "other",
        "status": status,
        "agent": resource.get("service.name", "unknown"),
        "model": a.get(
            "gen_ai.response.model",
            a.get("gen_ai.request.model", a.get("llm.model_name", "unknown")),
        ),
        "input": _content(a.get("input.value")),
        "output": _content(a.get("output.value")),
    }
    normalized = redact(normalized, pii)
    normalized["session"] = private_id(a.get("session.id", conversation or tid), pii)
    if conversation is not None:
        normalized["conversation"] = private_id(conversation, pii)
    if "user.id" in a:
        normalized["user"] = private_id(a["user.id"], pii)
    for name, alias in (("input_tokens", "prompt"), ("output_tokens", "completion")):
        tokens = a.get("gen_ai.usage." + name, a.get("llm.token_count." + alias))
        normalized[name] = _integer(tokens, 0, 10**12) if tokens is not None else None
    return tid, sid, normalized | {"start": start, "end": end, "parent": parent}


def _same_span(stored, new, pii):
    # Older stores kept decimal token strings and serialized OpenInference tool objects.
    previous = json.loads(stored)
    for key in ("input_tokens", "output_tokens"):
        if previous.get(key) is not None:
            previous[key] = _integer(previous[key], 0, 10**12)
    for key in ("input", "output"):
        previous[key] = redact(_content(previous.get(key)), pii)
    for key in ("name", "model", "agent"):
        previous[key] = redact(previous[key], pii)
    previous["session"] = private_id(previous["session"], pii)
    return previous == new


def _first_value(rows, key, default):
    for _, span in rows:
        value = span.get(key)
        if value not in ("unknown", None, default):
            return value
    return default


def ingest(db, project, data):
    pii = bool(
        db.execute("SELECT redact_pii FROM projects WHERE id=?", (project,)).fetchone()[
            0
        ]
    )
    changed = set()
    count = 0
    for rs in _items(data, "resourceSpans"):
        resource = attributes(rs.get("resource", {}))
        for scope in _items(rs, "scopeSpans"):
            for raw in _items(scope, "spans"):
                count += 1
                if count > MAX_SPANS:
                    raise ValueError("Maximum 256 spans per request")
                tid, sid, span = parse_span(raw, resource, pii)
                old = db.execute(
                    "SELECT body FROM otel_spans WHERE project=? AND trace=? AND id=?",
                    (project, tid, sid),
                ).fetchone()
                body = canonical(span)
                if old and old[0] == body:
                    continue
                if old:
                    if not _same_span(old[0], span, pii):
                        raise Conflict("Span ID already has different content")
                    db.execute(
                        "UPDATE otel_spans SET body=? WHERE project=? AND trace=? AND id=?",
                        (body, project, tid, sid),
                    )
                else:
                    db.execute(
                        "INSERT INTO otel_spans VALUES(?,?,?,?)",
                        (project, tid, sid, body),
                    )
                changed.add(tid)

    for tid in sorted(changed):
        count, size = db.execute(
            """
            SELECT count(*), sum(length(CAST(body AS BLOB))) FROM otel_spans WHERE project=? AND trace=?
        """,
            (project, tid),
        ).fetchone()
        if count > MAX_SPANS or size > MAX_TRACE_BYTES:
            raise ValueError("An OTLP trace exceeds its span or size limit")
        old = db.execute(
            "SELECT body FROM traces WHERE project=? AND id=?", (project, tid)
        ).fetchone()
        if old and json.loads(old[0])["version"] != "otlp/1":
            raise Conflict("Native trace ID collision")
        rows = [
            (r[0], json.loads(r[1]))
            for r in db.execute(
                "SELECT id,body FROM otel_spans WHERE project=? AND trace=? ORDER BY id",
                (project, tid),
            )
        ]
        rows.sort(key=lambda item: item[1]["start"])
        ids = {sid for sid, _ in rows}
        start = rows[0][1]["start"]
        spans = []
        for sid, s in rows:
            spans.append(
                {k: s[k] for k in ("name", "kind", "status", "input", "output")}
                | {
                    "id": sid,
                    "parent": s["parent"] if s["parent"] in ids else None,
                    "offset_ms": (s["start"] - start) / 1e6,
                    "duration_ms": (s["end"] - s["start"]) / 1e6,
                }
            )

        trace = {
            "id": tid,
            "version": "otlp/1",
            "session": _first_value(rows, "session", tid),
            "conversation": _first_value(rows, "conversation", None),
            "user": _first_value(rows, "user", None),
            "agent": _first_value(rows, "agent", "unknown"),
            "model": _first_value(rows, "model", "unknown"),
            "spans": spans,
            "duration_ms": (max(s["end"] for _, s in rows) - start) / 1e6,
        }
        for name in ("input_tokens", "output_tokens"):
            values = [
                _integer(s[name], 0, 10**12)
                for _, s in rows
                if s[name] is not None and s["kind"] == "llm"
            ]
            trace[name] = sum(values) if values else None
        save(db, project, Trace.model_validate(trace), update=True)
