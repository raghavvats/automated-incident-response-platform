"""Shared state for one investigation: backends, evidence store, cached tool results."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel

from irp.config import Settings
from irp.gitrepo import LocalGitRepo
from irp.target import TargetProfile
from irp.telemetry.clients import JaegerClient, LokiClient, PrometheusClient, TelemetryUnavailable
from irp.topology import Topology


class AlertSnapshot(BaseModel):
    alertname: str
    service: str
    metric: str
    severity: str
    status: str
    value: float | None
    starts_at: datetime


class IncidentSnapshot(BaseModel):
    """What the agent is allowed to know about an incident (only what alerting produced)."""

    id: str
    title: str
    service: str
    severity: str
    triggering_metric: str
    current_value: float | None
    baseline_value: float | None
    threshold: float | None
    started_at: datetime
    resolved_at: datetime | None = None
    affected_services: list[str]
    alerts: list[AlertSnapshot]

    @property
    def failure_mode(self) -> str:
        return "latency" if self.triggering_metric.startswith("latency") else "error"


@dataclass
class Backends:
    settings: Settings
    target: TargetProfile
    prom: PrometheusClient | None
    loki: LokiClient | None
    jaeger: JaegerClient | None
    git: LocalGitRepo | None
    ranking_cfg: dict
    embedder: Any
    chat_factory: Callable[[], Any]  # returns a fresh chat model (usage is tracked per investigation)
    slack: Any  # object with chat_postMessage(channel=, text=, blocks=)
    session_factory: Callable  # context manager yielding a Session

    @property
    def static_topology(self) -> Topology:
        return self.target.topology


@dataclass
class EvidenceItem:
    id: str
    kind: str
    source: str
    summary: str
    data: dict


@dataclass
class ToolContext:
    incident: IncidentSnapshot
    backends: Backends
    investigation_id: int | None = None
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    evidence: dict[str, EvidenceItem] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    hypotheses: list[dict] = field(default_factory=list)
    on_evidence: Callable[[EvidenceItem], None] | None = None
    onset_lookback_s: int = 600
    _onset: dict | None = None
    _metric_schema: Any = None

    def metric_schema(self):
        if self._metric_schema is None:
            from irp.analysis import discover_metric_schema

            self._metric_schema = discover_metric_schema(self.backends.prom)
        return self._metric_schema

    def add_evidence(self, kind: str, source: str, summary: str, data: dict | None = None) -> str:
        eid = f"E{len(self.evidence) + 1}"
        item = EvidenceItem(eid, kind, source, summary, data or {})
        self.evidence[eid] = item
        if self.on_evidence:
            self.on_evidence(item)
        return eid

    def note_gap(self, gap: str) -> None:
        if gap not in self.gaps:
            self.gaps.append(gap)

    # --- anomaly onset ---------------------------------------------------------------
    def onset(self) -> dict:
        """Estimated anomaly onset, detected from metrics; falls back to the alert start."""
        if self._onset is not None:
            return self._onset
        from irp.analysis import detect_onset

        inc = self.incident
        candidates = []
        if self.backends.prom is not None:
            targets = [(inc.service, inc.failure_mode)] + [
                (a.service, "latency" if a.metric.startswith("latency") else "error")
                for a in inc.alerts
                if (a.service, a.metric) != (inc.service, inc.triggering_metric)
            ]
            for svc, mode in dict.fromkeys(targets):
                try:
                    res = detect_onset(
                        self.backends.prom,
                        svc,
                        mode,
                        inc.started_at,
                        lookback_s=self.onset_lookback_s,
                        until=self.now,
                        schema=self.metric_schema(),
                    )
                except TelemetryUnavailable as exc:
                    self.note_gap(f"onset detection failed: {exc}")
                    continue
                if res["onset"] is not None:
                    candidates.append((res["onset"], svc, mode, res))
        if candidates:
            onset, svc, mode, res = min(candidates, key=lambda t: t[0])
            eid = self.add_evidence(
                "metric", "prometheus",
                f"{mode} anomaly on {svc} began ~{onset:%H:%M:%S}Z "
                f"(baseline {res['baseline']:.3g}, threshold {res['threshold']:.3g})",
                {"service": svc, "mode": mode, "baseline": res["baseline"], "threshold": res["threshold"],
                 "promql": res.get("promql"), "series_tail": res["series"][-40:]},
            )
            self._onset = {"onset": onset, "method": f"metric threshold scan on {svc} {mode}",
                           "estimated": True, "evidence_id": eid}
        else:
            # Alertmanager startsAt is after the rule's `for:` duration has elapsed.
            onset = inc.started_at - timedelta(seconds=self.backends.target.rule_for_s + 10)
            self.note_gap("could not detect onset from metrics; using alert start minus rule duration")
            self._onset = {"onset": onset, "method": "alert start minus rule 'for' duration",
                           "estimated": True, "evidence_id": None}
        return self._onset

    def window(self, lookback_minutes: float) -> tuple[datetime, datetime]:
        onset = self.onset()["onset"]
        return onset - timedelta(minutes=lookback_minutes), self.now
