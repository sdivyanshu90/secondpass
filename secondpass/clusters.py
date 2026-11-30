"""Project-scoped cluster membership, human curation and evidence summaries."""

from __future__ import annotations

import json

from .db import audit, canonical, uid
from .intelligence import cluster_key, diagnose, interventions
from .schema import redact


def record_finding(db, project, trace, finding):
    origin = cluster_key(trace, finding)
    override = db.execute(
        "SELECT target FROM cluster_assignments WHERE project=? AND trace=? AND origin=?",
        (project, trace["id"], origin),
    ).fetchone()
    redirect = db.execute(
        "SELECT target FROM cluster_redirects WHERE project=? AND source=?",
        (project, origin),
    ).fetchone()
    destination = override[0] if override else redirect[0] if redirect else origin
    db.execute(
        """INSERT INTO clusters(project,id,category,agent,intent,tool) VALUES(?,?,?,?,?,?)
           ON CONFLICT(project,id) DO UPDATE SET agent=excluded.agent,intent=excluded.intent,
           tool=excluded.tool WHERE clusters.agent=''""",
        (
            project,
            destination,
            finding["category"],
            trace["agent"],
            trace["intent"],
            finding["tool"],
        ),
    )
    db.execute(
        "INSERT OR REPLACE INTO findings VALUES(?,?,?,?)",
        (project, trace["id"], destination, canonical(finding)),
    )
    return destination


def _cluster(db, project, issue):
    row = db.execute(
        "SELECT * FROM clusters WHERE project=? AND id=?", (project, issue)
    ).fetchone()
    if row is None:
        raise KeyError("Issue")
    return row


def _count(db, project, issue):
    return db.execute(
        "SELECT count(*) FROM findings WHERE project=? AND cluster=?", (project, issue)
    ).fetchone()[0]


def _reason(value):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 4000:
        raise ValueError("Provide a review reason of 1 to 4000 characters")
    return redact(value.strip())


def merge_clusters(db, project, issue, target, reason, *, actor=None):
    """Move members and future matching findings in the caller's write transaction."""
    reason = _reason(reason)
    source, destination = _cluster(db, project, issue), _cluster(db, project, target)
    if issue == target:
        raise ValueError("Choose two distinct issues to merge")
    redirect = db.execute(
        "SELECT target FROM cluster_redirects WHERE project=? AND source=?",
        (project, issue),
    ).fetchone()
    if redirect and redirect[0] == target:
        return target
    if redirect or destination["status"] == "merged":
        raise ValueError("Choose active issues for a merge")
    if any(source[key] != destination[key] for key in ("agent", "category", "tool")):
        raise ValueError("Merged issues must share an agent, category and tool")
    if source["category"] == "model_rubric_failure":
        rubrics = db.execute(
            """SELECT DISTINCT json_extract(body,'$.rubric_sha256'),json_extract(body,'$.rubric_version')
               FROM findings WHERE project=? AND cluster IN (?,?) LIMIT 2""",
            (project, issue, target),
        ).fetchall()
        if len(rubrics) > 1:
            raise ValueError(
                "Model judgments must use the same rubric and version to merge"
            )
    count = _count(db, project, issue)
    if not count or not _count(db, project, target):
        raise ValueError("Both issues must contain evidence")
    overlap = db.execute(
        """SELECT 1 FROM findings s JOIN findings d ON (s.project,s.trace)=(d.project,d.trace)
           WHERE s.project=? AND s.cluster=? AND d.cluster=? LIMIT 1""",
        (project, issue, target),
    ).fetchone()
    if overlap:
        raise ValueError("These issues have overlapping trace evidence")
    db.execute(
        "UPDATE findings SET cluster=? WHERE project=? AND cluster=?",
        (target, project, issue),
    )
    db.execute(
        "UPDATE cluster_assignments SET target=? WHERE project=? AND target=?",
        (target, project, issue),
    )
    db.execute(
        "UPDATE cluster_redirects SET target=? WHERE project=? AND target=?",
        (target, project, issue),
    )
    db.execute("INSERT INTO cluster_redirects VALUES(?,?,?)", (project, issue, target))
    db.execute(
        "UPDATE clusters SET status='merged' WHERE project=? AND id=?", (project, issue)
    )
    db.execute(
        "UPDATE clusters SET status='open' WHERE project=? AND id=?", (project, target)
    )
    audit(
        db,
        project,
        "issue.merged",
        canonical(
            {"source": issue, "target": target, "count": count, "reason": reason}
        ),
        actor=actor,
    )
    return target


def split_cluster(db, project, issue, traces, reason, *, actor=None):
    """Split a nonempty proper subset and retain its assignment across detection runs."""
    reason = _reason(reason)
    source = _cluster(db, project, issue)
    if source["status"] == "merged":
        raise ValueError("Choose an active issue to split")
    if not isinstance(traces, (list, tuple)) or not 1 <= len(traces) <= 256:
        raise ValueError("Select 1 to 256 trace IDs to split")
    if any(not isinstance(trace, str) or not trace for trace in traces) or len(
        set(traces)
    ) != len(traces):
        raise ValueError("Select distinct trace IDs")
    placeholders = ",".join("?" for _ in traces)
    members = db.execute(
        f"""SELECT f.trace,f.body,t.body FROM findings f JOIN traces t ON (t.project,t.id)=(f.project,f.trace)
           WHERE f.project=? AND f.cluster=? AND f.trace IN ({placeholders})""",
        (project, issue, *traces),
    ).fetchall()
    if len(members) != len(traces):
        raise ValueError("Every selected trace must belong to the source issue")
    if len(members) == _count(db, project, issue):
        raise ValueError("Leave at least one finding in the source issue")
    assignments = []
    intents = set()
    destination = uid()
    for trace_id, finding, body in members:
        trace = json.loads(body)
        intents.add(trace["intent"])
        assignments.append(
            (project, trace_id, cluster_key(trace, json.loads(finding)), destination)
        )
    intent = next(iter(intents)) if len(intents) == 1 else source["intent"]
    db.execute(
        "INSERT INTO clusters(project,id,category,agent,intent,tool) VALUES(?,?,?,?,?,?)",
        (
            project,
            destination,
            source["category"],
            source["agent"],
            intent,
            source["tool"],
        ),
    )
    db.executemany(
        """INSERT INTO cluster_assignments VALUES(?,?,?,?) ON CONFLICT(project,trace,origin)
           DO UPDATE SET target=excluded.target""",
        assignments,
    )
    db.execute(
        f"UPDATE findings SET cluster=? WHERE project=? AND cluster=? AND trace IN ({placeholders})",
        (destination, project, issue, *traces),
    )
    db.execute(
        "UPDATE clusters SET status='open' WHERE project=? AND id=?", (project, issue)
    )
    audit(
        db,
        project,
        "issue.split",
        canonical(
            {
                "source": issue,
                "target": destination,
                "count": len(traces),
                "reason": reason,
            }
        ),
        actor=actor,
    )
    return destination


_METRICS = """
    SELECT c.*, count(f.trace) frequency, count(DISTINCT t.session) affected_sessions,
           count(DISTINCT json_extract(t.body,'$.user')) affected_users,
           min(t.recorded) first_seen, max(t.recorded) last_seen,
           max(json_extract(f.body,'$.severity')) severity,
           avg(coalesce(json_extract(f.body,'$.policy_weight'),
               CASE WHEN json_extract(f.body,'$.method')='model-judge' THEN 0.7
                    ELSE json_extract(f.body,'$.confidence') END)) policy_weight,
           count(CASE WHEN json_extract(t.body,'$.outcome.success')=1 THEN 1 END) reported_successes,
           count(CASE WHEN json_extract(t.body,'$.outcome.success')=0 THEN 1 END) reported_failures
    FROM clusters c LEFT JOIN findings f ON (c.project,c.id)=(f.project,f.cluster)
    LEFT JOIN traces t ON (t.project,t.id)=(f.project,f.trace) WHERE c.project=?
"""
_MEMBERS = """ FROM findings f JOIN traces t ON (t.project,t.id)=(f.project,f.trace)
               WHERE f.project=? AND f.cluster=? """


def _metrics(row):
    stats = dict(row)
    impact = stats["frequency"] + stats["affected_users"] + stats["reported_failures"]
    stats["priority_score"] = round(
        (stats["severity"] or 0) * (stats["policy_weight"] or 0) * impact, 3
    )
    stats["recurrence"] = (
        "recurring" if stats["frequency"] > 1 else "new" if stats["frequency"] else None
    )
    return stats


def issue_list(db, project):
    query = _METRICS + " GROUP BY c.id HAVING count(f.trace)>0"
    issues = [_metrics(row) for row in db.execute(query, (project,))]
    return sorted(issues, key=lambda issue: (-issue["priority_score"], issue["id"]))


def _versions(trace):
    return [trace["version"], trace["model"], trace["prompt_version"]]


def _receipt_examples(db, params, success):
    rows = db.execute(
        """SELECT f.trace,json_extract(f.body,'$.span'),json_extract(t.body,'$.outcome.source'),
                  json_extract(t.body,'$.version'),json_extract(t.body,'$.model'),json_extract(t.body,'$.prompt_version')"""
        + _MEMBERS
        + "AND json_extract(t.body,'$.outcome.success') IS ? ORDER BY t.recorded DESC,t.id LIMIT 5",
        (*params, success),
    )
    examples = []
    for trace, span, source, version, model, prompt in rows:
        evidence = "No external task outcome was recorded."
        if success is not None:
            result = "success" if success else "failure"
            evidence = f"{source} reported task {result}."
        examples.append(
            {
                "trace": trace,
                "span": span,
                "evidence": evidence,
                "version": [version, model, prompt],
            }
        )
    return examples


def issue_detail(db, project, issue):
    params = (project, issue)
    row = db.execute(_METRICS + " AND c.id=? GROUP BY c.id", params).fetchone()
    if row is None:
        raise KeyError("Issue")
    stats = _metrics(row)
    redirect = db.execute(
        "SELECT target FROM cluster_redirects WHERE project=? AND source=?", params
    ).fetchone()
    history = db.execute(
        "SELECT date(t.recorded,'unixepoch') day,count(*) count"
        + _MEMBERS
        + " GROUP BY day ORDER BY day",
        params,
    )
    versions = db.execute(
        """SELECT DISTINCT json_extract(t.body,'$.version'),json_extract(t.body,'$.model'),
                           json_extract(t.body,'$.prompt_version')"""
        + _MEMBERS
        + "ORDER BY 1,2,3",
        params,
    )
    findings, errors = [], []
    for f_body, t_body in db.execute(
        "SELECT f.body,t.body" + _MEMBERS + "ORDER BY t.recorded DESC,t.id LIMIT 100",
        params,
    ):
        finding, trace = json.loads(f_body), json.loads(t_body)
        finding["review"] = stats["status"]
        findings.append(finding)
        if len(errors) < 5 and finding["span"]:
            span = next((s for s in trace["spans"] if s["id"] == finding["span"]), None)
            if (
                span
                and span["kind"] == "tool"
                and span["status"] in ("error", "timeout")
            ):
                errors.append(
                    {
                        "trace": trace["id"],
                        "span": span["id"],
                        "version": _versions(trace),
                        "evidence": f"{span['name']} reported {span['status']}.",
                    }
                )
    stats["frequency_history"] = [dict(r) for r in history]
    stats["versions"] = [list(r) for r in versions]
    stats["intents"] = [
        r[0]
        for r in db.execute(
            "SELECT DISTINCT json_extract(t.body,'$.intent')" + _MEMBERS + "ORDER BY 1",
            params,
        )
    ]
    receipts = {
        success: _receipt_examples(db, params, success)
        for success in (True, False, None)
    }
    stats["findings"] = findings
    stats["merged_into"] = redirect[0] if redirect else None
    stats["hypotheses"] = diagnose(
        stats["category"], stats, findings, stats["versions"], receipts, errors
    )
    stats["interventions"] = interventions(
        stats["category"],
        stats["frequency"],
        sessions=stats["affected_sessions"],
        policy_weight=stats["policy_weight"] or 0,
        successes=stats["reported_successes"],
        failures=stats["reported_failures"],
    )
    return stats
