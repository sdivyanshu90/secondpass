"""Same-origin console and authenticated project API."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import Field, ValidationError, field_validator
from starlette.datastructures import Headers

from . import __version__, evaluation, otlp
from .clusters import issue_detail, issue_list, merge_clusters, split_cluster
from .db import (
    ROOT,
    audit,
    canonical,
    connection,
    database,
    digest,
    migrate,
    now,
    project_workload,
)
from .evaluators import fixture_detector_report
from .intelligence import RULES
from .jobs import schedule
from .schema import Batch, Record, Short, redact
from .store import (
    Conflict,
    annotate,
    delete_traces,
    export_training,
    requires_training_correction,
    revoke_training,
    save,
    training_row,
)
from .study_state import recover_studies
from .workloads import case_workload


class Limits:
    """Limit body sizes even with chunked encoding. Bound per-peer rate state."""

    def __init__(self, app, authenticate=None):
        self.app, self.peers = app, OrderedDict()
        self.authenticate = authenticate

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def headers(message):
            if message["type"] == "http.response.start":
                message["headers"].extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'",
                        ),
                    ]
                )
            await send(message)

        async def reject(code, detail, extra_headers=None):
            await JSONResponse({"detail": detail}, status_code=code, headers=extra_headers)(
                scope, receive, headers
            )

        ip = (scope.get("client") or ("local",))[0]
        minute = int(time.monotonic() // 60)
        last, n = self.peers.pop(ip, (minute, 0))
        n = n + 1 if minute == last else 1
        self.peers[ip] = minute, n
        if len(self.peers) > 4096:
            self.peers.popitem(last=False)
        if n > 600:
            return await reject(429, "Request rate exceeded")
        url_path = scope.get("path", "")
        root_path = scope.get("root_path", "").rstrip("/")
        if root_path and url_path.startswith(root_path + "/"):
            url_path = url_path[len(root_path):]
        if self.authenticate is not None and (
            url_path.startswith("/api/") or url_path.rstrip("/") == "/v1/traces"
        ):
            scheme, _, token = Headers(scope=scope).get("Authorization", "").partition(" ")
            identity = None
            if scheme.lower() == "bearer" and 0 < len(token) < 200:
                try:
                    identity = await asyncio.to_thread(self.authenticate, token)
                except sqlite3.OperationalError:
                    return await reject(503, "Database operation unavailable")
            if identity is None:
                return await reject(
                    401, "Valid project credential required", {"WWW-Authenticate": "Bearer"}
                )
            scope.setdefault("state", {})["project_credential"] = identity
        body = bytearray()
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunk = msg.get("body", b"")
            if len(body) + len(chunk) > 524288:
                return await reject(413, "Request exceeds 512 KiB")
            body.extend(chunk)
            if not msg.get("more_body"):
                break
        consumed = False

        async def replay():
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, headers)


class ScheduleInterval(Record):
    interval_seconds: int = Field(ge=60, le=365 * 86400)


class ScheduleRequest(ScheduleInterval):
    cluster: Short
    dataset: Short
    budget: int = Field(default=1000, ge=1, le=10000)


class MergeRequest(Record):
    target: Short
    reason: str = Field(min_length=1, max_length=1000)


class SplitRequest(Record):
    traces: list[Short] = Field(min_length=1, max_length=256)
    reason: str = Field(min_length=1, max_length=1000)


class ExperimentRequest(Record):
    cluster: Short
    dataset: Short
    budget: int = Field(default=100, ge=1, le=10000)


class Review(Record):
    status: Literal["reviewed", "dismissed", "open"]


class Decision(Record):
    action: Literal["final", "approve", "reject"]


class Annotation(Record):
    category: Short
    evidence: str = Field(min_length=1, max_length=4000)
    span: str | None = None
    reviewer: Short | None = None


class Credential(NamedTuple):
    project: str
    scope: str
    actor: str | None
    name: str | None
    key_digest: str


def credential_for_digest(db, key_digest):
    row = db.execute(
        """SELECT project,scope,NULL,NULL FROM credentials WHERE digest=?
           UNION ALL
           SELECT project,'reviewer',id,name FROM reviewers
           WHERE digest=? AND revoked_at IS NULL""",
        (key_digest, key_digest),
    ).fetchone()
    return Credential(*row, key_digest) if row else None


@contextmanager
def credential_transaction(path, identity):
    with connection(path, write=True) as db:
        if credential_for_digest(db, identity.key_digest) != identity:
            raise HTTPException(401, "Project credential expired")
        yield db, identity.project, identity.actor


class Consent(Record):
    authorized: Literal[True]
    license: Short
    correction: str = Field(default="", max_length=16000)


class ModelRegistration(Record):
    id: Short
    provenance: Short
    license: Short
    artifact: str = Field(min_length=1, max_length=1024)
    training_dataset: Short | None = None
    training_config: str | None = Field(default=None, max_length=4000)
    parameters: int | None = Field(default=None, gt=0, le=10**15)
    memory_gib: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @field_validator("id", "license", "provenance", "artifact")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("A required registration field is blank")
        return value.strip()

    @field_validator("artifact")
    @classmethod
    def public_reference(cls, value):
        reference = urlsplit(value)
        if (
            reference.username is not None
            or reference.password is not None
            or reference.query
            or reference.fragment
        ):
            raise ValueError("Use a credential-free artifact reference")
        return value


class Settings(Record):
    name: Short
    retention_days: int = Field(ge=1, le=3650)
    redact_pii: bool
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    duration_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    disabled: list[str] = Field(default_factory=list, max_length=64)


def prune(db, project=None):
    projects = db.execute(
        "SELECT * FROM projects WHERE (? IS NULL OR id=?)", (project, project)
    ).fetchall()
    deleted = 0
    for p in projects:
        n = delete_traces(
            db, p["id"], recorded_before=now() - 86400 * p["retention_days"]
        )
        if n:
            audit(db, p["id"], "retention.pruned", str(n))
            deleted += n
    return deleted


def project_snapshots(db, project):
    history = evaluation.final_history(db, project)
    rows = db.execute(
        "SELECT id,created,body FROM datasets WHERE project=? ORDER BY created DESC,id",
        (project,),
    )
    for row in rows:
        cases = json.loads(row["body"])
        yield (
            {
                "id": row["id"],
                "created": row["created"],
                "workload": case_workload(cases[0]),
                "final_unavailable_reason": evaluation.final_unavailability(
                    db, project, row["id"], cases, history=history
                ),
            },
            cases,
        )


def evaluation_options(db, project, issue):
    workload = project_workload(db, project)
    supported = not issue["merged_into"] and evaluation.can_optimize(workload, issue)
    snapshots = []
    if supported:
        for metadata, cases in project_snapshots(db, project):
            if (
                metadata["workload"] == workload
                and not metadata["final_unavailable_reason"]
                and evaluation.target_training(cases, issue)
            ):
                snapshots.append(metadata)
    return {"workload": workload, "supported": supported, "snapshots": snapshots}


def create_app(path=None):
    path = Path(path or database())

    def maintain_workspace():
        with connection(path, write=True) as db:
            recover_studies(db, path)
            prune(db)

    @asynccontextmanager
    async def lifespan(_):
        migrate(path)

        maintain_workspace()

        async def cleanup():
            while True:
                await asyncio.sleep(3600)
                try:
                    await asyncio.to_thread(maintain_workspace)
                except sqlite3.OperationalError:
                    logging.getLogger(__name__).exception(
                        "Scheduled workspace maintenance failed"
                    )

        task = asyncio.create_task(cleanup())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="Second Pass",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def invalid(request, exc):
        return JSONResponse(
            {
                "detail": "Invalid request fields. Check the input against /openapi.json."
            },
            422,
        )

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Resource not found"}, 404)

    @app.exception_handler(ValueError)
    async def problem(request, exc):
        return JSONResponse(
            {"detail": str(exc)}, 409 if isinstance(exc, Conflict) else 400
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def database_busy(request, exc):
        return JSONResponse({"detail": "Database operation unavailable"}, 503)

    bearer_key = Depends(HTTPBearer(auto_error=False))

    def lookup_credential(token):
        with connection(path) as db:
            return credential_for_digest(db, digest(token))

    app.add_middleware(Limits, authenticate=lookup_credential)

    def auth(request: Request, credentials: HTTPAuthorizationCredentials | None = bearer_key):
        if credentials is not None:
            identity = getattr(request.state, "project_credential", None)
            if identity is not None:
                return identity
        raise HTTPException(
            401,
            "Valid project credential required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    authenticated = Depends(auth)

    def require_review(identity=authenticated):
        if identity.scope not in ("review", "reviewer"):
            raise HTTPException(403, "Review credential required")
        return identity

    review_identity = Depends(require_review)

    def reviewer(identity=review_identity):
        return identity.project

    review_project = Depends(reviewer)

    def require_owner(identity=review_identity):
        if identity.scope != "review":
            raise HTTPException(403, "Project owner credential required")
        return identity

    owner_identity = Depends(require_owner)

    def require_ingestion(identity=authenticated):
        if identity.scope not in ("review", "ingest"):
            raise HTTPException(403, "Ingestion credential required")
        return identity

    ingestion_identity = Depends(require_ingestion)

    @app.get("/healthz")
    def health():
        with connection(path) as db:
            db.execute("SELECT 1 FROM projects LIMIT 1")
        return {"status": "ok"}

    @app.post("/api/traces")
    def ingest(data: Batch, identity=ingestion_identity):
        if any(t.version == "otlp/1" for t in data.traces):
            raise ValueError("Reserved OTLP version")
        with credential_transaction(path, identity) as (db, p, _):
            n = sum(save(db, p, t) for t in data.traces)
        return {"accepted": n, "duplicates": len(data.traces) - n}

    def store_wire_batch(identity, media, body):
        if media == "application/x-protobuf":
            from .otlp_proto import decode

            data = decode(body)
        else:
            data = json.loads(body)
        with credential_transaction(path, identity) as (db, project, _):
            otlp.ingest(db, project, data)

    @app.post("/v1/traces")
    async def wire(request: Request, identity=ingestion_identity):
        media = request.headers.get("content-type", "").split(";")[0]
        if (
            media not in ("application/json", "application/x-protobuf")
            or request.headers.get("content-encoding", "identity") != "identity"
        ):
            raise HTTPException(415, "Use uncompressed OTLP/HTTP JSON or protobuf")
        try:
            await asyncio.to_thread(
                store_wire_batch, identity, media, await request.body()
            )
        except Conflict:
            raise
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            raise HTTPException(400, "Invalid OTLP trace batch") from None
        return (
            Response(b"", media_type=media) if media == "application/x-protobuf" else {}
        )

    @app.get("/api/project")
    def project(identity=review_identity):
        p = identity.project
        with connection(path) as db:
            row = dict(db.execute("SELECT * FROM projects WHERE id=?", (p,)).fetchone())
            row["settings"] = json.loads(row["settings"])
            row["workload"] = project_workload(db, p)
            row["rules"] = list(RULES)
            row["access"] = {
                "role": "owner" if identity.actor is None else "reviewer",
                "reviewer": identity.name,
            }
            return row

    @app.put("/api/project")
    def settings(data: Settings, identity=owner_identity):
        if set(data.disabled) - RULES.keys():
            raise ValueError("Unknown detector")
        with credential_transaction(path, identity) as (db, p, _):
            db.execute(
                "UPDATE projects SET name=?,retention_days=?,redact_pii=?,settings=? WHERE id=?",
                (
                    redact(data.name),
                    data.retention_days,
                    data.redact_pii,
                    canonical(
                        data.model_dump(include={"disabled", "duration_ms", "cost_usd"})
                    ),
                    p,
                ),
            )
            audit(db, p, "settings.updated", p)
            prune(db, p)
        return {"updated": True}

    @app.get("/api/overview")
    def overview(p=review_project):
        with connection(path) as db:
            stats = dict(
                db.execute(
                    """SELECT count(*) traces,count(DISTINCT session) sessions,
                count(DISTINCT agent) agents,avg(json_extract(body,'$.duration_ms')) mean_latency_ms,
                sum(json_extract(body,'$.input_tokens')) input_tokens,sum(json_extract(body,'$.output_tokens')) output_tokens,
                sum(CASE WHEN json_extract(body,'$.cost_kind')='recorded' THEN json_extract(body,'$.cost_usd') END) recorded_usd,
                sum(CASE WHEN json_extract(body,'$.cost_kind')='estimated' THEN json_extract(body,'$.cost_usd') END) estimated_usd
                FROM traces WHERE project=?""",
                    (p,),
                ).fetchone()
            )
            stats["findings"] = db.execute(
                "SELECT count(*) FROM findings WHERE project=?", (p,)
            ).fetchone()[0]
            stats["modes"] = dict(
                db.execute(
                    "SELECT json_extract(body,'$.mode'),count(*) FROM traces WHERE project=? GROUP BY json_extract(body,'$.mode')",
                    (p,),
                )
            )
            stats["issues"] = issue_list(db, p)[:8]
            stats["activity"] = [
                dict(r)
                for r in db.execute(
                    """SELECT a.at,a.action,a.subject,a.actor,r.name AS reviewer
                       FROM audit a LEFT JOIN reviewers r
                       ON r.project=a.project AND r.id=a.actor
                       WHERE a.project=? ORDER BY a.seq DESC LIMIT 12""",
                    (p,),
                )
            ]
            return stats

    @app.get("/api/traces")
    def traces(
        q: str = Query("", max_length=160),
        session: str = "",
        agent: str = "",
        since: int = 0,
        until: int = 2**40,
        offset: int = Query(0, ge=0),
        limit: int = Query(25, ge=1, le=100),
        p=review_project,
    ):
        with connection(path) as db:
            clause = """ FROM traces WHERE project=? AND recorded BETWEEN ? AND ?
                AND instr(lower(body),lower(?))>0 AND (?='' OR session=?) AND (?='' OR agent=?) """
            args = (p, since, until, q, session, session, agent, agent)
            total = db.execute("SELECT count(*)" + clause, args).fetchone()[0]
            rows = db.execute(
                """SELECT id,session,agent,recorded,json_extract(body,'$.version') version,
                json_extract(body,'$.intent') intent,json_extract(body,'$.mode') mode,
                json_extract(body,'$.model') model,json_extract(body,'$.duration_ms') duration_ms"""
                + clause
                + "ORDER BY recorded DESC,id LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )
            return {"total": total, "items": [dict(r) for r in rows]}

    @app.get("/api/traces/{trace_id}")
    def detail(trace_id: str, p=review_project):
        with connection(path) as db:
            row = db.execute(
                "SELECT body FROM traces WHERE project=? AND id=?", (p, trace_id)
            ).fetchone()
            if not row:
                raise KeyError("Trace")
            grant = db.execute(
                "SELECT target,license FROM training WHERE project=? AND trace=?",
                (p, trace_id),
            ).fetchone()
            trace = json.loads(row[0])
            return trace | {
                "requires_training_correction": requires_training_correction(
                    db, p, trace
                ),
                "training": dict(grant) if grant else None,
                "annotations": [
                    dict(annotation)
                    for annotation in db.execute(
                        """SELECT id,created,actor,reviewer,category,span,evidence FROM annotations
                           WHERE project=? AND trace=? ORDER BY created DESC,rowid DESC LIMIT 25""",
                        (p, trace_id),
                    )
                ],
                "judgments": [
                    dict(j)
                    for j in db.execute(
                        """SELECT id,created,model,rubric_version,rubric_sha256,evaluator,verdict,confidence,message_index,evidence,reason
                       FROM judgments WHERE project=? AND trace=? ORDER BY created DESC,rowid DESC LIMIT 25""",
                        (p, trace_id),
                    )
                ],
                "findings": [
                    json.loads(r[0]) | {"cluster": r[1]}
                    for r in db.execute(
                        "SELECT body,cluster FROM findings WHERE project=? AND trace=?",
                        (p, trace_id),
                    )
                ],
            }

    @app.delete("/api/traces/{trace_id}")
    def remove(trace_id: str, identity=owner_identity):
        with credential_transaction(path, identity) as (db, p, _):
            if not delete_traces(db, p, trace_id=trace_id):
                raise KeyError("Trace")
            audit(db, p, "trace.deleted", "1")
        return {"deleted": True}

    @app.get("/api/conversations")
    def sessions(
        q: str = Query("", max_length=160),
        offset: int = Query(0, ge=0),
        p=review_project,
    ):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT session,count(*) turns, max(recorded) last_seen,
                count(DISTINCT agent) agents, sum(json_extract(body,'$.outcome.success')) reported_successes
                FROM traces WHERE project=? AND instr(lower(session),lower(?))>0 GROUP BY session
                ORDER BY last_seen DESC,session LIMIT 25 OFFSET ?""",
                    (p, q, offset),
                )
            ]

    @app.post("/api/model-registry")
    def register(data: ModelRegistration, identity=owner_identity):
        with credential_transaction(path, identity) as (db, p, _):
            fields = redact(data.model_dump())
            if db.execute(
                "SELECT 1 FROM models WHERE project=? AND id=?", (p, fields["id"])
            ).fetchone():
                raise Conflict("Model ID already registered")
            db.execute(
                """INSERT INTO models(project,id,provenance,license,artifact,training_dataset,training_config,parameters,memory_gib,created)
                   VALUES(:project,:id,:provenance,:license,:artifact,:training_dataset,:training_config,:parameters,:memory_gib,:created)""",
                fields | {"project": p, "created": now()},
            )
            audit(db, p, "model.registered", fields["id"])
        return {"id": fields["id"]}

    @app.get("/api/model-registry")
    def registry(p=review_project):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM models WHERE project=? ORDER BY id", (p,)
                )
            ]

    @app.get("/api/models")
    def models(p=review_project):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT agent,json_extract(body,'$.model') model,
               json_extract(body,'$.prompt_version') prompt_version,json_extract(body,'$.version') agent_version,
               count(*) traces,avg(json_extract(body,'$.duration_ms')) mean_latency_ms,
               count(json_extract(body,'$.outcome.success')) measured,
               sum(json_extract(body,'$.outcome.success')) successes FROM traces WHERE project=?
               GROUP BY agent,model,prompt_version,agent_version ORDER BY traces DESC""",
                    (p,),
                )
            ]

    @app.get("/api/issues")
    def issues(p=review_project):
        with connection(path) as db:
            return issue_list(db, p)

    @app.get("/api/issues/{issue}")
    def failure(issue: str, p=review_project):
        with connection(path) as db:
            detail = issue_detail(db, p, issue)
            detail["evaluation"] = evaluation_options(db, p, detail)
            return detail

    @app.post("/api/issues/{issue}")
    def review(issue: str, data: Review, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            if not db.execute(
                "UPDATE clusters SET status=? WHERE project=? AND id=? AND status!='merged'",
                (data.status, p, issue),
            ).rowcount:
                raise KeyError("Issue")
            audit(db, p, "issue." + data.status, issue, actor=actor)
        return {"status": data.status}

    @app.post("/api/issues/{issue}/merge")
    def merge(issue: str, data: MergeRequest, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            return {
                "id": merge_clusters(db, p, issue, data.target, redact(data.reason), actor=actor)
            }

    @app.post("/api/issues/{issue}/split")
    def split(issue: str, data: SplitRequest, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            return {
                "id": split_cluster(db, p, issue, data.traces, redact(data.reason), actor=actor)
            }

    @app.get("/api/datasets")
    def datasets(p=review_project):
        with connection(path) as db:
            return [
                metadata | {"partitions": Counter(case["partition"] for case in cases)}
                for metadata, cases in project_snapshots(db, p)
            ]

    @app.get("/api/datasets/{dataset}/detectors")
    def detector_report(dataset: str, p=review_project):
        with connection(path) as db:
            return fixture_detector_report(db, p, dataset)

    @app.post("/api/experiments")
    def experiment(data: ExperimentRequest, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            return {
                "id": evaluation.launch(db, p, data.cluster, data.dataset, data.budget, actor=actor)
            }

    @app.post("/api/schedules")
    def add_schedule(data: ScheduleRequest, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            return {"id": schedule(db, p, **data.model_dump(), actor=actor)}

    @app.get("/api/schedules")
    def schedules(p=review_project):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM schedules WHERE project=? ORDER BY due", (p,)
                )
            ]

    @app.put("/api/schedules/{key}")
    def change_interval(key: str, data: ScheduleInterval, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            if not db.execute(
                "UPDATE schedules SET interval_seconds=?, due=? WHERE project=? AND id=?",
                (data.interval_seconds, now() + data.interval_seconds, p, key),
            ).rowcount:
                raise KeyError("Schedule")
            audit(db, p, "schedule.updated", key, actor=actor)
        return {"updated": True}

    @app.delete("/api/schedules/{key}")
    def cancel_schedule(key: str, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            if not db.execute(
                "DELETE FROM schedules WHERE project=? AND id=?", (p, key)
            ).rowcount:
                raise KeyError("Schedule")
            audit(db, p, "schedule.deleted", key, actor=actor)
        return {"deleted": True}

    @app.get("/api/experiments")
    def experiments(p=review_project):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT id,cluster,baseline,status,created,dataset,json_extract(report,'$.mode') mode,
                              coalesce(json_extract(report,'$.workload'),?) workload
                       FROM experiments WHERE project=? ORDER BY created DESC,id""",
                    (project_workload(db, p), p),
                )
            ]

    def experiment_row(db, p, key):
        row = db.execute(
            "SELECT * FROM experiments WHERE project=? AND id=?", (p, key)
        ).fetchone()
        if not row:
            raise KeyError("Experiment")
        report = json.loads(row["report"])
        if "workload" not in report:
            report["workload"] = project_workload(db, p)
        return dict(row) | {"report": report}

    @app.get("/api/experiments/{key}")
    def report(key: str, p=review_project):
        with connection(path) as db:
            return experiment_row(db, p, key)

    @app.get("/api/experiments/{key}/patch")
    def diff(key: str, p=review_project):
        with connection(path) as db:
            return Response(
                experiment_row(db, p, key)["report"]["diff"],
                media_type="text/x-diff",
                headers={"Content-Disposition": 'attachment; filename="agent.patch"'},
            )

    @app.post("/api/experiments/{key}")
    def decide(key: str, data: Decision, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            return {"status": evaluation.decide(db, p, key, data.action, actor=actor)}

    @app.post("/api/traces/{key}/training")
    def consent(key: str, data: Consent, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            training_row(db, p, key, data.correction, data.license, actor=actor)
        return {"eligible": True}

    @app.delete("/api/traces/{key}/training")
    def withdraw_consent(key: str, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            revoke_training(db, p, key, actor=actor)
        return {"eligible": False}

    @app.post("/api/traces/{key}/annotations")
    def human_review(key: str, data: Annotation, identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            reviewer = identity.name if actor is not None else data.reviewer
            return {
                "cluster": annotate(
                    db, p, key, data.category, data.evidence, data.span, reviewer,
                    actor=actor,
                )
            }

    @app.get("/api/training")
    def training(p=review_project):
        with connection(path) as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT trace,license FROM training WHERE project=? ORDER BY trace",
                    (p,),
                )
            ]

    @app.get("/api/training/export")
    def export(identity=review_identity):
        with credential_transaction(path, identity) as (db, p, actor):
            rows = export_training(db, p)
            audit(db, p, "training.export", str(len(rows)), actor=actor)
        return Response(
            "".join(canonical(r) + "\n" for r in rows),
            media_type="application/x-ndjson",
            headers={"Content-Disposition": 'attachment; filename="training.jsonl"'},
        )

    app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="console")
    return app
