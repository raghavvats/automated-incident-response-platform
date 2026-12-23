"""Batch entry point: run the platform on one ORCA task and write the RCA report.

    python -m irp.orca.driver --instruction instruction.md --report /app/report.md --artifacts DIR

Deliberate differences from the live service:
- No HTTP server, so the setup gate is not used, and Slack is disabled.
- The investigation clock is the task's current time. Telemetry after it is never read.
- Incidents come from metric anomalies present at that clock, using the same detector as live
  alerts, not from a webhook. If no service is anomalous, no incident occurred and the report is
  written empty, as ORCA requires.
- Git is not used. ORCA faults are feature-flag toggles, not code deploys, so there are no commits.

The investigation itself is the unchanged platform algorithm (`run_investigation`).
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from irp import db
from irp.agent.context import Backends
from irp.agent.investigator import run_investigation
from irp.agent.llm import OpenAIChat
from irp.analysis import detect_onset
from irp.config import Settings
from irp.ingest.alertmanager import AMAlert, AMPayload, process_payload
from irp.models import Evidence, Incident, Investigation
from irp.orca.report import render_report
from irp.orca.task import TaskSpec, parse_instruction
from irp.ranking.engine import load_config
from irp.runbooks.embedder import OpenAIEmbedder
from irp.runbooks.store import index_runbooks
from irp.target import TargetProfile
from irp.telemetry.clients import JaegerClient, PrometheusClient, LokiClient

log = logging.getLogger("irp.orca")

DEFAULT_PROFILE = Path(__file__).resolve().parents[3] / "targets" / "orca-astronomy-shop.yaml"
# Same alert vocabulary as the live Alertmanager rules, so the platform's metric handling applies.
ALERT_FOR_MODE = {
    "error": {"metric": "error_rate", "alertname": "HighErrorRate", "severity": "critical"},
    "latency": {"metric": "latency_p95", "alertname": "HighLatencyP95", "severity": "warning"},
}


@dataclass
class Anomaly:
    service: str
    mode: str  # "error" or "latency"
    onset: datetime
    baseline: float
    threshold: float
    value: float


class DisabledSlack:
    """Stands in for Slack in batch runs. The platform records the failed delivery and carries on."""

    def chat_postMessage(self, **kwargs):  # noqa: N802 - matches slack_sdk's method name
        raise RuntimeError("Slack delivery is disabled in ORCA batch mode")


def detect_anomalies(prom, services: list[str], clock: datetime) -> list[Anomaly]:
    """Services whose error ratio or p95 latency is anomalous at the clock.

    The clock is passed as both the alert start and the telemetry cap, so no sample after the
    clock is read. Telemetry failures propagate: they must not be mistaken for "no incident".
    """
    found: list[Anomaly] = []
    for svc in services:
        for mode in ("error", "latency"):
            res = detect_onset(prom, svc, mode, clock, until=clock)
            if res["onset"] is None:
                continue
            series = res["series"]
            found.append(Anomaly(svc, mode, res["onset"], res["baseline"] or 0.0, res["threshold"] or 0.0,
                                 series[-1][1] if series else 0.0))
    return found


def build_payload(anomalies: list[Anomaly], clock: datetime) -> AMPayload:
    """Shape the detections like Alertmanager firing alerts, so the production ingest path applies."""
    alerts = []
    for a in anomalies:
        spec = ALERT_FOR_MODE[a.mode]
        alerts.append(AMAlert(
            status="firing",
            labels={"alertname": spec["alertname"], "service": a.service, "severity": spec["severity"],
                    "metric": spec["metric"]},
            annotations={"summary": f"{a.service} {spec['metric']} anomaly at report time",
                         "value": str(a.value), "threshold": str(a.threshold)},
            startsAt=clock,
            fingerprint=f"orca-{a.service}-{spec['metric']}",
        ))
    return AMPayload(status="firing", alerts=alerts)


def build_backends(settings: Settings) -> Backends:
    target = TargetProfile.load(settings.target_profile_path)
    return Backends(
        settings=settings,
        target=target,
        prom=PrometheusClient(settings.prometheus_url),
        loki=LokiClient(settings.loki_url) if settings.loki_url else None,  # ORCA logs live in OpenSearch
        jaeger=JaegerClient(settings.jaeger_url),
        git=None,
        ranking_cfg=load_config(settings.ranking_config, target.ranking_overrides()),
        embedder=OpenAIEmbedder(settings.openai_api_key, settings.embedding_model),
        chat_factory=lambda: OpenAIChat(settings.openai_api_key, settings.openai_model),
        slack=DisabledSlack(),
        session_factory=db.session_scope,
    )


def load_settings() -> Settings:
    settings = Settings()
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is required: the investigation and report use the model")
    if not settings.target_profile:
        settings.target_profile = str(DEFAULT_PROFILE)
    settings.slack_channel = ""
    return settings


def _evidence_sort_key(eid: str) -> int:
    digits = eid.lstrip("E")
    return int(digits) if digits.isdigit() else 0


def run_task(spec: TaskSpec, backends: Backends, report_path: Path, artifacts_dir: Path) -> dict:
    clock = spec.current_time
    anomalies = detect_anomalies(backends.prom, backends.target.services, clock)
    summary: dict = {
        "clock_utc": clock.isoformat(),
        "reported_at_utc": spec.reported_time.isoformat(),
        "issue": spec.issue,
        "anomalies": [{**asdict(a), "onset": a.onset.isoformat()} for a in anomalies],
    }

    if not anomalies:
        report_path.write_text("")
        summary.update(status="no_incident", report="empty")
        _write_artifacts(artifacts_dir, summary)
        log.info("no anomaly at %s; wrote an empty report", clock.isoformat())
        return summary

    with db.session_scope() as s:
        actions = process_payload(s, build_payload(anomalies, clock), backends.static_topology)
    incident_id = next(a["incident_id"] for a in actions if a.get("incident_id"))
    summary["incident_id"] = incident_id

    with db.session_scope() as s:
        index_runbooks(s, backends.settings.runbooks_path, backends.embedder)
    inv_id = run_investigation(incident_id, backends, now=clock)
    summary["investigation_id"] = inv_id

    with db.session_scope() as s:
        inv = s.get(Investigation, inv_id)
        if inv.status != "completed":
            raise RuntimeError(f"investigation {inv.status}: {inv.error}")
        incident = s.get(Incident, incident_id)
        ev_rows = s.scalars(select(Evidence).where(Evidence.investigation_id == inv_id)).all()
        result = dict(inv.result or {})
        evidence = [{"id": e.id.split("-", 1)[1], "kind": e.kind, "source": e.source, "summary": e.summary}
                    for e in sorted(ev_rows, key=lambda e: _evidence_sort_key(e.id.split("-", 1)[1]))]
        primary = {"service": incident.service, "triggering_metric": incident.triggering_metric,
                   "affected_services": incident.affected_services}

    context = {
        "task": {"current_time_utc": clock.isoformat(), "reported_at_utc": spec.reported_time.isoformat(),
                 "issue": spec.issue},
        "primary_service": primary,
        "anomalies": summary["anomalies"],
        "onset_utc": result.get("onset"),
        "hypotheses": [{k: h.get(k) for k in ("statement", "category", "support", "evidence_ids", "source")}
                       for h in result.get("hypotheses", [])[:8]],
        "ranking_verdict": (result.get("ranking") or {}).get("verdict"),
        "impact": result.get("impact"),
        "evidence": evidence,
        "gaps": result.get("gaps", []),
    }
    chat = backends.chat_factory()
    markdown, missing = render_report(chat, context)
    report_path.write_text(markdown)
    summary.update(
        status="incident", report="written", missing_sections=missing,
        investigation={k: result.get(k) for k in ("onset", "llm_calls", "gaps")},
        model_usage={"prompt_tokens": chat.usage.prompt_tokens, "completion_tokens": chat.usage.completion_tokens,
                     "calls": chat.usage.calls},
    )
    if missing:
        log.warning("report is missing sections: %s", ", ".join(missing))
    _write_artifacts(artifacts_dir, summary)
    return summary


def _write_artifacts(artifacts_dir: Path, summary: dict) -> None:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    (artifacts_dir / "irp-run.json").write_text(json.dumps(summary, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the incident platform on one ORCA task.")
    parser.add_argument("--instruction", required=True, type=Path)
    parser.add_argument("--report", type=Path, default=Path("/app/report.md"))
    parser.add_argument("--artifacts", type=Path, default=Path("/logs/agent/irp"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        settings = load_settings()
        spec = parse_instruction(args.instruction.read_text())
        db.init_engine(settings.database_url)
        db.create_all()
        backends = build_backends(settings)
        summary = run_task(spec, backends, args.report, args.artifacts)
    except Exception as exc:  # noqa: BLE001 - every failure is recorded; the report is not faked
        log.exception("ORCA run failed")
        _write_artifacts(args.artifacts, {"status": "error", "error": f"{type(exc).__name__}: {exc}"})
        return 1
    log.info("ORCA run finished: %s", summary["status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
