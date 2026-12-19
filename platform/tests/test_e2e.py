"""End-to-end: alert -> incident -> scripted investigation -> ranking -> brief -> postmortem.

Uses a real Git repository built from the scenario catalog, SQLite, and in-memory
telemetry fakes. No network or LLM access is required.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from irp.agent.context import Backends
from irp.agent.investigator import run_investigation
from irp.config import Settings
from irp.gitrepo import LocalGitRepo
from irp.ingest.alertmanager import AMPayload, process_payload
from irp.models import Deployment, Incident, Investigation, InvestigationStep, Recommendation, Report
from irp.ranking.engine import load_config
from irp.reporting.postmortem import generate_postmortem
from irp.runbooks.embedder import HashingEmbedder
from irp.runbooks.store import index_runbooks
from irp.topology import Topology
from scenarios.catalog import GATEWAY_CACHE, INVENTORY_CATALOG, ORDERS_LOGGING, PAYMENT_DISCOUNT, PAYMENTS_LIMITS

from tests.conftest import apply_step
from tests.fakes import FakeJaeger, FakeLoki, FakeProm

ROOT = Path(__file__).resolve().parents[2]
TOPO = Topology.from_yaml(ROOT / "platform" / "irp" / "topology.yaml")


def make_backends(session_factory, repo, prom, loki, jaeger) -> Backends:
    settings = Settings()
    settings.llm_mode = "fake"
    settings.demo_repo_path = repo
    return Backends(settings=settings, prom=prom, loki=loki, jaeger=jaeger, git=LocalGitRepo(repo),
                    static_topology=TOPO, ranking_cfg=load_config(), embedder=HashingEmbedder(),
                    session_factory=session_factory)


def record(session_factory, service, sha, at):
    with session_factory() as s:
        s.add(Deployment(service=service, sha=sha, version=sha[:8], deployed_at=at))


def alert(service, metric, at, value):
    return {"status": "firing",
            "labels": {"alertname": "HighErrorRate" if metric == "error_rate" else "HighLatency",
                       "service": service, "severity": "critical" if metric == "error_rate" else "warning",
                       "metric": metric},
            "annotations": {"summary": f"{service} {metric}", "value": str(value), "threshold": "0.05"},
            "startsAt": at.isoformat(), "endsAt": "0001-01-01T00:00:00Z", "fingerprint": f"{service}-{metric}"}


def line_of(repo: Path, path: str, needle: str) -> int:
    return next(i for i, ln in enumerate((repo / path).read_text().splitlines(), 1) if needle in ln)


def test_code_change_incident_end_to_end(session_factory, demo_repo):
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = apply_step(demo_repo, GATEWAY_CACHE)
    d2 = apply_step(demo_repo, PAYMENTS_LIMITS)
    culprit = apply_step(demo_repo, PAYMENT_DISCOUNT)
    d3 = apply_step(demo_repo, INVENTORY_CATALOG)
    record(session_factory, "gateway", d1, fault - timedelta(seconds=60))
    record(session_factory, "payments", d2, fault - timedelta(seconds=30))
    record(session_factory, "payments", culprit, fault - timedelta(seconds=1))
    record(session_factory, "inventory", d3, fault + timedelta(seconds=40))

    prom = FakeProm()
    for svc in ("payments", "orders", "gateway"):
        prom.set(svc, base_err=0.002, fault_at=fault, fault_err=0.6)
    prom.set("inventory")
    loki = FakeLoki()
    ln_strip = line_of(demo_repo, "services/payments/app.py", "code.strip()")
    ln_call = line_of(demo_repo, "services/payments/app.py", "amount = apply_discount(")
    tb = ("Traceback (most recent call last):\n"
          f'  File "/app/payments/app.py", line {ln_call}, in compute_charge\n'
          f'  File "/app/payments/app.py", line {ln_strip}, in apply_discount\n'
          "AttributeError: 'NoneType' object has no attribute 'strip'\n")
    loki.add("payments", {"level": "error", "exception": "AttributeError", "stacktrace": tb,
                          "endpoint": "/charges", "request_id": "r1"}, count=30, ts=fault + timedelta(seconds=5))
    loki.add("orders", {"level": "error", "exception": "DownstreamError", "endpoint": "/orders",
                        "stacktrace": 'File "/app/orders/app.py", line 99, in request_payment\n'
                                      "common.telemetry.DownstreamError: payments returned 500"}, count=30)
    loki.metric_values = {"failed": 412, "total": 700, "users_failed": 55, "users_all": 60}
    backends = make_backends(session_factory, demo_repo, prom, loki, FakeJaeger())
    with session_factory() as s:
        index_runbooks(s, ROOT / "runbooks", backends.embedder)

    alert_at = fault + timedelta(seconds=25)
    with session_factory() as s:
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("gateway", "error_rate", alert_at, 0.55), alert("orders", "error_rate", alert_at, 0.6),
            alert("payments", "error_rate", alert_at, 0.6)]), TOPO)
    incident_id = actions[0]["incident_id"]

    inv_id = run_investigation(incident_id, backends)

    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        ranking = inv.result["ranking"]
        assert ranking["incident_service"] == "payments"
        assert ranking["ranked"][0]["sha"] == culprit
        assert ranking["verdict"] == "code_change_suspected"
        # the deploy after onset must not outrank the culprit and gets no temporal credit
        late = next(c for c in ranking["ranked"] if c["sha"] == d3)
        assert next(f for f in late["features"] if f["name"] == "temporal")["value"] == 0.0
        # same-file distractor gets at most file-level stack credit thanks to git blame
        same_file = next(c for c in ranking["ranked"] if c["sha"] == d2)
        assert next(f for f in same_file["features"] if f["name"] == "stack_trace")["value"] <= 0.4
        top_stack = next(f for f in ranking["ranked"][0]["features"] if f["name"] == "stack_trace")
        assert "git blame" in top_stack["explanation"]
        assert inv.result["baseline_most_recent"][0] == culprit
        assert any(r["runbook_id"] == "payments-5xx" for r in inv.result["runbooks"])

        steps = s.scalars(select(InvestigationStep).where(InvestigationStep.investigation_id == inv_id)).all()
        tools = [st.tool for st in steps if st.kind == "tool_call"]
        for t in ("get_service_metrics", "search_logs", "retrieve_distributed_traces", "get_service_dependencies",
                  "get_recent_deployments", "get_commit_history", "get_commit_diff", "rank_suspect_commits",
                  "retrieve_runbooks", "estimate_user_impact", "generate_incident_brief",
                  "publish_slack_notification"):
            assert t in tools, f"{t} not called"
        actions_only = ("generate_incident_brief", "publish_slack_notification")
        assert all(st.evidence_ids for st in steps if st.kind == "tool_call" and st.tool not in actions_only)

        brief = s.scalars(select(Report).where(Report.kind == "brief")).one()
        for section in ("Executive summary", "Severity and affected services", "Estimated impact", "Timeline",
                        "Root-cause hypotheses", "Suspected commits", "Supporting telemetry",
                        "Recommended remediation", "Relevant runbooks"):
            assert f"## {section}" in brief.markdown
        assert "not probabilities" in brief.markdown
        assert brief.delivery["mode"] == "preview"
        impact = {m["name"]: m for m in brief.data["impact"]}
        assert impact["failed_requests"]["kind"] == "measured" and impact["failed_requests"]["value"] == 412
        assert impact["duration"]["kind"] == "estimated"
        hyp = brief.data["hypotheses"][0]
        assert hyp["commit"] == culprit and hyp["evidence_ids"]
        recs = s.scalars(select(Recommendation)).all()
        assert recs and all(r.status == "proposed" for r in recs)
        assert any(culprit[:8] in r.action for r in recs)

        incident = s.get(Incident, incident_id)
        assert incident.status == "investigated"
        incident.status = "resolved"
        incident.resolved_at = now
        incident.confirmed_commit = culprit
        incident.confirmed_root_cause = "discount code None handling"
        pm = generate_postmortem(s, incident)
        assert "## Root cause" in pm.markdown and "Confirmed" in pm.markdown
        assert pm.data["follow_up_actions"]


def test_unrelated_deploy_right_after_culprit_is_not_blamed(session_factory, demo_repo):
    """An inventory deploy 12s after the faulty payments deploy is the most recent one when
    alerts fire; the naive baseline blames it, the engine should not."""
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = apply_step(demo_repo, GATEWAY_CACHE)
    culprit = apply_step(demo_repo, PAYMENT_DISCOUNT)
    chaser = apply_step(demo_repo, INVENTORY_CATALOG)
    record(session_factory, "gateway", d1, fault - timedelta(seconds=30))
    record(session_factory, "payments", culprit, fault - timedelta(seconds=1))
    record(session_factory, "inventory", chaser, fault + timedelta(seconds=11))
    prom = FakeProm()
    for svc in ("payments", "orders", "gateway"):
        prom.set(svc, base_err=0.002, fault_at=fault, fault_err=0.6)
    prom.set("inventory")
    loki = FakeLoki()
    ln_strip = line_of(demo_repo, "services/payments/app.py", "code.strip()")
    tb = ("Traceback (most recent call last):\n"
          f'  File "/app/payments/app.py", line {ln_strip}, in apply_discount\n'
          "AttributeError: 'NoneType' object has no attribute 'strip'\n")
    loki.add("payments", {"level": "error", "exception": "AttributeError", "stacktrace": tb,
                          "endpoint": "/charges"}, count=30, ts=fault + timedelta(seconds=5))
    backends = make_backends(session_factory, demo_repo, prom, loki, FakeJaeger())
    with session_factory() as s:
        index_runbooks(s, ROOT / "runbooks", backends.embedder)
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("payments", "error_rate", fault + timedelta(seconds=25), 0.6)]), TOPO)
    inv_id = run_investigation(actions[0]["incident_id"], backends)
    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        ranked = inv.result["ranking"]["ranked"]
        assert inv.result["baseline_most_recent"][0] == chaser
        assert ranked[0]["sha"] == culprit
        chase = next(c for c in ranked if c["sha"] == chaser)
        behavioral = next(f for f in chase["features"] if f["name"] == "behavioral")
        assert behavioral["value"] is None or behavioral["value"] < 0.3


def test_non_code_incident_not_attributed(session_factory, demo_repo):
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = apply_step(demo_repo, ORDERS_LOGGING)
    d2 = apply_step(demo_repo, PAYMENTS_LIMITS)
    record(session_factory, "orders", d1, fault - timedelta(seconds=60))
    record(session_factory, "payments", d2, fault - timedelta(seconds=30))
    prom = FakeProm()
    for svc in ("orders", "gateway"):
        prom.set(svc, base_p95=0.05, fault_at=fault, fault_p95=1.4)
    prom.set("payments")
    prom.set("inventory")
    db_span = {"traceID": "t1", "processes": {"p1": {"serviceName": "orders"}}, "spans": [
        {"processID": "p1", "operationName": "POST /orders", "startTime": 0, "duration": 1_400_000,
         "tags": [{"key": "span.kind", "value": "server"}]},
        {"processID": "p1", "operationName": "db.insert_order", "startTime": 10, "duration": 1_300_000,
         "tags": [{"key": "db.system", "value": "postgresql"}]}]}
    backends = make_backends(session_factory, demo_repo, prom, FakeLoki(), FakeJaeger(traces=[db_span] * 5))
    with session_factory() as s:
        index_runbooks(s, ROOT / "runbooks", backends.embedder)
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("orders", "latency_p95", fault + timedelta(seconds=25), 1.4),
            alert("gateway", "latency_p95", fault + timedelta(seconds=26), 1.5)]), TOPO)
    inv_id = run_investigation(actions[0]["incident_id"], backends)
    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        assert inv.result["ranking"]["verdict"] == "no_code_change_likely"
        assert inv.result["hypotheses"][0]["category"] == "database"
        assert any(r["runbook_id"] == "database-slowdown" for r in inv.result["runbooks"])
        assert any("stack" in g for g in inv.result["gaps"])
