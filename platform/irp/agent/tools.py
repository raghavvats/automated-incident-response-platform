"""Typed, read-only investigation tools.

Every tool takes a Pydantic input model and returns a Pydantic output model that carries
the evidence IDs it registered, so conclusions can cite the data they rest on.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from irp.agent.context import ToolContext
from irp.analysis import (
    ERR_RATIO,
    P95,
    REQS,
    behavior_around,
    group_exceptions,
    summarize_traces,
)
from irp.models import Deployment
from irp.ranking.baseline import most_recent_deployment
from irp.ranking.engine import is_project_frame, rank_commits, service_of_path
from irp.ranking.types import CandidateCommit, ExceptionSignature, FileChangeIn, IncidentContext, RankingResult
from irp.telemetry.clients import TelemetryUnavailable
from irp.topology import Topology


@dataclass
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    fn: Callable[[ToolContext, BaseModel], BaseModel]

    def schema(self) -> dict:
        params = self.input_model.model_json_schema()
        params.pop("title", None)
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": params}}

    def run(self, ctx: ToolContext, args: dict) -> BaseModel:
        out = self.fn(ctx, self.input_model(**(args or {})))
        ctx.results[self.name] = out
        return out


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, input_model: type[BaseModel]):
    def deco(fn):
        REGISTRY[name] = Tool(name, description, input_model, fn)
        return fn
    return deco


class ToolOutput(BaseModel):
    summary: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


def _safe(ctx: ToolContext, what: str, fn, default=None):
    try:
        return fn()
    except TelemetryUnavailable as exc:
        ctx.note_gap(f"{what} unavailable: {exc}")
        return default


# --- get_service_metrics ----------------------------------------------------------------

class MetricsIn(BaseModel):
    service: str
    lookback_minutes: float = Field(15, description="Minutes before anomaly onset to include")


class MetricValue(BaseModel):
    current: float | None
    baseline: float | None


class MetricsOut(ToolOutput):
    service: str
    request_rate_rps: MetricValue
    error_ratio: MetricValue
    p95_latency_s: MetricValue
    onset: datetime | None
    onset_method: str
    error_ratio_series: list[tuple[int, float]] = Field(default_factory=list)
    p95_series: list[tuple[int, float]] = Field(default_factory=list)


@tool("get_service_metrics",
      "Request rate, 5xx error ratio and p95 latency for a service: current vs pre-incident baseline, "
      "plus time series and the detected anomaly onset.", MetricsIn)
def get_service_metrics(ctx: ToolContext, inp: MetricsIn) -> MetricsOut:
    prom = ctx.backends.prom
    schema = ctx.metric_schema()
    onset_info = ctx.onset()
    onset = onset_info["onset"]
    base_at = onset - timedelta(seconds=30)
    svc = inp.service

    def q(expr: str, at: datetime):
        return _safe(ctx, "prometheus", lambda: prom.scalar(expr, at)) if prom else None

    err_q = schema.err_ratio.format(svc=svc, w="1m")
    p95_q = schema.p95.format(svc=svc, w="1m")
    rps_cur = q(f"{schema.reqs.format(svc=svc, w='1m')} / 60", ctx.now)
    rps_base = q(f"{schema.reqs.format(svc=svc, w='5m')} / 300", base_at)
    err_cur = q(err_q, ctx.now)
    err_base = q(schema.err_ratio.format(svc=svc, w="5m"), base_at)
    p95_cur = q(p95_q, ctx.now)
    p95_base = q(schema.p95.format(svc=svc, w="5m"), base_at)
    series_err, series_p95 = [], []
    if prom:
        start = onset - timedelta(minutes=inp.lookback_minutes)
        rows = _safe(ctx, "prometheus", lambda: prom.query_range(schema.err_ratio.format(svc=svc, w="30s"), start,
                                                                  ctx.now, step=15), [])
        series_err = [(int(t), round(v, 4)) for t, v in rows[0][1]] if rows else []
        rows = _safe(ctx, "prometheus", lambda: prom.query_range(schema.p95.format(svc=svc, w="30s"), start,
                                                                  ctx.now, step=15), [])
        series_p95 = [(int(t), round(v, 4)) for t, v in rows[0][1]] if rows else []
    else:
        ctx.note_gap("metrics backend not configured")

    def fmt(v, pct=False):
        if v is None:
            return "n/a"
        return f"{v:.1%}" if pct else f"{v:.3g}"

    summary = (
        f"{svc}: error ratio {fmt(err_base, True)} -> {fmt(err_cur, True)}, "
        f"p95 {fmt(p95_base)}s -> {fmt(p95_cur)}s, {fmt(rps_cur)} req/s (baseline {fmt(rps_base)})"
    )
    eid = ctx.add_evidence("metric", "prometheus", summary, {
        "service": svc, "error_ratio": [err_base, err_cur], "p95_s": [p95_base, p95_cur],
        "rps": [rps_base, rps_cur], "error_ratio_series": series_err, "p95_series": series_p95,
        "promql": {"error_ratio": err_q, "p95": p95_q},
    })
    ids = [eid] + ([onset_info["evidence_id"]] if onset_info.get("evidence_id") else [])
    return MetricsOut(
        service=svc,
        request_rate_rps=MetricValue(current=rps_cur, baseline=rps_base),
        error_ratio=MetricValue(current=err_cur, baseline=err_base),
        p95_latency_s=MetricValue(current=p95_cur, baseline=p95_base),
        onset=onset,
        onset_method=onset_info["method"],
        error_ratio_series=series_err,
        p95_series=series_p95,
        summary=summary,
        evidence_ids=ids,
    )


# --- search_logs ------------------------------------------------------------------------

class LogsIn(BaseModel):
    service: str
    level: Literal["error", "warning", "info", "any"] = "error"
    contains: str | None = Field(None, description="Optional substring filter")
    lookback_minutes: float = 5
    limit: int = 500


class ExceptionSummary(BaseModel):
    signature: ExceptionSignature
    first_seen: str
    last_seen: str
    endpoints: list[str]
    sample_request_ids: list[str]
    sample_trace_ids: list[str]
    stacktrace_excerpt: str
    evidence_id: str


class LogsOut(ToolOutput):
    service: str
    matched: int
    truncated: bool
    exceptions: list[ExceptionSummary]
    samples: list[dict]


def _sample(entry: dict) -> dict:
    keys = ("ts", "service", "level", "msg", "endpoint", "status", "request_id", "user_id", "trace_id")
    return {k: entry.get(k) for k in keys if entry.get(k) is not None}


@tool("search_logs",
      "Search structured service logs (Loki) around the incident; groups exceptions into signatures "
      "with parsed stack frames.", LogsIn)
def search_logs(ctx: ToolContext, inp: LogsIn) -> LogsOut:
    loki = ctx.backends.loki
    if loki is None:
        ctx.note_gap("log backend not configured")
        return LogsOut(service=inp.service, matched=0, truncated=False, exceptions=[], samples=[],
                       summary="logs unavailable")
    selector = f'{{service="{inp.service}"' + (f', level="{inp.level}"' if inp.level != "any" else "") + "}"
    logql = selector + (f' |= "{inp.contains}"' if inp.contains else "")
    start = ctx.onset()["onset"] - timedelta(minutes=inp.lookback_minutes)
    entries = _safe(ctx, "logs", lambda: loki.query_logs(logql, start, ctx.now, limit=inp.limit), [])
    t = ctx.backends.target
    groups = group_exceptions(entries, t.stack_path_prefix, t.repo_path_prefix)
    excs = []
    for sig, meta in groups[:8]:
        eid = ctx.add_evidence(
            "exception", "loki",
            f"{sig.count}x {sig.exc_type} in {sig.service}: {sig.message[:160]}",
            {"signature": sig.model_dump(), **meta},
        )
        sig.evidence_id = eid
        excs.append(ExceptionSummary(signature=sig, sample_request_ids=meta["request_ids"],
                                     sample_trace_ids=meta["trace_ids"], evidence_id=eid,
                                     **{k: meta[k] for k in ("first_seen", "last_seen", "endpoints",
                                                             "stacktrace_excerpt")}))
    samples = [_sample(e) for e in entries[:12]]
    summary = (
        f"{len(entries)} {inp.level} log lines from {inp.service}"
        + (f"; top exception {excs[0].signature.exc_type} x{excs[0].signature.count}" if excs else
           "; no exceptions with stack traces")
    )
    log_meta: dict = {"query": logql, "samples": samples}
    if getattr(loki, "last_lucene_query", None):
        log_meta["lucene"] = loki.last_lucene_query
    eid = ctx.add_evidence("logs", "opensearch" if "lucene" in log_meta else "loki", summary, log_meta)
    out = LogsOut(service=inp.service, matched=len(entries), truncated=len(entries) >= inp.limit,
                  exceptions=excs, samples=samples, summary=summary,
                  evidence_ids=[eid] + [e.evidence_id for e in excs])
    if inp.level == "error" and not inp.contains:
        ctx.results[f"logs:{inp.service}"] = out
    return out


# --- retrieve_distributed_traces --------------------------------------------------------

class TracesIn(BaseModel):
    service: str
    lookback_minutes: float = 3
    errors_only: bool = False
    min_duration_ms: int | None = None
    limit: int = 40


class TracesOut(ToolOutput):
    service: str
    trace_count: int
    operations: list[dict]
    slowest: list[dict]
    findings: list[str]


def trace_findings(stats: list[dict], service: str) -> list[str]:
    findings = []
    for op in stats:
        if op["errors"] and op["errors"] >= max(2, op["count"] * 0.2):
            findings.append(
                f"{op['service']} '{op['operation']}' failing in {op['errors']}/{op['count']} spans"
            )
    db_ops = [op for op in stats if op.get("db") or op["operation"].startswith("db.")]
    for op in db_ops:
        if op["p95_ms"] > 300:
            findings.append(f"database span {op['operation']} p95 {op['p95_ms']:.0f}ms (slow query/storage)")
    clients = [op for op in stats if "client" in op["kinds"] and op["p95_ms"] > 500]
    for op in clients:
        findings.append(f"{op['service']} outbound call '{op['operation']}' p95 {op['p95_ms']:.0f}ms")
    return findings[:8]


@tool("retrieve_distributed_traces",
      "Fetch recent distributed traces (Jaeger) for a service and summarize per-operation latency, "
      "errors, slow spans and downstream calls.", TracesIn)
def retrieve_distributed_traces(ctx: ToolContext, inp: TracesIn) -> TracesOut:
    jaeger = ctx.backends.jaeger
    if jaeger is None:
        ctx.note_gap("trace backend not configured")
        return TracesOut(service=inp.service, trace_count=0, operations=[], slowest=[], findings=[],
                         summary="traces unavailable")
    start = max(ctx.onset()["onset"], ctx.now - timedelta(minutes=inp.lookback_minutes))
    tags = {"error": "true"} if inp.errors_only else None
    min_dur = f"{inp.min_duration_ms}ms" if inp.min_duration_ms else None
    traces = _safe(ctx, "traces", lambda: jaeger.traces(inp.service, start, ctx.now, limit=inp.limit,
                                                        tags=tags, min_duration=min_dur), [])
    summ = summarize_traces(traces)
    findings = trace_findings(summ["operations"], inp.service)
    summary = f"{summ['trace_count']} traces for {inp.service}" + (
        "; " + "; ".join(findings[:3]) if findings else "; no notable span anomalies"
    )
    trace_ids = [t.get("traceID") for t in traces if isinstance(t, dict) and t.get("traceID")][:10]
    eid = ctx.add_evidence("traces", "jaeger", summary, {**summ, "findings": findings,
                                                          "errors_only": inp.errors_only,
                                                          "trace_ids": trace_ids})
    out = TracesOut(service=inp.service, trace_count=summ["trace_count"], operations=summ["operations"],
                    slowest=summ["slowest"], findings=findings, summary=summary, evidence_ids=[eid])
    ctx.results[f"traces:{inp.service}"] = out
    return out


# --- get_service_dependencies -----------------------------------------------------------

class DepsIn(BaseModel):
    service: str | None = None


class DepsOut(ToolOutput):
    edges: list[tuple[str, str]]
    upstream: list[str]
    downstream: list[str]
    source: str


def current_topology(ctx: ToolContext) -> Topology:
    if "topology" in ctx.results:
        return ctx.results["topology"]
    topo = ctx.backends.static_topology
    if ctx.backends.jaeger is not None:
        deps = _safe(ctx, "trace dependencies", lambda: ctx.backends.jaeger.dependencies(ctx.now, 1800), [])
        if deps:
            live = Topology(edges=[(d["parent"], d["child"]) for d in deps if d["parent"] != d["child"]],
                            source="traces",
                            call_counts={(d["parent"], d["child"]): d.get("callCount", 0) for d in deps})
            topo = live.merge(topo)
    ctx.results["topology"] = topo
    return topo


@tool("get_service_dependencies",
      "Service dependency graph derived from distributed traces (merged with the static topology); "
      "returns upstream callers and downstream callees for a service.", DepsIn)
def get_service_dependencies(ctx: ToolContext, inp: DepsIn) -> DepsOut:
    topo = current_topology(ctx)
    svc = inp.service or ctx.incident.service
    summary = (f"{svc}: upstream={topo.callers(svc) or '-'} downstream={topo.callees(svc) or '-'} "
               f"(source: {topo.source})")
    eid = ctx.add_evidence("topology", topo.source, summary, {"edges": topo.edges})
    return DepsOut(edges=topo.edges, upstream=topo.callers(svc), downstream=topo.callees(svc),
                   source=topo.source, summary=summary, evidence_ids=[eid])


# --- get_recent_deployments -------------------------------------------------------------

class DeploymentsIn(BaseModel):
    lookback_minutes: float = 30
    service: str | None = None


class DeploymentOut(BaseModel):
    service: str
    sha: str
    version: str
    deployed_at: datetime
    deployed_by: str
    seconds_before_onset: float


class DeploymentsOut(ToolOutput):
    deployments: list[DeploymentOut]


def _deployments(ctx: ToolContext, lookback_minutes: float, service: str | None = None) -> list[DeploymentOut]:
    onset = ctx.onset()["onset"]
    start = onset - timedelta(minutes=lookback_minutes)
    with ctx.backends.session_factory() as s:
        stmt = select(Deployment).where(Deployment.deployed_at >= start, Deployment.deployed_at <= ctx.now)
        if service:
            stmt = stmt.where(Deployment.service == service)
        rows = s.scalars(stmt.order_by(Deployment.deployed_at.desc())).all()
        out = []
        for d in rows:
            at = d.deployed_at if d.deployed_at.tzinfo else d.deployed_at.replace(tzinfo=onset.tzinfo)
            out.append(DeploymentOut(service=d.service, sha=d.sha, version=d.version, deployed_at=at,
                                     deployed_by=d.deployed_by,
                                     seconds_before_onset=round((onset - at).total_seconds(), 1)))
        return out


@tool("get_recent_deployments",
      "Deployments recorded around the incident (from the lookback window before onset until now).",
      DeploymentsIn)
def get_recent_deployments(ctx: ToolContext, inp: DeploymentsIn) -> DeploymentsOut:
    deps = _deployments(ctx, inp.lookback_minutes, inp.service)
    if not deps:
        ctx.note_gap(f"no deployments in the {inp.lookback_minutes:.0f} min before onset")
    summary = f"{len(deps)} deployment(s): " + ", ".join(
        f"{d.service}@{d.sha[:8]} ("
        + (f"{d.seconds_before_onset:.0f}s before onset" if d.seconds_before_onset >= 0
           else f"{-d.seconds_before_onset:.0f}s after onset") + ")"
        for d in deps[:6]
    )
    eid = ctx.add_evidence("deployments", "deploy-log", summary,
                           {"deployments": [d.model_dump(mode="json") for d in deps]})
    return DeploymentsOut(deployments=deps, summary=summary, evidence_ids=[eid])


# --- get_commit_history / get_commit_diff -----------------------------------------------

class HistoryIn(BaseModel):
    lookback_minutes: float = 60
    service: str | None = None
    limit: int = 30


class CommitOut(BaseModel):
    sha: str
    title: str
    author: str
    authored_at: datetime
    files: list[str]
    services: list[str]


class HistoryOut(ToolOutput):
    commits: list[CommitOut]


@tool("get_commit_history",
      "Recent Git commits plus commits deployed in the window, optionally limited to one service's directory.",
      HistoryIn)
def get_commit_history(ctx: ToolContext, inp: HistoryIn) -> HistoryOut:
    git = ctx.backends.git
    if git is None or not git.available():
        ctx.note_gap("git repository unavailable")
        return HistoryOut(commits=[], summary="git unavailable")
    since = ctx.onset()["onset"] - timedelta(minutes=inp.lookback_minutes)
    sdir = ctx.backends.target.service_dir
    paths = [f"{sdir}/{inp.service}/"] if inp.service else None
    commits = git.commits(since=since, paths=paths, limit=inp.limit)
    # a deploy can ship commits authored long before the lookback window
    seen = {c.sha for c in commits}
    for d in _deployments(ctx, inp.lookback_minutes):
        if any(s.startswith(d.sha) or d.sha.startswith(s) for s in seen):
            continue
        try:
            c = git.commit(d.sha)
        except Exception:  # noqa: BLE001 - unknown sha in this repo
            continue
        if paths and not any(f.startswith(paths[0]) for f in c.files):
            continue
        seen.add(c.sha)
        commits.append(c)
    out = [
        CommitOut(sha=c.sha, title=c.title, author=c.author, authored_at=c.authored_at, files=c.files,
                  services=sorted({s for s in (service_of_path(f, sdir) for f in c.files) if s}))
        for c in commits
    ]
    summary = f"{len(out)} commit(s) since {since:%H:%M:%S}Z" + (f" touching {inp.service}" if inp.service else "")
    eid = ctx.add_evidence("commits", "git", summary,
                           {"commits": [c.model_dump(mode="json") for c in out]})
    return HistoryOut(commits=out, summary=summary, evidence_ids=[eid])


class DiffIn(BaseModel):
    sha: str
    max_chars: int = 4000


class DiffOut(ToolOutput):
    sha: str
    title: str
    files: list[dict]
    diff: str
    truncated: bool


@tool("get_commit_diff", "Unified diff and touched functions for one commit.", DiffIn)
def get_commit_diff(ctx: ToolContext, inp: DiffIn) -> DiffOut:
    git = ctx.backends.git
    if git is None:
        ctx.note_gap("git repository unavailable")
        return DiffOut(sha=inp.sha, title="", files=[], diff="", truncated=False, summary="git unavailable")
    commit = git.commit(inp.sha)
    changes = git.file_changes(inp.sha)
    diff = git.diff(inp.sha)
    files = [{"path": ch.path, "added": len(ch.added_lines), "removed": len(ch.removed_lines),
              "functions": ch.functions} for ch in changes]
    summary = f"{commit.sha[:8]} '{commit.title}': " + ", ".join(
        f"{f['path']} (+{f['added']}/-{f['removed']})" for f in files)
    eid = ctx.add_evidence("diff", "git", summary, {"sha": commit.sha, "files": files,
                                                    "diff": diff[: inp.max_chars]})
    out = DiffOut(sha=commit.sha, title=commit.title, files=files, diff=diff[: inp.max_chars],
                  truncated=len(diff) > inp.max_chars, summary=summary, evidence_ids=[eid])
    ctx.results[f"diff:{commit.sha}"] = out
    return out


# --- rank_suspect_commits ---------------------------------------------------------------

class RankIn(BaseModel):
    lookback_minutes: float | None = Field(None, description="Candidate window; defaults to config")


class RankOut(ToolOutput):
    result: RankingResult
    baseline_most_recent: list[str]


def incident_exceptions(ctx: ToolContext) -> list[ExceptionSignature]:
    """Exception signatures from the failing and affected services (cached per service)."""
    sigs: list[ExceptionSignature] = []
    for svc in dict.fromkeys([ctx.incident.service, *ctx.incident.affected_services]):
        key = f"logs:{svc}"
        if key not in ctx.results:
            REGISTRY["search_logs"].fn(ctx, LogsIn(service=svc))
        if key in ctx.results:
            sigs += [e.signature for e in ctx.results[key].exceptions]
    wrappers = set(ctx.backends.target.wrapper_exceptions)
    roots = [s for s in sigs if s.exc_type not in wrappers]
    # wrapper errors only describe propagation when a root exception is visible
    chosen = roots or sigs
    attach_blame(ctx, chosen)
    return chosen


def running_revision(ctx: ToolContext, service: str, when: datetime | None) -> str | None:
    """The commit deployed to a service at a point in time (falls back to Git history)."""
    git = ctx.backends.git
    when = when or ctx.now
    deps = [d for d in _deployments(ctx, 24 * 60, service) if d.deployed_at <= when]
    if deps:
        return max(deps, key=lambda d: d.deployed_at).sha
    try:
        return git.revision_at(when) if git else None
    except RuntimeError:
        return None


def attach_blame(ctx: ToolContext, sigs: list[ExceptionSignature]) -> None:
    git = ctx.backends.git
    if git is None:
        return
    for sig in sigs:
        # the traceback kept is the newest one, so blame the code that service was running then
        rev = running_revision(ctx, sig.service, sig.last_seen or sig.first_seen)
        if not rev:
            continue
        for frame in sig.frames:
            if is_project_frame(frame.file):
                frame.blamed_sha = git.blame_line(rev, frame.file, frame.line)


def build_candidates(ctx: ToolContext, lookback_s: float) -> list[CandidateCommit]:
    git = ctx.backends.git
    cfg = ctx.backends.ranking_cfg
    deps = sorted(_deployments(ctx, lookback_s / 60), key=lambda d: d.deployed_at)
    by_sha: dict[str, list[DeploymentOut]] = {}
    for d in deps:
        by_sha.setdefault(d.sha, []).append(d)
    all_times = sorted({d.deployed_at for d in deps})
    bcfg = cfg["behavioral"]
    onset = ctx.onset()["onset"]
    cutoff = onset + timedelta(seconds=cfg["temporal"]["onset_grace_s"])
    live: dict[str, str] = {}
    for d in deps:
        if d.deployed_at <= cutoff:
            live[d.service] = d.sha
    candidates = []
    replaced = []
    for sha, ds in by_sha.items():
        # a deploy ships the commit's ancestors too, so a later deploy only replaces this commit
        # when the revision it brought in does not contain it
        running = {d.service: d.deployed_at for d in ds if d.deployed_at <= cutoff
                   and (live[d.service] == sha or not git or git.contains(live[d.service], sha) is not False)}
        after = [d for d in ds if d.deployed_at > cutoff]
        if not running and not after:
            replaced.append(sha)
            continue
        if running:
            deployed_at = min(running.values())
            services = sorted(running)
        else:
            deployed_at = min(d.deployed_at for d in after)
            services = sorted({d.service for d in after})
        try:
            commit = git.commit(sha) if git else None
            changes = git.file_changes(sha) if git else []
        except RuntimeError as exc:
            ctx.note_gap(f"commit {sha[:8]} not found in repository: {exc}")
            commit, changes = None, []
        behavior = []
        if ctx.backends.prom is not None:
            later = [t for t in all_times if t > deployed_at + timedelta(seconds=1)]
            earlier = [t for t in all_times if t < deployed_at - timedelta(seconds=1)]
            post_end = min([deployed_at + timedelta(seconds=bcfg["post_window_s"]), ctx.now, *later[:1]])
            # Before/after windows stop at neighbouring deploys so one deploy's effect is not
            # attributed to the next one.
            pre_s = bcfg["pre_window_s"]
            if earlier:
                pre_s = min(pre_s, int((deployed_at - earlier[-1]).total_seconds()))
            since_onset = (deployed_at - onset).total_seconds()
            if since_onset > cfg["temporal"]["onset_grace_s"]:
                # Deployed during the anomaly: compare against the anomalous period only,
                # otherwise the incident itself looks like this deploy's effect.
                pre_s = min(pre_s, int(since_onset) - 5)
            pre_s = max(10, pre_s)
            for svc in dict.fromkeys([*services, ctx.incident.service]):
                obs = _safe(ctx, "prometheus", lambda svc=svc, pre_s=pre_s: behavior_around(
                    ctx.backends.prom, svc, deployed_at, post_end, pre_s))
                if obs:
                    behavior.append(obs)
            if behavior:
                eid = ctx.add_evidence(
                    "behavior", "prometheus",
                    f"metrics around deploy of {sha[:8]}: " + "; ".join(
                        f"{o.service} err {o.errors_before:.0f}/{o.requests_before:.0f} -> "
                        f"{o.errors_after:.0f}/{o.requests_after:.0f}" for o in behavior),
                    {"sha": sha, "observations": [o.model_dump() for o in behavior]},
                )
                for o in behavior:
                    o.evidence_id = eid
        candidates.append(CandidateCommit(
            sha=sha,
            title=commit.title if commit else "(commit metadata unavailable)",
            author=commit.author if commit else "unknown",
            authored_at=commit.authored_at if commit else deployed_at,
            deployed_at=deployed_at,
            deployed_services=services,
            files=commit.files if commit else [],
            changes=[FileChangeIn(**ch.__dict__) for ch in changes],
            behavior=behavior,
        ))
    if replaced:
        ctx.note_gap(f"{len(replaced)} commit(s) excluded from ranking because a later deploy replaced them "
                     f"before onset: " + ", ".join(s[:8] for s in replaced))
    return candidates


@tool("rank_suspect_commits",
      "Deterministic, explainable ranking of recently deployed commits using temporal proximity, "
      "stack-trace overlap, service relevance, diff relevance and behavioral correlation. Scores are "
      "relative suspicion scores, not probabilities.", RankIn)
def rank_suspect_commits(ctx: ToolContext, inp: RankIn) -> RankOut:
    cfg = ctx.backends.ranking_cfg
    lookback_s = (inp.lookback_minutes * 60) if inp.lookback_minutes else cfg["temporal"]["lookback_s"]
    topo = current_topology(ctx)
    exceptions = incident_exceptions(ctx)
    endpoints = sorted({ep for key, r in ctx.results.items() if key.startswith("logs:")
                        for e in r.exceptions for ep in e.endpoints})
    ictx = IncidentContext(
        service=ctx.incident.service,
        onset=ctx.onset()["onset"],
        failure_mode=ctx.incident.failure_mode,
        affected_services=ctx.incident.affected_services,
        endpoints=endpoints,
        exceptions=exceptions,
        topology_edges=topo.edges,
    )
    candidates = build_candidates(ctx, lookback_s)
    result = rank_commits(candidates, ictx, cfg, topo)
    baseline = most_recent_deployment(candidates, ictx.onset, cfg["temporal"]["onset_grace_s"])
    top = result.ranked[0] if result.ranked else None
    summary = f"verdict={result.verdict}; " + (
        f"top {top.short_sha} '{top.title}' score {top.score:.2f} (coverage {top.coverage:.0%})"
        if top else "no candidate commits")
    eid = ctx.add_evidence("ranking", "ranking-engine", summary, result.model_dump(mode="json"))
    if ictx.exceptions == []:
        ctx.note_gap("no stack traces available; stack-trace overlap feature missing for all candidates")
    return RankOut(result=result, baseline_most_recent=baseline, summary=summary, evidence_ids=[eid])


# --- retrieve_runbooks ------------------------------------------------------------------

class RunbooksIn(BaseModel):
    query: str
    service: str | None = None
    k: int = 4


class RunbooksOut(ToolOutput):
    results: list[dict]


@tool("retrieve_runbooks",
      "Semantic search over operational runbooks, filtered by affected service metadata. Returns "
      "citable sections (runbook_id#section).", RunbooksIn)
def retrieve_runbooks(ctx: ToolContext, inp: RunbooksIn) -> RunbooksOut:
    from irp.runbooks.store import search_runbooks

    services = [inp.service] if inp.service else list(dict.fromkeys([ctx.incident.service,
                                                                     *ctx.incident.affected_services]))
    with ctx.backends.session_factory() as s:
        results = search_runbooks(s, inp.query, ctx.backends.embedder, services, inp.k)
    if not results:
        ctx.note_gap("no runbooks indexed")
    summary = "runbooks: " + ", ".join(f"{r['citation']} ({r['similarity']:.2f})" for r in results)
    eid = ctx.add_evidence("runbooks", "pgvector", summary, {"query": inp.query, "results": [
        {k: v for k, v in r.items() if k != "content"} for r in results]})
    return RunbooksOut(results=results, summary=summary, evidence_ids=[eid])


# --- estimate_user_impact ---------------------------------------------------------------

class ImpactIn(BaseModel):
    edge_service: str | None = Field(None, description="User-facing service used to count impact "
                                                       "(defaults to the target's edge service)")


@tool("estimate_user_impact",
      "Failed/slow requests, unique affected users, error rate vs baseline, affected endpoints, "
      "duration and dependency propagation. Each value is labelled measured or estimated.", ImpactIn)
def estimate_user_impact(ctx: ToolContext, inp: ImpactIn):
    from irp.impact import ImpactOut, estimate_impact

    edge = inp.edge_service or ctx.backends.target.edge_service or ctx.incident.service
    out: ImpactOut = estimate_impact(ctx, edge)
    return out


# --- generate_incident_brief / publish_slack_notification -------------------------------

class BriefIn(BaseModel):
    pass


class BriefOut(ToolOutput):
    report_id: int | None
    markdown: str


@tool("generate_incident_brief",
      "Compose the evidence-backed incident brief from everything gathered so far.", BriefIn)
def generate_incident_brief(ctx: ToolContext, inp: BriefIn) -> BriefOut:
    from irp.reporting.brief import build_brief, save_brief

    data = build_brief(ctx)
    report_id, markdown = save_brief(ctx, data)
    return BriefOut(report_id=report_id, markdown=markdown, summary=f"brief #{report_id} generated")


class SlackIn(BaseModel):
    channel: str | None = None


class SlackOut(ToolOutput):
    delivered: bool
    mode: str
    channel: str | None
    detail: str


@tool("publish_slack_notification",
      "Publish the latest incident brief to the configured Slack channel.", SlackIn)
def publish_slack_notification(ctx: ToolContext, inp: SlackIn) -> SlackOut:
    from irp.reporting.slack import publish_latest_brief

    res = publish_latest_brief(ctx, inp.channel)
    return SlackOut(**res, summary=f"slack: {res['mode']} ({res['detail']})")


class CauseRankIn(BaseModel):
    pass


class CauseRankOut(ToolOutput):
    result: dict


@tool(
    "rank_root_causes",
    "Rank anomalous services and non-commit root-cause candidates from metrics, traces, logs and topology. "
    "Use alongside or instead of rank_suspect_commits when no recent code deployment is responsible.",
    CauseRankIn,
)
def rank_root_causes(ctx: ToolContext, inp: CauseRankIn) -> CauseRankOut:
    from irp.ranking.causes import CauseCandidate, rank_causes

    topo = current_topology(ctx)
    services = list(dict.fromkeys([ctx.incident.service, *ctx.incident.affected_services]))
    candidates: list[CauseCandidate] = []
    for svc in services:
        err_ratio, p95_s, trace_errs, log_errs = None, None, 0, 0
        trace_ids: list[str] = []
        log_queries: list[str] = []
        promql_queries: list[str] = []
        ev_ids: list[str] = []
        onset = None
        runtime_signal = None
        category = "service_fault"

        for eid, item in ctx.evidence.items():
            d = item.data or {}
            if item.kind == "metric" and d.get("service") == svc:
                ev_ids.append(eid)
                if isinstance(d.get("error_ratio"), list) and len(d["error_ratio"]) >= 2:
                    err_ratio = d["error_ratio"][1]
                if isinstance(d.get("p95_s"), list) and len(d["p95_s"]) >= 2:
                    p95_s = d["p95_s"][1]
                if isinstance(d.get("promql"), dict):
                    promql_queries.extend(v for v in d["promql"].values() if v)
                elif isinstance(d.get("promql"), str):
                    promql_queries.append(d["promql"])
            elif item.kind == "traces" and svc in item.summary:
                ev_ids.append(eid)
                trace_ids.extend(d.get("trace_ids") or [])
                for op in d.get("operations") or []:
                    trace_errs += int(op.get("errors") or 0)
            elif item.kind == "logs" and svc in item.summary:
                ev_ids.append(eid)
                if d.get("lucene"):
                    log_queries.append(d["lucene"])
                elif d.get("query"):
                    log_queries.append(d["query"])
                for sample in d.get("samples") or []:
                    msg = str(sample.get("msg") or "").lower()
                    if any(k in msg for k in ("flag", "feature", "config", "toggle")):
                        runtime_signal = f"runtime config/flag log signal on {svc}"
                        category = "runtime_config_or_flag"
                        break
            elif item.kind == "exception" and (d.get("signature") or {}).get("service") == svc:
                ev_ids.append(eid)
                log_errs += int((d.get("signature") or {}).get("count") or 1)

        if ctx._onset and ctx._onset.get("onset"):
            onset = ctx._onset["onset"]

        candidates.append(CauseCandidate(
            service=svc,
            category=category,
            onset=onset,
            error_ratio=err_ratio,
            p95_s=p95_s,
            trace_error_count=trace_errs,
            trace_ids=list(dict.fromkeys(trace_ids))[:5],
            log_error_count=log_errs,
            log_queries=list(dict.fromkeys(log_queries))[:3],
            promql_queries=list(dict.fromkeys(promql_queries))[:3],
            runtime_signal=runtime_signal,
            evidence_ids=list(dict.fromkeys(ev_ids)),
        ))

    res = rank_causes(candidates, topo)
    eid = ctx.add_evidence("cause_ranking", "engine", f"{res.verdict}: {res.verdict_reason}",
                           res.model_dump(mode="json"))
    out = CauseRankOut(result=res.model_dump(mode="json"), summary=f"{res.verdict}: {res.verdict_reason}",
                       evidence_ids=[eid])
    ctx.results["rank_root_causes"] = out
    return out


AGENT_TOOLS = [
    "get_service_metrics", "search_logs", "retrieve_distributed_traces", "get_service_dependencies",
    "get_recent_deployments", "get_commit_history", "get_commit_diff", "rank_suspect_commits",
    "rank_root_causes", "retrieve_runbooks", "estimate_user_impact", "generate_incident_brief",
    "publish_slack_notification",
]
