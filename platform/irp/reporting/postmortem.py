"""Structured postmortem generated after an incident is resolved."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from irp.models import Incident, Recommendation, Report
from irp.reporting.brief import _fmt_val

CONTRIBUTING = {
    "code_change": [
        "The faulty change reached production without a check that exercises the failing code path "
        "(e.g. requests without the optional field).",
        "The release was rolled out to all traffic at once (no canary / progressive delivery).",
    ],
    "configuration_change": [
        "Configuration values are not schema-validated before deployment.",
        "The service loads configuration lazily, so the bad value only failed at request time.",
    ],
    "database": [
        "No alerting on database statement latency; detection relied on user-facing latency.",
        "Database changes outside the application release process are not tracked as deployments.",
    ],
    "downstream_dependency": [
        "Callers use a fixed timeout with no retry budget or circuit breaker for the dependency.",
        "Dependency latency is not part of the caller's SLO dashboards.",
    ],
    "unknown": ["Available telemetry was insufficient to isolate a single cause."],
}
FOLLOW_UPS = {
    "code_change": [
        "Add a regression test covering the failing request shape.",
        "Introduce canary deployments with automatic error-rate comparison.",
    ],
    "configuration_change": [
        "Validate configuration files in CI (types and ranges) before deploy.",
        "Fail fast on invalid configuration at startup instead of at request time.",
    ],
    "database": [
        "Add alerts on database query latency and lock waits.",
        "Record database schema/trigger changes as deployments so they are visible to investigation.",
    ],
    "downstream_dependency": [
        "Add a circuit breaker and graceful degradation for the dependency.",
        "Alert on dependency latency before callers exhaust their timeouts.",
    ],
    "unknown": ["Improve instrumentation around the failing path and re-run the investigation."],
}


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def build_postmortem(session: Session, incident: Incident, narrative: dict | None = None) -> dict:
    brief = session.scalars(
        select(Report).where(Report.incident_id == incident.id, Report.kind == "brief").order_by(Report.id.desc())
    ).first()
    b = brief.data if brief else {}
    hyps = b.get("hypotheses", [])
    top = hyps[0] if hyps else None
    confirmed = incident.confirmed_root_cause
    category = (top or {}).get("category", "unknown")
    if incident.confirmed_commit:
        same_commit = top and (top.get("commit") or "").startswith(incident.confirmed_commit[:8])
        if not (same_commit and category in ("code_change", "configuration_change")):
            category = "code_change"
    category = category if category in CONTRIBUTING else "unknown"

    timeline = [{"ts": t["ts"], "text": f"{t['kind']}: {t['text']}"} for t in b.get("timeline", [])]
    for ev in incident.events:
        timeline.append({"ts": _iso(ev.ts), "text": f"{ev.kind}: {ev.message}"})
    if brief:
        timeline.append({"ts": _iso(brief.created_at), "text": "incident brief generated"})
    timeline.sort(key=lambda t: t["ts"] or "")

    onset = next((t["ts"] for t in b.get("timeline", []) if t["kind"] == "onset"), None)
    detect_s = None
    if onset:
        detect_s = round((_aware(incident.started_at) - datetime.fromisoformat(onset)).total_seconds())
    brief_s = round((_aware(brief.created_at) - _aware(incident.started_at)).total_seconds()) if brief else None

    recs = session.scalars(select(Recommendation).where(Recommendation.incident_id == incident.id)).all()
    actions = [{"action": a, "owner": "service team", "source": "standard follow-up"}
               for a in FOLLOW_UPS[category]]
    for r in recs:
        if r.status == "approved":
            actions.append({"action": f"(approved remediation) {r.action}", "owner": r.decided_by or "on-call",
                            "source": "incident recommendation"})

    return {
        "incident_id": incident.id,
        "title": incident.title,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": incident.status,
        "summary": (narrative or {}).get("summary") or (
            f"{incident.severity} incident affecting {', '.join(incident.affected_services)} "
            f"from {_iso(incident.started_at)} to {_iso(incident.resolved_at) or 'unresolved'}."),
        "root_cause": {
            "confirmed": bool(confirmed),
            "statement": confirmed or (f"Not yet confirmed by a human. Leading automated hypothesis: "
                                       f"{top['statement']} ({top['support']} support)" if top else "unknown"),
            "commit": incident.confirmed_commit,
            "category": category,
        },
        "impact": b.get("impact", []),
        "timeline": timeline,
        "contributing_factors": CONTRIBUTING[category],
        "detection": {
            "seconds_from_onset_to_alert": detect_s,
            "seconds_from_alert_to_brief": brief_s,
            "note": "onset is estimated from metrics",
        },
        "follow_up_actions": actions,
        "hypotheses_considered": hyps,
        "suspect_commits": [{k: c[k] for k in ("short_sha", "title", "score")} for c in b.get("suspect_commits", [])],
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def render_postmortem(p: dict) -> str:
    rc = p["root_cause"]
    L = [f"# Postmortem: {p['incident_id']}", "", f"**{p['title']}**", "", "## Summary", "", p["summary"], "",
         "## Root cause", "",
         f"{'Confirmed' if rc['confirmed'] else 'Unconfirmed'} ({rc['category']}): {rc['statement']}"]
    if rc["commit"]:
        L.append(f"\nResponsible commit: `{rc['commit']}`")
    L += ["", "## Impact", "", "| Metric | Value | Kind |", "|---|---|---|"]
    for m in p["impact"]:
        L.append(f"| {m['name']} | {_fmt_val(m['value'], m['unit'])} | {m['kind']} |")
    L += ["", "## Timeline (UTC)", ""]
    L += [f"- `{(t['ts'] or '')[11:19]}` {t['text']}" for t in p["timeline"]]
    L += ["", "## Contributing factors", ""] + [f"- {c}" for c in p["contributing_factors"]]
    d = p["detection"]
    L += ["", "## Detection and response", "",
          f"- Onset to alert: {d['seconds_from_onset_to_alert']}s ({d['note']})",
          f"- Alert to automated brief: {d['seconds_from_alert_to_brief']}s", "",
          "## Follow-up actions", "", "| Action | Owner | Source |", "|---|---|---|"]
    L += [f"| {a['action']} | {a['owner']} | {a['source']} |" for a in p["follow_up_actions"]]
    if p["suspect_commits"]:
        L += ["", "## Suspect commits considered", ""]
        L += [f"- `{c['short_sha']}` {c['title']} (score {c['score']:.2f})" for c in p["suspect_commits"]]
    return "\n".join(L) + "\n"


def generate_postmortem(session: Session, incident: Incident, narrative: dict | None = None) -> Report:
    data = build_postmortem(session, incident, narrative)
    report = Report(incident_id=incident.id, kind="postmortem", markdown=render_postmortem(data), data=data)
    session.add(report)
    session.flush()
    return report
