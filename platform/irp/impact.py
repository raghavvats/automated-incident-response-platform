"""User impact estimation. Every value is explicitly tagged as measured or estimated."""

from __future__ import annotations

from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field

from irp.agent.context import ToolContext
from irp.analysis import ERR_RATIO, P95
from irp.telemetry.clients import TelemetryUnavailable

SLOW_THRESHOLD_MS = 750


class ImpactMetric(BaseModel):
    name: str
    value: float | int | str | list | None
    unit: str = ""
    kind: Literal["measured", "estimated", "unavailable"]
    method: str


class ImpactOut(BaseModel):
    window_start: str
    window_end: str
    metrics: list[ImpactMetric]
    summary: str = ""
    evidence_ids: list[str] = Field(default_factory=list)

    def get(self, name: str):
        return next((m for m in self.metrics if m.name == name), None)


def estimate_impact(ctx: ToolContext, edge: str) -> ImpactOut:
    onset_info = ctx.onset()
    start = onset_info["onset"]
    resolved = ctx.incident.resolved_at
    end = resolved if resolved and resolved < ctx.now else ctx.now
    w = max(15, int((end - start).total_seconds()))
    loki, prom = ctx.backends.loki, ctx.backends.prom
    latency = ctx.incident.failure_mode == "latency"
    bad = f"status >= 500 or duration_ms > {SLOW_THRESHOLD_MS}" if latency else "status >= 500"
    # __error__="" drops lines whose status is not a number (non-request log lines)
    sel = f'{{service="{edge}"}} | json | {bad} | __error__=""'
    sel_all = f'{{service="{edge}"}} | json | status > 0 | __error__=""'
    users_sel = f'{sel} | user_id != ""'
    users_all_sel = f'{sel_all} | user_id != ""'
    metrics: list[ImpactMetric] = []

    def loki_scalar(q: str):
        if loki is None:
            return None
        try:
            rows = loki.query_metric(q, end)
        except TelemetryUnavailable as exc:
            ctx.note_gap(f"log metrics unavailable: {exc}")
            return None
        return rows[0][1] if rows else 0.0

    def prom_scalar(q: str, at=None):
        if prom is None:
            return None
        try:
            return prom.scalar(q, at or end)
        except TelemetryUnavailable as exc:
            ctx.note_gap(f"metrics unavailable: {exc}")
            return None

    label = "failed or slow" if latency else "failed"
    failed = loki_scalar(f"sum(count_over_time({sel} [{w}s]))")
    total = loki_scalar(f"sum(count_over_time({sel_all} [{w}s]))")
    if failed is not None:
        metrics.append(ImpactMetric(name="failed_requests", value=int(failed), unit="requests", kind="measured",
                                    method=f"count of {edge} request logs that were {label} since onset"))
    else:
        est = prom_scalar(f'sum(increase(http_requests_total{{service="{edge}",status=~"5.."}}[{w}s]))')
        metrics.append(ImpactMetric(
            name="failed_requests", value=round(est) if est is not None else None, unit="requests",
            kind="estimated" if est is not None else "unavailable",
            method="Prometheus counter increase (extrapolated at window edges)"))
    if total is not None:
        metrics.append(ImpactMetric(name="total_requests", value=int(total), unit="requests", kind="measured",
                                    method=f"count of {edge} request logs since onset"))

    users = loki_scalar(f"count(sum by (user_id) (count_over_time({users_sel} [{w}s])))")
    active = loki_scalar(f"count(sum by (user_id) (count_over_time({users_all_sel} [{w}s])))")
    metrics.append(ImpactMetric(
        name="unique_users_affected", value=int(users) if users is not None else None, unit="users",
        kind="measured" if users is not None else "unavailable",
        method=f"distinct user_id values on {label} {edge} requests"))
    if active is not None:
        metrics.append(ImpactMetric(name="active_users", value=int(active), unit="users", kind="measured",
                                    method=f"distinct user_id values on all {edge} requests in the window"))

    svc = ctx.incident.service
    cur = prom_scalar(ERR_RATIO.format(svc=edge, w=f"{min(w, 120)}s"))
    base = prom_scalar(ERR_RATIO.format(svc=edge, w="5m"), start - timedelta(seconds=30))
    metrics.append(ImpactMetric(name="edge_error_rate", value=round(cur, 4) if cur is not None else None,
                                unit="ratio", kind="measured" if cur is not None else "unavailable",
                                method=f"{edge} 5xx ratio over the latest {min(w, 120)}s (Prometheus)"))
    metrics.append(ImpactMetric(name="edge_error_rate_baseline", value=round(base, 4) if base is not None else None,
                                unit="ratio", kind="measured" if base is not None else "unavailable",
                                method="5xx ratio over the 5 min before onset"))
    if latency:
        p95 = prom_scalar(P95.format(svc=edge, w=f"{min(w, 120)}s"))
        p95b = prom_scalar(P95.format(svc=edge, w="5m"), start - timedelta(seconds=30))
        metrics.append(ImpactMetric(name="edge_p95_latency_s", value=round(p95, 3) if p95 is not None else None,
                                    unit="s", kind="estimated" if p95 is not None else "unavailable",
                                    method="histogram_quantile over bucketed latencies (interpolated)"))
        metrics.append(ImpactMetric(name="edge_p95_latency_baseline_s",
                                    value=round(p95b, 3) if p95b is not None else None, unit="s",
                                    kind="estimated" if p95b is not None else "unavailable",
                                    method="histogram_quantile over the 5 min before onset"))

    endpoints = []
    if loki is not None:
        try:
            rows = loki.query_metric(f"sum by (endpoint) (count_over_time({sel} [{w}s]))", end)
            endpoints = sorted(((r[0].get("endpoint", "?"), int(r[1])) for r in rows), key=lambda t: -t[1])
        except TelemetryUnavailable:
            pass
    metrics.append(ImpactMetric(name="affected_endpoints", value=[f"{e} ({n})" for e, n in endpoints],
                                kind="measured" if loki is not None else "unavailable",
                                method=f"{edge} endpoints with {label} requests"))

    duration_s = (end - start).total_seconds()
    metrics.append(ImpactMetric(
        name="duration", value=round(duration_s), unit="s", kind="estimated",
        method=("from detected onset to resolution" if resolved else "from detected onset to now (ongoing; lower bound)")
        + f"; onset is estimated ({onset_info['method']})"))

    propagated = []
    for s in ctx.backends.target.services:
        e = prom_scalar(ERR_RATIO.format(svc=s, w=f"{min(w, 120)}s"))
        p = prom_scalar(P95.format(svc=s, w=f"{min(w, 120)}s"))
        if (e is not None and e > 0.05) or (p is not None and p > 0.75):
            propagated.append(s)
    alerting = sorted({a.service for a in ctx.incident.alerts})
    metrics.append(ImpactMetric(name="services_degraded", value=propagated or alerting, kind="measured",
                                method="services with 5xx ratio > 5% or p95 > 750ms during the incident"))
    metrics.append(ImpactMetric(name="propagation_path", value=_path(ctx, svc, propagated or alerting),
                                kind="estimated", method="dependency graph walk from the failing service to the edge"))

    if failed is not None and duration_s > 0:
        metrics.append(ImpactMetric(name="projected_failed_requests_per_hour",
                                    value=round(failed / duration_s * 3600), unit="requests/h", kind="estimated",
                                    method="linear extrapolation of the observed failure rate"))

    m = {x.name: x for x in metrics}

    def pct(v):
        return f"{v:.1%}" if isinstance(v, (int, float)) else "n/a"

    summary = (
        f"{m['failed_requests'].value} {label} requests, {m['unique_users_affected'].value} users affected, "
        f"edge error rate {pct(m['edge_error_rate'].value)} vs baseline {pct(m['edge_error_rate_baseline'].value)}, "
        f"~{round(duration_s)}s so far"
    )
    eid = ctx.add_evidence("impact", "loki+prometheus", summary, {"metrics": [x.model_dump() for x in metrics]})
    return ImpactOut(window_start=start.isoformat(), window_end=end.isoformat(), metrics=metrics,
                     summary=summary, evidence_ids=[eid])


def _path(ctx: ToolContext, origin: str, degraded: list[str]) -> list[str]:
    topo = ctx.backends.static_topology
    path = [origin]
    node = origin
    seen = {origin}
    while True:
        callers = [c for c in topo.callers(node) if c not in seen]
        if not callers:
            break
        node = next((c for c in callers if c in degraded), callers[0])
        seen.add(node)
        path.append(node)
    return path
