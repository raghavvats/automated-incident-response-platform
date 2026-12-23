"""Batch entry point: run the platform on one ORCA task and write the RCA report.

    python -m irp.orca.driver --instruction instruction.md --report /app/report.md --artifacts DIR

Deliberate differences from the live service:
- No HTTP server, so the setup gate is not used, and Slack is disabled.
- The investigation clock is the task's current time. Telemetry after it is never read.
- Telemetry can be discovered via Grafana (`GRAFANA_URL`) or direct URLs (Prometheus, OpenSearch,
  Jaeger), with automatic metric-schema discovery (standard HTTP or OTel spanmetrics) and a
  multi-hour onset lookback (`ORCA_LOOKBACK_S`, default 24h).
- Incidents come from metric anomalies present at the clock, using the same detector as live
  alerts. If no service is anomalous, no incident occurred and `/app/report.md` is written empty.
- On an unhandled crash, the report is removed (or marked with an ERROR sentinel if `/app` is
  read-only) so a crash is never scored as "no incident".
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from irp import db
from irp.agent.context import Backends
from irp.agent.investigator import run_investigation
from irp.agent.llm import OpenAIChat
from irp.analysis import MetricSchema, detect_onset, discover_metric_schema
from irp.config import Settings
from irp.ingest.alertmanager import AMAlert, AMPayload, process_payload
from irp.models import Evidence, Incident, Investigation
from irp.orca.report import render_report
from irp.orca.task import TaskSpec, parse_instruction
from irp.ranking.engine import load_config
from irp.runbooks.embedder import OpenAIEmbedder
from irp.runbooks.store import index_runbooks
from irp.target import TargetProfile
from irp.telemetry.clients import JaegerClient, LokiClient, PrometheusClient, TelemetryUnavailable
from irp.telemetry.grafana import GrafanaClient, OpenSearchLogClient

log = logging.getLogger("irp.orca")

DEFAULT_PROFILE = Path(__file__).resolve().parents[3] / "targets" / "orca-astronomy-shop.yaml"
DEFAULT_LOOKBACK_S = 24 * 3600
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
    promql: str = ""


class DisabledSlack:
    """Stands in for Slack in batch runs. The platform records the failed delivery and carries on."""

    def chat_postMessage(self, **kwargs):  # noqa: N802 - matches slack_sdk's method name
        raise RuntimeError("Slack delivery is disabled in ORCA batch mode")


def detect_anomalies(
    prom,
    services: list[str],
    clock: datetime,
    lookback_s: int = DEFAULT_LOOKBACK_S,
    schema: MetricSchema | None = None,
) -> list[Anomaly]:
    """Services whose error ratio or p95 latency is anomalous at the clock.

    The clock is passed as both the alert start and the telemetry cap, so no sample after the
    clock is read. Telemetry failures propagate: they must not be mistaken for "no incident".
    """
    active = schema or discover_metric_schema(prom)
    found: list[Anomaly] = []
    for svc in services:
        for mode in ("error", "latency"):
            res = detect_onset(prom, svc, mode, clock, lookback_s=lookback_s, until=clock, schema=active)
            if res["onset"] is None:
                continue
            series = res["series"]
            found.append(Anomaly(
                svc, mode, res["onset"], res["baseline"] or 0.0, res["threshold"] or 0.0,
                series[-1][1] if series else 0.0, res.get("promql", ""),
            ))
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
    prom = None
    logs = None
    jaeger = None

    grafana_url = os.getenv("GRAFANA_URL", "").strip()
    if grafana_url:
        g = GrafanaClient(
            grafana_url,
            user=os.getenv("GRAFANA_USER", "admin"),
            password=os.getenv("GRAFANA_PASSWORD", "admin"),
        )
        try:
            prom = g.prometheus_client()
            logs = g.opensearch_client()
            jaeger = g.jaeger_client()
        except TelemetryUnavailable as exc:
            log.warning("Grafana datasource discovery failed (%s); falling back to direct URLs", exc)

    if prom is None:
        prom = PrometheusClient(settings.prometheus_url)
    if logs is None:
        opensearch_url = os.getenv("OPENSEARCH_URL", "").strip()
        if opensearch_url:
            logs = OpenSearchLogClient(opensearch_url)
        elif settings.loki_url:
            logs = LokiClient(settings.loki_url)
    if jaeger is None:
        jaeger = JaegerClient(settings.jaeger_url)

    return Backends(
        settings=settings,
        target=target,
        prom=prom,
        loki=logs,
        jaeger=jaeger,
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


def _extract_citations(ev_rows: list[Evidence]) -> dict:
    promql: list[str] = []
    lucene: list[str] = []
    trace_ids: list[str] = []
    for e in ev_rows:
        d = e.data or {}
        if isinstance(d.get("promql"), dict):
            promql.extend(v for v in d["promql"].values() if v)
        elif isinstance(d.get("promql"), str) and d["promql"]:
            promql.append(d["promql"])
        if isinstance(d.get("lucene"), str) and d["lucene"]:
            lucene.append(d["lucene"])
        for tid in d.get("trace_ids") or []:
            if tid:
                trace_ids.append(str(tid))
    return {
        "promql": list(dict.fromkeys(promql))[:10],
        "lucene": list(dict.fromkeys(lucene))[:10],
        "trace_ids": list(dict.fromkeys(trace_ids))[:10],
    }


def _fail_loud_report(report_path: Path, error: str) -> None:
    """Ensure a crashed run never leaves an empty report that scores as 'no incident'."""
    try:
        if report_path.exists():
            report_path.unlink()
    except OSError:
        try:
            report_path.write_text(f"ERROR: investigation failed ({error})\n")
        except OSError:
            pass


def run_task(
    spec: TaskSpec,
    backends: Backends,
    report_path: Path,
    artifacts_dir: Path,
    lookback_s: int = DEFAULT_LOOKBACK_S,
) -> dict:
    clock = spec.current_time
    schema = discover_metric_schema(backends.prom)
    anomalies = detect_anomalies(backends.prom, backends.target.services, clock,
                                 lookback_s=lookback_s, schema=schema)
    summary: dict = {
        "clock_utc": clock.isoformat(),
        "reported_at_utc": spec.reported_time.isoformat(),
        "issue": spec.issue,
        "metric_schema": schema.name,
        "lookback_s": lookback_s,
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
    inv_id = run_investigation(incident_id, backends, now=clock, onset_lookback_s=lookback_s)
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
        citations = _extract_citations(ev_rows)
        primary = {"service": incident.service, "triggering_metric": incident.triggering_metric,
                   "affected_services": incident.affected_services}

    context = {
        "task": {"current_time_utc": clock.isoformat(), "reported_at_utc": spec.reported_time.isoformat(),
                 "issue": spec.issue},
        "primary_service": primary,
        "anomalies": summary["anomalies"],
        "onset_utc": result.get("onset"),
        "cause_ranking": result.get("cause_ranking"),
        "hypotheses": [{k: h.get(k) for k in ("statement", "category", "support", "evidence_ids", "source")}
                       for h in result.get("hypotheses", [])[:8]],
        "ranking_verdict": (result.get("ranking") or {}).get("verdict"),
        "impact": result.get("impact"),
        "citations": citations,
        "evidence": evidence,
        "gaps": result.get("gaps", []),
    }
    chat = backends.chat_factory()
    markdown, missing = render_report(chat, context)
    report_path.write_text(markdown)
    summary.update(
        status="incident", report="written", missing_sections=missing,
        citations=citations,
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
    parser.add_argument("--lookback-s", type=int, default=int(os.getenv("ORCA_LOOKBACK_S", str(DEFAULT_LOOKBACK_S))))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        settings = load_settings()
        spec = parse_instruction(args.instruction.read_text())
        db.init_engine(settings.database_url)
        db.create_all()
        backends = build_backends(settings)
        summary = run_task(spec, backends, args.report, args.artifacts, lookback_s=args.lookback_s)
    except Exception as exc:  # noqa: BLE001 - every failure is recorded; the report is not faked
        log.exception("ORCA run failed")
        err = f"{type(exc).__name__}: {exc}"
        _fail_loud_report(args.report, err)
        _write_artifacts(args.artifacts, {"status": "error", "error": err})
        return 1
    log.info("ORCA run finished: %s", summary["status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
