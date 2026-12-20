"""Incident platform HTTP API."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel
from sqlalchemy import select

from irp import db
from irp.agent.context import Backends
from irp.agent.investigator import run_investigation
from irp.analysis import ERR_RATIO, P95
from irp.config import get_settings
from irp.ingest.alertmanager import AMPayload, add_event, process_payload, transition
from irp.models import (
    Deployment, Evidence, Incident, Investigation, InvestigationStep, Recommendation, Report, RunbookChunk, utcnow,
)
from irp.reporting.postmortem import generate_postmortem
from irp.runbooks.store import index_runbooks, search_runbooks
from irp.setup import check_setup
from irp.telemetry.clients import TelemetryUnavailable
from irp.wiring import build_backends

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("irp")

ALERTS_RECEIVED = Counter("irp_alerts_received_total", "Alerts received", ["action"])
INVESTIGATION_SECONDS = Histogram("irp_investigation_seconds", "Investigation duration",
                                  buckets=(1, 2, 5, 10, 20, 40, 80, 160))

app = FastAPI(title="Automated Incident Response Platform")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
state: dict = {}
INGEST_LOCK = threading.Lock()
SETUP_LOCK = threading.Lock()
UNGATED = ("/api/setup", "/healthz", "/metrics")


def backends() -> Backends:
    return state["backends"]


def refresh_setup() -> dict:
    """Validate integrations; build backends and index runbooks once everything is verified."""
    settings = get_settings()
    with SETUP_LOCK:
        status = check_setup(settings)
        if status["ready"] and "backends" not in state:
            try:
                state["backends"] = build_backends(settings)
                with db.session_scope() as s:
                    status["runbooks"] = index_runbooks(s, settings.runbooks_path, state["backends"].embedder)
            except Exception as exc:  # noqa: BLE001 - surface wiring failures as a setup failure
                state.pop("backends", None)
                status["ready"] = False
                status["checks"].append({"name": "initialization", "required": True, "ok": False,
                                         "detail": f"{type(exc).__name__}: {exc}"})
        status["ready"] = status["ready"] and "backends" in state
        state["setup"] = status
    for c in status["checks"]:
        log.log(logging.INFO if c["ok"] else logging.WARNING, "setup %s: %s", c["name"], c["detail"])
    return status


@app.on_event("startup")
def startup() -> None:
    settings = get_settings()
    db.init_engine(settings.database_url)
    for attempt in range(30):
        try:
            db.create_all()
            break
        except Exception as exc:  # noqa: BLE001 - wait for the database container
            log.warning("database not ready (%s), retrying", exc)
            time.sleep(2)
    refresh_setup()


@app.middleware("http")
async def require_setup(request: Request, call_next):
    path = request.url.path
    if request.method != "OPTIONS" and not path.startswith(UNGATED) and not state.get("setup", {}).get("ready"):
        return JSONResponse(status_code=503, content={
            "detail": "platform is not set up; see /api/setup", "setup": state.get("setup")})
    return await call_next(request)


@app.get("/api/setup")
def get_setup():
    return state.get("setup") or {"ready": False, "checks": []}


@app.post("/api/setup/recheck")
def recheck_setup():
    return refresh_setup()


# --- helpers ------------------------------------------------------------------------------

def _iso(dt):
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def incident_dict(i: Incident, full: bool = False) -> dict:
    d = {
        "id": i.id, "title": i.title, "service": i.service, "severity": i.severity, "status": i.status,
        "triggering_metric": i.triggering_metric, "current_value": i.current_value,
        "baseline_value": i.baseline_value, "threshold": i.threshold, "started_at": _iso(i.started_at),
        "resolved_at": _iso(i.resolved_at), "affected_services": i.affected_services,
        "confirmed_root_cause": i.confirmed_root_cause, "confirmed_commit": i.confirmed_commit,
        "alert_count": len(i.alerts),
    }
    if full:
        d["alerts"] = [{
            "id": a.id, "fingerprint": a.fingerprint, "alertname": a.alertname, "service": a.service,
            "severity": a.severity, "metric": a.metric, "status": a.status, "value": a.value,
            "baseline_value": a.baseline_value, "starts_at": _iso(a.starts_at), "ends_at": _iso(a.ends_at),
            "received_count": a.received_count, "labels": a.labels, "annotations": a.annotations,
        } for a in i.alerts]
        d["events"] = [{"ts": _iso(e.ts), "kind": e.kind, "message": e.message, "data": e.data} for e in i.events]
    return d


def schedule_investigation(incident_id: str, delay_s: float) -> None:
    def run():
        time.sleep(delay_s)
        t0 = time.perf_counter()
        try:
            run_investigation(incident_id, backends())
        finally:
            INVESTIGATION_SECONDS.observe(time.perf_counter() - t0)
    threading.Thread(target=run, daemon=True, name=f"investigate-{incident_id}").start()


def baseline_lookup(na) -> float | None:
    prom = backends().prom
    expr = (P95 if na.metric.startswith("latency") else ERR_RATIO).format(svc=na.service, w="5m")
    try:
        return prom.scalar(expr, na.starts_at - timedelta(minutes=2))
    except TelemetryUnavailable:
        return None


# --- alert ingestion ------------------------------------------------------------------

@app.post("/api/alerts/alertmanager")
def alertmanager_webhook(payload: AMPayload):
    settings = get_settings()
    # Alertmanager sends one webhook per alert group concurrently; correlation into a single
    # incident needs these to be applied one at a time.
    with INGEST_LOCK, db.session_scope() as s:
        actions = process_payload(s, payload, backends().static_topology, settings.correlation_window_s,
                                  baseline_lookup=baseline_lookup)
        for act in actions:
            if act["action"] == "incident_resolved":
                inc = s.get(Incident, act["incident_id"])
                generate_postmortem(s, inc)
    for act in actions:
        ALERTS_RECEIVED.labels(act["action"]).inc()
        if act["action"] == "created":
            schedule_investigation(act["incident_id"], settings.investigation_delay_s)
    return {"actions": actions}


# --- incidents --------------------------------------------------------------------------

@app.get("/api/incidents")
def list_incidents(status: str | None = None, limit: int = 100):
    with db.session_scope() as s:
        stmt = select(Incident).order_by(Incident.started_at.desc()).limit(limit)
        if status == "active":
            stmt = stmt.where(Incident.status != "resolved")
        elif status:
            stmt = stmt.where(Incident.status == status)
        return [incident_dict(i) for i in s.scalars(stmt).all()]


@app.get("/api/incidents/{incident_id}")
def get_incident(incident_id: str):
    with db.session_scope() as s:
        inc = s.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(404, "incident not found")
        return incident_dict(inc, full=True)


@app.post("/api/incidents/{incident_id}/investigate")
def reinvestigate(incident_id: str):
    with db.session_scope() as s:
        if s.get(Incident, incident_id) is None:
            raise HTTPException(404, "incident not found")
    schedule_investigation(incident_id, 0)
    return {"scheduled": True}


def investigation_dict(inv: Investigation, s, with_steps: bool = True) -> dict:
    d = {
        "id": inv.id, "incident_id": inv.incident_id, "status": inv.status, "llm_mode": inv.llm_mode,
        "model": inv.model, "started_at": _iso(inv.started_at), "finished_at": _iso(inv.finished_at),
        "duration_s": inv.duration_s, "prompt_tokens": inv.prompt_tokens,
        "completion_tokens": inv.completion_tokens, "cost_usd": inv.cost_usd, "result": inv.result,
        "error": inv.error,
    }
    if with_steps:
        steps = s.scalars(select(InvestigationStep).where(InvestigationStep.investigation_id == inv.id)
                          .order_by(InvestigationStep.seq)).all()
        d["steps"] = [{"seq": st.seq, "kind": st.kind, "tool": st.tool, "args": st.args, "summary": st.summary,
                       "evidence_ids": st.evidence_ids, "started_at": _iso(st.started_at),
                       "duration_ms": st.duration_ms, "tokens": st.tokens} for st in steps]
        ev = s.scalars(select(Evidence).where(Evidence.investigation_id == inv.id)).all()
        d["evidence"] = {e.id.split("-", 1)[1]: {"kind": e.kind, "source": e.source, "summary": e.summary,
                                                  "data": e.data} for e in ev}
    return d


@app.get("/api/incidents/{incident_id}/investigation")
def latest_investigation(incident_id: str):
    with db.session_scope() as s:
        inv = s.scalars(select(Investigation).where(Investigation.incident_id == incident_id)
                        .order_by(Investigation.id.desc())).first()
        if inv is None:
            raise HTTPException(404, "no investigation yet")
        return investigation_dict(inv, s)


@app.get("/api/investigations")
def list_investigations(limit: int = 50):
    with db.session_scope() as s:
        rows = s.scalars(select(Investigation).order_by(Investigation.id.desc()).limit(limit)).all()
        return [investigation_dict(r, s, with_steps=False) for r in rows]


@app.get("/api/incidents/{incident_id}/reports")
def list_reports(incident_id: str):
    with db.session_scope() as s:
        rows = s.scalars(select(Report).where(Report.incident_id == incident_id).order_by(Report.id.desc())).all()
        return [{"id": r.id, "kind": r.kind, "created_at": _iso(r.created_at), "markdown": r.markdown,
                 "data": r.data, "delivery": r.delivery} for r in rows]


@app.get("/api/reports/{report_id}.md", response_class=PlainTextResponse)
def report_markdown(report_id: int):
    with db.session_scope() as s:
        r = s.get(Report, report_id)
        if r is None:
            raise HTTPException(404)
        return r.markdown


class StatusIn(BaseModel):
    status: str
    actor: str = "operator"


@app.post("/api/incidents/{incident_id}/status")
def set_status(incident_id: str, body: StatusIn):
    with db.session_scope() as s:
        inc = s.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(404)
        try:
            transition(s, inc, body.status, body.actor)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if body.status == "resolved":
            generate_postmortem(s, inc)
        return incident_dict(inc)


class ResolveIn(BaseModel):
    root_cause: str | None = None
    commit_sha: str | None = None
    resolved_by: str = "operator"


@app.post("/api/incidents/{incident_id}/resolve")
def resolve(incident_id: str, body: ResolveIn):
    """Resolve (or annotate a resolved incident) with a human-confirmed root cause; regenerates the postmortem."""
    with db.session_scope() as s:
        inc = s.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(404)
        if body.root_cause:
            inc.confirmed_root_cause = body.root_cause
        if body.commit_sha:
            inc.confirmed_commit = body.commit_sha
        if inc.status != "resolved":
            transition(s, inc, "resolved", body.resolved_by)
        add_event(s, inc, "root_cause_confirmed", f"root cause recorded by {body.resolved_by}",
                  {"root_cause": body.root_cause, "commit": body.commit_sha})
        report = generate_postmortem(s, inc)
        return {"incident": incident_dict(inc), "postmortem_id": report.id}


# --- recommendations (human approval gate) ---------------------------------------------

@app.get("/api/incidents/{incident_id}/recommendations")
def list_recommendations(incident_id: str):
    with db.session_scope() as s:
        rows = s.scalars(select(Recommendation).where(Recommendation.incident_id == incident_id)).all()
        return [{"id": r.id, "action": r.action, "rationale": r.rationale, "citations": r.citations,
                 "status": r.status, "decided_by": r.decided_by, "decided_at": _iso(r.decided_at)} for r in rows]


class DecisionIn(BaseModel):
    decision: str  # approved | rejected
    by: str


@app.post("/api/recommendations/{rec_id}/decision")
def decide(rec_id: int, body: DecisionIn):
    """Records a human decision. Approval does not execute anything: the platform is read-only."""
    if body.decision not in ("approved", "rejected"):
        raise HTTPException(422, "decision must be approved or rejected")
    with db.session_scope() as s:
        r = s.get(Recommendation, rec_id)
        if r is None:
            raise HTTPException(404)
        r.status, r.decided_by, r.decided_at = body.decision, body.by, utcnow()
        inc = s.get(Incident, r.incident_id)
        add_event(s, inc, "recommendation", f"'{r.action[:80]}' {body.decision} by {body.by} (not auto-executed)")
        return {"id": r.id, "status": r.status, "executed": False}


# --- deployments ----------------------------------------------------------------------

class DeploymentIn(BaseModel):
    service: str
    sha: str
    version: str | None = None
    deployed_at: datetime | None = None
    deployed_by: str = "unknown"
    environment: str = "production"


@app.post("/api/deployments")
def record_deployment(body: DeploymentIn):
    with db.session_scope() as s:
        d = Deployment(service=body.service, sha=body.sha, version=body.version or body.sha[:8],
                       deployed_at=body.deployed_at or utcnow(), deployed_by=body.deployed_by,
                       environment=body.environment)
        s.add(d)
        s.flush()
        return {"id": d.id}


@app.get("/api/deployments")
def list_deployments(limit: int = 50):
    with db.session_scope() as s:
        rows = s.scalars(select(Deployment).order_by(Deployment.deployed_at.desc()).limit(limit)).all()
        return [{"id": d.id, "service": d.service, "sha": d.sha, "version": d.version,
                 "deployed_at": _iso(d.deployed_at), "deployed_by": d.deployed_by} for d in rows]


# --- telemetry views for the dashboard ------------------------------------------------------

@app.get("/api/services/health")
def services_health():
    prom = backends().prom
    services = backends().target.services
    out = []
    for svc in services:
        def q(expr):
            try:
                return prom.scalar(expr)
            except TelemetryUnavailable:
                return None
        try:
            ver = prom.query(f'app_build_info{{service="{svc}"}}')
            version = ver[0][0].get("version") if ver else None
        except TelemetryUnavailable:
            version = None
        out.append({
            "service": svc,
            "rps": q(f'sum(rate(http_requests_total{{service="{svc}"}}[1m]))'),
            "error_ratio": q(ERR_RATIO.format(svc=svc, w="1m")),
            "p95_s": q(P95.format(svc=svc, w="1m")),
            "version": version,
        })
    return out


@app.get("/api/services/{service}/series")
def service_series(service: str, minutes: int = 30):
    prom = backends().prom
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=minutes)
    out = {}
    for name, expr in (("error_ratio", ERR_RATIO.format(svc=service, w="30s")),
                       ("p95_s", P95.format(svc=service, w="30s")),
                       ("rps", f'sum(rate(http_requests_total{{service="{service}"}}[30s]))')):
        try:
            rows = prom.query_range(expr, start, end, step=15)
            out[name] = rows[0][1] if rows else []
        except TelemetryUnavailable:
            out[name] = []
    return out


@app.get("/api/services/dependencies")
def dependencies():
    b = backends()
    topo = b.static_topology
    counts = {}
    try:
        deps = b.jaeger.dependencies(datetime.now(timezone.utc), 3600)
        if deps:
            from irp.topology import Topology
            live = Topology(edges=[(d["parent"], d["child"]) for d in deps], source="traces")
            counts = {f"{d['parent']}->{d['child']}": d.get("callCount", 0) for d in deps}
            topo = live.merge(topo)
    except TelemetryUnavailable:
        pass
    return {"edges": topo.edges, "source": topo.source, "call_counts": counts}


@app.get("/api/incidents/{incident_id}/logs")
def incident_logs(incident_id: str, service: str | None = None, level: str = "error", limit: int = 100):
    with db.session_scope() as s:
        inc = s.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(404)
        svc = service or inc.service
        start = (inc.started_at if inc.started_at.tzinfo else inc.started_at.replace(tzinfo=timezone.utc))
        end = inc.resolved_at or datetime.now(timezone.utc)
    sel = f'{{service="{svc}"' + (f', level="{level}"' if level != "any" else "") + "}"
    try:
        return backends().loki.query_logs(sel, start - timedelta(minutes=5),
                                          end if end.tzinfo else end.replace(tzinfo=timezone.utc), limit=limit)
    except TelemetryUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/traces/{trace_id}")
def get_trace(trace_id: str):
    try:
        resp = backends().jaeger.http.get(f"{backends().jaeger.base}/api/traces/{trace_id}")
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/runbooks/search")
def runbook_search(q: str, service: str | None = None, k: int = 4):
    with db.session_scope() as s:
        return search_runbooks(s, q, backends().embedder, [service] if service else None, k)


@app.post("/api/runbooks/reindex")
def runbook_reindex():
    with db.session_scope() as s:
        return index_runbooks(s, get_settings().runbooks_path, backends().embedder)


@app.get("/api/runbooks")
def list_runbooks():
    with db.session_scope() as s:
        rows = s.scalars(select(RunbookChunk).order_by(RunbookChunk.runbook_id, RunbookChunk.id)).all()
        return [{"citation": f"{r.runbook_id}#{r.anchor}", "title": r.runbook_title, "section": r.section,
                 "services": r.services.strip(",").split(","), "embedding_model": r.embedding_model} for r in rows]


@app.get("/healthz")
def healthz():
    return {"status": "ok", "ready": bool(state.get("setup", {}).get("ready"))}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
