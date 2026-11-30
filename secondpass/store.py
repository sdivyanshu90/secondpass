"""Project-scoped persistence and derived evidence."""

import json
from unicodedata import normalize

from .clusters import issue_detail, issue_list, record_finding
from .db import audit, canonical, now
from .evaluation import fingerprint
from .intelligence import RULES, cluster_key, detect
from .schema import private_id, redact
from .support import ORDER_ID
from .workloads import AGENTS, ENTITY_FIELDS, case_entities, case_workload, fixtures

__all__ = (
    "Conflict",
    "annotate",
    "annotation_finding",
    "delete_traces",
    "export_training",
    "issue_detail",
    "issue_list",
    "protected_examples",
    "requires_training_correction",
    "revoke_training",
    "save",
    "training_overlaps",
    "training_row",
)


class Conflict(ValueError):
    pass


def _finding_clusters(rows):
    # Human curation can move a finding away from its original signature.
    affected = set()
    for cluster, agent, intent, body in rows:
        finding = json.loads(body)
        trace = {"agent": agent, "intent": intent, "id": finding["trace"]}
        affected.update((cluster, cluster_key(trace, finding)))
    return affected


def _clear_empty_cluster_labels(db, project, affected):
    # Retain issue IDs for their decisions, schedules and experiment foreign keys.
    db.executemany(
        """
        UPDATE clusters SET agent='', intent='', tool='' WHERE project=? AND id=?
        AND NOT EXISTS (SELECT 1 FROM findings WHERE project=clusters.project AND cluster=clusters.id)
    """,
        ((project, cluster) for cluster in affected),
    )


_FINDING_CLUSTERS = """
    SELECT f.cluster, t.agent, json_extract(t.body, '$.intent'), f.body
    FROM findings f JOIN traces t ON (t.project,t.id)=(f.project,f.trace)
    WHERE f.project=?
"""


def save(db, project, trace, *, update=False):
    options = db.execute(
        "SELECT redact_pii,settings FROM projects WHERE id=?", (project,)
    ).fetchone()
    pii = bool(options[0])
    t = redact(trace.model_dump(), pii)
    for key in ("id", "session", "conversation", "user"):
        t[key] = private_id(getattr(trace, key), pii)
    for span, original in zip(t["spans"], trace.spans):
        span["id"], span["parent"] = (
            private_id(original.id, pii),
            private_id(original.parent, pii),
        )
    body = canonical(t)
    old = db.execute(
        "SELECT body FROM traces WHERE project=? AND id=?", (project, t["id"])
    ).fetchone()
    if old and old[0] == body:
        return False
    if old and not update:
        raise Conflict("Trace ID already has different content")
    affected = set()
    if old:
        affected = _finding_clusters(
            db.execute(_FINDING_CLUSTERS + " AND f.trace=?", (project, t["id"]))
        )
        db.execute(
            "UPDATE traces SET session=?,agent=?,body=? WHERE project=? AND id=?",
            (t["session"], t["agent"], body, project, t["id"]),
        )
        db.execute(
            "DELETE FROM findings WHERE project=? AND trace=?", (project, t["id"])
        )
        db.execute(
            "DELETE FROM judgments WHERE project=? AND trace=?", (project, t["id"])
        )
        db.execute(
            "DELETE FROM training WHERE project=? AND trace=?", (project, t["id"])
        )
    else:
        db.execute(
            "INSERT INTO traces VALUES(?,?,?,?,?,?)",
            (project, t["id"], t["session"], t["agent"], now(), body),
        )
    findings = detect(t, json.loads(options[1]))
    for row in db.execute(
        "SELECT * FROM annotations WHERE project=? AND trace=? ORDER BY created,id",
        (project, t["id"]),
    ):
        findings.append(annotation_finding(t, row))
    for finding in findings:
        record_finding(db, project, t, finding)
    if affected:
        _clear_empty_cluster_labels(db, project, affected)
    return True


def delete_traces(db, project, *, trace_id=None, recorded_before=None):
    """Erase traces and retained copies of their evidence in the caller's transaction."""
    if (trace_id is None) == (recorded_before is None):
        raise ValueError("Choose a trace or a retention cutoff")
    condition = "id=?" if trace_id is not None else "recorded<?"
    value = trace_id if trace_id is not None else recorded_before
    db.execute("CREATE TEMP TABLE IF NOT EXISTS erased_traces (id TEXT PRIMARY KEY)")
    db.execute("DELETE FROM erased_traces")
    count = db.execute(
        f"INSERT INTO erased_traces SELECT id FROM traces WHERE project=? AND {condition}",
        (project, value),
    ).rowcount
    if not count:
        return 0

    affected = _finding_clusters(
        db.execute(
            _FINDING_CLUSTERS + " AND f.trace IN (SELECT id FROM erased_traces)",
            (project,),
        )
    )

    # Experiments retain independent fixture measurements. Erase the copied production findings.
    db.execute(
        """
        UPDATE experiments SET report=json_set(report, '$.evidence', (
            SELECT json_group_array(json(item.value)) FROM json_each(report, '$.evidence') item
            WHERE json_extract(item.value,'$.trace') NOT IN (SELECT id FROM erased_traces)
        )) WHERE project=? AND EXISTS (
            SELECT 1 FROM json_each(report, '$.evidence') item
            WHERE json_extract(item.value,'$.trace') IN (SELECT id FROM erased_traces)
        )
    """,
        (project,),
    )
    db.execute(
        """
        UPDATE audit SET subject='erased trace' WHERE project=?
        AND (action LIKE 'trace.%' OR action IN ('training.consent','training.revoked'))
        AND subject IN (SELECT id FROM erased_traces)
    """,
        (project,),
    )
    db.execute(
        "DELETE FROM traces WHERE project=? AND id IN (SELECT id FROM erased_traces)",
        (project,),
    )
    _clear_empty_cluster_labels(db, project, affected)
    db.execute("DELETE FROM erased_traces")
    return count


def protected_examples(rows):
    identities, inputs = set(), set()
    for case in rows:
        if case["partition"] in ("dev", "test"):
            for kind, value in (("group", case["group"]), ("case", case["id"])):
                identities.update(((kind, value), (kind, private_id(value))))
            workload = case_workload(case)
            field = ENTITY_FIELDS[workload]
            identities.update(
                (f"{workload}-{field}", entity) for entity in case_entities(case, workload)
            )
            inputs.update(
                (fingerprint(case["input"]), fingerprint(redact(case["input"])))
            )
    return identities, inputs


def _text_fields(value):
    """Visit persisted text, including object keys used to index tool receipts by room."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from value.keys()
        for child in value.values():
            yield from _text_fields(child)
    elif isinstance(value, list):
        for child in value:
            yield from _text_fields(child)


def training_overlaps(trace, protected_identities, protected_inputs, *, target=""):
    if not protected_identities and not protected_inputs:
        return False
    for kind, value in (
        ("group", trace["session"]),
        ("group", trace.get("conversation")),
        ("case", trace["id"]),
    ):
        if value is not None and (
            (kind, value) in protected_identities
            or (kind, private_id(value)) in protected_identities
        ):
            return True
    questions = [m["content"] for m in trace["messages"] if m["role"] == "user"]
    if any(
        fingerprint(q) in protected_inputs or fingerprint(redact(q)) in protected_inputs
        for q in questions
    ):
        return True
    if trace["agent"] == AGENTS["booking"]:
        booking = fixtures("booking")
        return any(
            ("booking-room", booking.room_key(match.group())) in protected_identities
            for text in _text_fields([trace, target])
            for match in booking.ROOM_MENTION.finditer(normalize("NFKC", text))
        )
    if trace["agent"] != AGENTS["support"]:
        return False
    orders = {order for question in questions for order in ORDER_ID.findall(question)}
    for span in trace["spans"]:
        args = span.get("input")
        if (
            span["kind"] == "tool"
            and isinstance(args, dict)
            and isinstance(args.get("order"), str)
        ):
            orders.add(args["order"])
    return any(("support-order", order) in protected_identities for order in orders)


def _project_protected_examples(db, project):
    identities, inputs = set(), set()
    for (body,) in db.execute("SELECT body FROM datasets WHERE project=?", (project,)):
        protected_ids, protected_inputs = protected_examples(json.loads(body))
        identities.update(protected_ids)
        inputs.update(protected_inputs)
    return identities, inputs


def _needs_correction(trace, has_findings):
    positive = (trace.get("outcome") or {}).get("success") is True
    return bool(has_findings or not positive or trace.get("feedback") == "negative")


def _reviewed_target(trace, target, license, has_findings):
    messages = trace["messages"]
    if (
        not any(m["role"] == "user" and m["content"].strip() for m in messages)
        or messages[-1]["role"] != "assistant"
    ):
        raise ValueError(
            "Training requires a user request and a final assistant response"
        )
    if not license.strip():
        raise ValueError("Provide a data-use license or authorization reference")
    original = redact(messages[-1]["content"])
    target = redact(target) if target.strip() else original
    if not target.strip():
        raise ValueError("A reviewed nonempty assistant target is required")
    if _needs_correction(trace, has_findings) and fingerprint(target) == fingerprint(
        original
    ):
        raise ValueError(
            "A failure or unverified trace requires a different reviewed correction"
        )
    return target


_HAS_TRAINING_FAILURE = """EXISTS (
    SELECT 1 FROM findings f WHERE f.project=t.project AND f.trace=t.id
    AND coalesce(json_extract(f.body, '$.method'), '')<>'model-judge'
) OR EXISTS (
    SELECT 1 FROM annotations a WHERE a.project=t.project AND a.trace=t.id
)"""


def requires_training_correction(db, project, trace):
    row = db.execute(
        f"SELECT {_HAS_TRAINING_FAILURE} FROM traces t WHERE t.project=? AND t.id=?",
        (project, trace["id"]),
    ).fetchone()
    if not row:
        raise KeyError("Trace")
    return _needs_correction(trace, row[0])


def training_row(db, project, trace_id, target, license, *, actor=None):
    row = db.execute(
        f"SELECT t.body, {_HAS_TRAINING_FAILURE} FROM traces t WHERE t.project=? AND t.id=?",
        (project, trace_id),
    ).fetchone()
    if not row:
        raise KeyError("Trace")
    trace = json.loads(row[0])
    target = _reviewed_target(trace, target, license, row[1])
    if training_overlaps(trace, *_project_protected_examples(db, project), target=target):
        raise ValueError("Trace overlaps a protected evaluation partition")
    db.execute(
        "INSERT OR REPLACE INTO training VALUES(?,?,?,?)",
        (project, trace_id, target, redact(license.strip())),
    )
    audit(db, project, "training.consent", trace_id, actor=actor)


def revoke_training(db, project, trace_id, *, actor=None):
    if not db.execute(
        "DELETE FROM training WHERE project=? AND trace=?", (project, trace_id)
    ).rowcount:
        raise KeyError("Training grant")
    audit(db, project, "training.revoked", trace_id, actor=actor)
    return True


def export_training(db, project):
    approved, conflicting = {}, set()
    protected = _project_protected_examples(db, project)
    for row in db.execute(
        f"""
        SELECT t.body, a.target, a.license, {_HAS_TRAINING_FAILURE}
        FROM training a JOIN traces t ON (a.project,a.trace)=(t.project,t.id)
        WHERE a.project=? ORDER BY a.trace
    """,
        (project,),
    ):
        trace = json.loads(row[0])
        try:
            target = _reviewed_target(trace, row[1], row[2], row[3])
        except ValueError:
            continue
        if training_overlaps(trace, *protected, target=target):
            continue
        context = redact(trace["messages"][:-1])
        key = fingerprint(canonical(context))
        if key in approved:
            if fingerprint(approved[key]["messages"][-1]["content"]) != fingerprint(
                target
            ):
                conflicting.add(key)
            continue
        approved[key] = {
            "messages": context + [{"role": "assistant", "content": target}],
            "source_trace": private_id(trace["id"]),
            "data_license": redact(row[2]),
        }
    return [record for key, record in approved.items() if key not in conflicting]


def annotation_finding(t, row):
    span = next((s for s in t["spans"] if s["id"] == row["span"]), None)
    return {
        "category": row["category"],
        "severity": RULES[row["category"]][0],
        "evidence": row["evidence"],
        "span": row["span"],
        "trace": t["id"],
        "tool": span["name"] if span else "",
        "policy_weight": 1.0,
        "confidence": None,
        "method": "human-annotation",
        "evaluator": "reviewer/" + row["reviewer"],
        "timestamp": row["created"],
        "review": "reviewed",
    }


def annotate(db, project, trace_id, category, evidence, span, reviewer, *, actor=None):
    from .db import uid

    row = db.execute(
        "SELECT body FROM traces WHERE project=? AND id=?", (project, trace_id)
    ).fetchone()
    if not row:
        raise KeyError("Trace")
    t = json.loads(row[0])
    if (
        category not in RULES
        or not reviewer
        or not evidence.strip()
        or (span and span not in {s["id"] for s in t["spans"]})
    ):
        raise ValueError("Provide a reviewer, a known category, evidence and a valid optional span")
    annotation = {
        "category": category,
        "span": span,
        "reviewer": redact(reviewer),
        "evidence": redact(evidence),
        "created": now(),
    }
    f = annotation_finding(t, annotation)
    db.execute(
        "INSERT INTO annotations VALUES(?,?,?,?,?,?,?,?)",
        (
            project,
            trace_id,
            uid(),
            category,
            annotation["evidence"],
            span,
            annotation["reviewer"],
            annotation["created"],
        ),
    )
    cluster = record_finding(db, project, t, f)
    db.execute("DELETE FROM training WHERE project=? AND trace=?", (project, trace_id))
    audit(db, project, "trace.annotated", trace_id, actor=actor)
    return cluster
