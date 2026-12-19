"""Prometheus Alertmanager webhook ingestion: normalization, deduplication, lifecycle."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from irp.models import Alert, Incident, IncidentEvent, utcnow
from irp.topology import Topology

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2, "page": 3}
OPEN_STATUSES = ("open", "investigating", "investigated", "mitigated")
# Allowed manual lifecycle transitions.
TRANSITIONS = {
    "open": {"investigating", "investigated", "mitigated", "resolved"},
    "investigating": {"investigated", "mitigated", "resolved"},
    "investigated": {"investigating", "mitigated", "resolved"},
    "mitigated": {"resolved", "investigating"},
    "resolved": set(),
}


class AMAlert(BaseModel):
    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime
    endsAt: datetime | None = None
    fingerprint: str | None = None
    generatorURL: str | None = None


class AMPayload(BaseModel):
    version: str = "4"
    status: str
    receiver: str = ""
    alerts: list[AMAlert]
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)


class NormalizedAlert(BaseModel):
    fingerprint: str
    alertname: str
    service: str
    severity: str
    metric: str
    status: str
    value: float | None
    threshold: float | None
    starts_at: datetime
    ends_at: datetime | None
    summary: str
    labels: dict[str, str]
    annotations: dict[str, str]


def _float(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def normalize(alert: AMAlert) -> NormalizedAlert:
    labels = alert.labels
    fingerprint = alert.fingerprint or hashlib.sha256(
        json.dumps(sorted(labels.items())).encode()
    ).hexdigest()[:16]
    ends_at = alert.endsAt
    if ends_at is not None and ends_at.year < 1970:
        ends_at = None
    starts_at = alert.startsAt if alert.startsAt.tzinfo else alert.startsAt.replace(tzinfo=timezone.utc)
    return NormalizedAlert(
        fingerprint=fingerprint,
        alertname=labels.get("alertname", "unknown"),
        service=labels.get("service") or labels.get("job") or "unknown",
        severity=labels.get("severity", "warning"),
        metric=labels.get("metric", labels.get("alertname", "unknown")),
        status=alert.status,
        value=_float(alert.annotations.get("value")),
        threshold=_float(alert.annotations.get("threshold")),
        starts_at=starts_at,
        ends_at=ends_at,
        summary=alert.annotations.get("summary", labels.get("alertname", "")),
        labels=labels,
        annotations=alert.annotations,
    )


def new_incident_id(now: datetime) -> str:
    return f"INC-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def add_event(session: Session, incident: Incident, kind: str, message: str, data: dict | None = None,
              ts: datetime | None = None) -> None:
    session.add(IncidentEvent(incident_id=incident.id, kind=kind, message=message, data=data or {},
                              ts=ts or utcnow()))


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def choose_primary(alerts: list[Alert] | list[NormalizedAlert], topo: Topology) -> tuple[str, str]:
    """Most downstream firing service wins; error alerts beat latency on ties."""
    def key(a):
        return (topo.depth(a.service), 1 if a.metric == "error_rate" else 0, SEVERITY_ORDER.get(a.severity, 0))
    best = max(alerts, key=key)
    return best.service, best.metric


def process_payload(
    session: Session,
    payload: AMPayload,
    topo: Topology,
    correlation_window_s: int = 600,
    baseline_lookup=None,
) -> list[dict]:
    """Apply an Alertmanager payload. Returns per-alert actions; new incidents have action 'created'."""
    actions = []
    for raw in payload.alerts:
        na = normalize(raw)
        existing = session.scalars(
            select(Alert)
            .join(Incident)
            .where(Alert.fingerprint == na.fingerprint, Incident.status.in_(OPEN_STATUSES))
            .order_by(Alert.id.desc())
        ).first()

        if na.status == "resolved":
            if existing is None:
                actions.append({"fingerprint": na.fingerprint, "action": "ignored_resolved"})
                continue
            existing.status = "resolved"
            existing.ends_at = na.ends_at or utcnow()
            incident = existing.incident
            add_event(session, incident, "alert_resolved", f"{na.alertname} resolved for {na.service}",
                      {"fingerprint": na.fingerprint}, ts=existing.ends_at)
            session.flush()
            act = {"fingerprint": na.fingerprint, "incident_id": incident.id, "action": "alert_resolved"}
            if all(a.status == "resolved" for a in incident.alerts):
                incident.status = "resolved"
                incident.resolved_at = max(_aware(a.ends_at) for a in incident.alerts if a.ends_at)
                add_event(session, incident, "resolved", "all alerts resolved; incident auto-resolved",
                          ts=incident.resolved_at)
                act["action"] = "incident_resolved"
            actions.append(act)
            continue

        if existing is not None:
            existing.received_count += 1
            existing.last_received_at = utcnow()
            if na.value is not None:
                existing.value = na.value
                if existing.incident.triggering_metric == na.metric and existing.incident.service == na.service:
                    existing.incident.current_value = na.value
            actions.append({"fingerprint": na.fingerprint, "incident_id": existing.incident_id,
                            "action": "deduplicated"})
            continue

        baseline = baseline_lookup(na) if baseline_lookup else None
        window_start = na.starts_at - timedelta(seconds=correlation_window_s)
        incident = session.scalars(
            select(Incident)
            .where(Incident.status.in_(OPEN_STATUSES), Incident.started_at >= window_start)
            .order_by(Incident.started_at.desc())
        ).first()
        alert = Alert(
            fingerprint=na.fingerprint, alertname=na.alertname, service=na.service, severity=na.severity,
            metric=na.metric, status="firing", value=na.value, baseline_value=baseline,
            starts_at=na.starts_at, labels=na.labels, annotations=na.annotations,
        )
        if incident is None:
            incident = Incident(
                id=new_incident_id(na.starts_at),
                title=na.summary,
                service=na.service,
                severity=na.severity,
                status="open",
                triggering_metric=na.metric,
                current_value=na.value,
                baseline_value=baseline,
                threshold=na.threshold,
                started_at=na.starts_at,
                affected_services=[na.service],
            )
            session.add(incident)
            session.flush()
            alert.incident = incident
            session.add(alert)
            add_event(session, incident, "alert_fired", f"{na.alertname} fired for {na.service}: {na.summary}",
                      {"fingerprint": na.fingerprint, "value": na.value}, ts=na.starts_at)
            add_event(session, incident, "created", f"incident {incident.id} opened")
            actions.append({"fingerprint": na.fingerprint, "incident_id": incident.id, "action": "created"})
        else:
            alert.incident = incident
            session.add(alert)
            session.flush()
            if na.service not in incident.affected_services:
                incident.affected_services = [*incident.affected_services, na.service]
            if SEVERITY_ORDER.get(na.severity, 0) > SEVERITY_ORDER.get(incident.severity, 0):
                incident.severity = na.severity
            if _aware(na.starts_at) < _aware(incident.started_at):
                incident.started_at = na.starts_at
            firing = [a for a in incident.alerts if a.status == "firing"]
            primary, metric = choose_primary(firing, topo)
            if (primary, metric) != (incident.service, incident.triggering_metric):
                src = next(a for a in firing if a.service == primary and a.metric == metric)
                incident.service, incident.triggering_metric = primary, metric
                incident.current_value, incident.baseline_value = src.value, src.baseline_value
                incident.threshold = _float(src.annotations.get("threshold"))
                incident.title = src.annotations.get("summary", incident.title)
            add_event(session, incident, "alert_correlated",
                      f"{na.alertname} for {na.service} correlated into {incident.id}",
                      {"fingerprint": na.fingerprint, "value": na.value}, ts=na.starts_at)
            actions.append({"fingerprint": na.fingerprint, "incident_id": incident.id, "action": "attached"})
        session.flush()
    return actions


def transition(session: Session, incident: Incident, new_status: str, actor: str = "system") -> None:
    if new_status == incident.status:
        return
    if new_status not in TRANSITIONS.get(incident.status, set()):
        raise ValueError(f"cannot move incident from {incident.status} to {new_status}")
    old = incident.status
    incident.status = new_status
    if new_status == "resolved":
        incident.resolved_at = utcnow()
    add_event(session, incident, "status", f"status {old} -> {new_status} by {actor}")
