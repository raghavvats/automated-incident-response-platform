"""End-to-end: alert -> incident -> tool-calling investigation -> ranking -> brief -> Slack -> postmortem.

Uses a real Go Git repository, SQLite and test-only fakes for telemetry, the chat model,
embeddings and Slack. No network access is required.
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
from irp.runbooks.store import index_runbooks
from irp.target import TargetProfile
from irp.topology import Topology

from tests.conftest import commit_edit, line_of
from tests.fakes import FakeChat, FakeEmbedder, FakeJaeger, FakeLoki, FakeProm, FakeSlack

RUNBOOKS = Path(__file__).resolve().parents[2] / "runbooks"
TARGET = TargetProfile(
    name="shop",
    topology=Topology(edges=[("gateway", "orders"), ("gateway", "inventory"), ("orders", "inventory"),
                             ("orders", "payments"), ("orders", "postgres")]),
    service_dir="services", shared_prefixes=["libs/"], stack_path_prefix="/src/", repo_path_prefix="",
    wrapper_exceptions=["*httpx.Error"], rule_for_s=60, edge_service="gateway", datastores=["postgres"],
)
SLACK_CHANNEL = "C0INCIDENTS"


def make_backends(session_factory, repo, prom, loki, jaeger, slack=None) -> Backends:
    settings = Settings()
    settings.slack_channel = SLACK_CHANNEL
    return Backends(settings=settings, target=TARGET, prom=prom, loki=loki, jaeger=jaeger, git=LocalGitRepo(repo),
                    ranking_cfg=load_config(overrides=TARGET.ranking_overrides()), embedder=FakeEmbedder(),
                    chat_factory=FakeChat, slack=slack or FakeSlack(), session_factory=session_factory)


def record(session_factory, service, sha, at):
    with session_factory() as s:
        s.add(Deployment(service=service, sha=sha, version=sha[:8], deployed_at=at))


def alert(service, metric, at, value):
    return {"status": "firing",
            "labels": {"alertname": "HighErrorRate" if metric == "error_rate" else "HighLatencyP95",
                       "service": service, "severity": "critical" if metric == "error_rate" else "warning",
                       "metric": metric},
            "annotations": {"summary": f"{service} {metric}", "value": str(value), "threshold": "0.05"},
            "startsAt": at.isoformat(), "endsAt": "0001-01-01T00:00:00Z", "fingerprint": f"{service}-{metric}"}


def nil_deref_panic(line: int) -> str:
    return ("panic: runtime error: invalid memory address or nil pointer dereference\n\n"
            "goroutine 87 [running]:\nruntime/debug.Stack()\n\t/usr/local/go/src/runtime/debug/stack.go:26 +0x5e\n"
            "example.com/shop/libs/platform/httpserver.(*Router).Handle.func1.1()\n"
            "\t/src/libs/platform/httpserver/router.go:61 +0x8b\n"
            "panic({0x8a2f40?, 0xd1e5c0?})\n\t/usr/local/go/src/runtime/panic.go:785 +0x132\n"
            f"main.computeCharge({{0x64, 0x0}})\n\t/src/services/payments/charge.go:{line} +0x1d\n"
            "main.(*server).handleCharge(0xc0001a2000)\n\t/src/services/payments/handlers.go:40 +0x125\n")


REMOVE_NIL_CHECK = ("\tif req.Discount != nil {\n\t\tamount = applyDiscount(amount, *req.Discount)\n\t}\n",
                    "\tamount = applyDiscount(amount, *req.Discount)\n")


def test_code_change_incident_end_to_end(session_factory, go_repo):
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = commit_edit(go_repo, "services/gateway/cache.go", "cacheTTLSeconds = 30", "cacheTTLSeconds = 45",
                     "tune gateway cache ttl")
    d2 = commit_edit(go_repo, "services/payments/charge.go", "func roundCents(amount int) int {\n\treturn amount",
                     "func roundCents(amount int) int {\n\treturn amount - amount%1", "round charges to cents")
    culprit = commit_edit(go_repo, "services/payments/charge.go", *REMOVE_NIL_CHECK, "simplify discount handling")
    d3 = commit_edit(go_repo, "services/inventory/catalog.go", '"a", "b"', '"a", "b", "c"', "add catalog item")
    record(session_factory, "gateway", d1, fault - timedelta(seconds=60))
    record(session_factory, "payments", d2, fault - timedelta(seconds=30))
    record(session_factory, "payments", culprit, fault - timedelta(seconds=1))
    record(session_factory, "inventory", d3, fault + timedelta(seconds=40))

    prom = FakeProm()
    for svc in ("payments", "orders", "gateway"):
        prom.set(svc, base_err=0.002, fault_at=fault, fault_err=0.6)
    prom.set("inventory")
    loki = FakeLoki()
    ln = line_of(go_repo, "services/payments/charge.go", "amount = applyDiscount(amount, *req.Discount)")
    loki.add("payments", {"level": "error", "exception": "runtime.errorString", "stacktrace": nil_deref_panic(ln),
                          "endpoint": "POST /charges", "request_id": "r1"}, count=30, ts=fault + timedelta(seconds=5))
    loki.add("orders", {"level": "error", "exception": "*httpx.Error", "endpoint": "POST /orders",
                        "stacktrace": "error: payments POST /charges: status 502 after 3 attempt(s)\n\n"
                                      "main.chargePayment()\n\t/src/services/orders/payments_client.go:4\n"},
             count=30, ts=fault + timedelta(seconds=5))
    loki.metric_values = {"failed": 412, "total": 700, "users_failed": 55, "users_all": 60}
    slack = FakeSlack()
    backends = make_backends(session_factory, go_repo, prom, loki, FakeJaeger(), slack)
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, backends.embedder)

    alert_at = fault + timedelta(seconds=25)
    with session_factory() as s:
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("gateway", "error_rate", alert_at, 0.55), alert("orders", "error_rate", alert_at, 0.6),
            alert("payments", "error_rate", alert_at, 0.6)]), TARGET.topology)
    incident_id = actions[0]["incident_id"]

    inv_id = run_investigation(incident_id, backends)

    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        assert inv.llm_mode == "openai" and inv.model == "fake-model" and inv.prompt_tokens > 0
        ranking = inv.result["ranking"]
        assert ranking["incident_service"] == "payments"
        assert ranking["ranked"][0]["sha"] == culprit
        assert ranking["verdict"] == "code_change_suspected"
        # the deploy after onset gets no temporal credit
        late = next(c for c in ranking["ranked"] if c["sha"] == d3)
        assert next(f for f in late["features"] if f["name"] == "temporal")["value"] == 0.0
        # same-file distractor gets at most file-level stack credit thanks to git blame
        same_file = next(c for c in ranking["ranked"] if c["sha"] == d2)
        assert next(f for f in same_file["features"] if f["name"] == "stack_trace")["value"] <= 0.4
        top_stack = next(f for f in ranking["ranked"][0]["features"] if f["name"] == "stack_trace")
        assert "git blame" in top_stack["explanation"] and "charge.go" in top_stack["explanation"]
        assert inv.result["runbooks"]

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
        assert brief.delivery == {"mode": "slack", "channel": SLACK_CHANNEL, "ts": "1.0001"}
        assert slack.posts[0]["channel"] == SLACK_CHANNEL and slack.posts[0]["blocks"]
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
        incident.confirmed_root_cause = "nil discount dereferenced"
        pm = generate_postmortem(s, incident)
        assert "## Root cause" in pm.markdown and "Confirmed" in pm.markdown
        assert pm.data["follow_up_actions"]


def test_unrelated_deploy_right_after_culprit_is_not_blamed(session_factory, go_repo):
    """An inventory deploy 11s after the faulty payments deploy is the most recent one when
    alerts fire; the naive baseline blames it, the engine should not."""
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = commit_edit(go_repo, "services/gateway/cache.go", "cacheTTLSeconds = 30", "cacheTTLSeconds = 45",
                     "tune gateway cache ttl")
    culprit = commit_edit(go_repo, "services/payments/charge.go", *REMOVE_NIL_CHECK, "simplify discount handling")
    chaser = commit_edit(go_repo, "services/inventory/catalog.go", '"a", "b"', '"a", "b", "c"', "add catalog item")
    record(session_factory, "gateway", d1, fault - timedelta(seconds=30))
    record(session_factory, "payments", culprit, fault - timedelta(seconds=1))
    record(session_factory, "inventory", chaser, fault + timedelta(seconds=11))
    prom = FakeProm()
    for svc in ("payments", "orders", "gateway"):
        prom.set(svc, base_err=0.002, fault_at=fault, fault_err=0.6)
    prom.set("inventory")
    loki = FakeLoki()
    ln = line_of(go_repo, "services/payments/charge.go", "amount = applyDiscount(amount, *req.Discount)")
    loki.add("payments", {"level": "error", "exception": "runtime.errorString", "stacktrace": nil_deref_panic(ln),
                          "endpoint": "POST /charges"}, count=30, ts=fault + timedelta(seconds=5))
    backends = make_backends(session_factory, go_repo, prom, loki, FakeJaeger())
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, backends.embedder)
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("payments", "error_rate", fault + timedelta(seconds=25), 0.6)]), TARGET.topology)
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


def test_commit_replaced_before_onset_is_not_blamed(session_factory, go_repo):
    """A bad orders deploy caused errors until it was rolled back; a later, unrelated latency
    incident must not be attributed to it just because it still sits in the lookback window."""
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    stale = commit_edit(go_repo, "services/orders/payments_client.go", "return callPayments(amount)",
                        "return callPaymentsNoRetry(amount)", "orders: stop retrying payments calls")
    rollback = LocalGitRepo(go_repo).commit(f"{stale}^").sha
    record(session_factory, "orders", stale, fault - timedelta(minutes=20))
    record(session_factory, "orders", rollback, fault - timedelta(minutes=10))
    prom = FakeProm()
    for svc in ("payments", "orders", "gateway"):
        prom.set(svc, base_p95=0.18, fault_at=fault, fault_p95=1.8)
    prom.episode("orders", fault - timedelta(minutes=20), fault - timedelta(minutes=10), err=0.25, p95=0.18)
    prom.set("inventory")
    db_span = {"traceID": "t1", "processes": {"p1": {"serviceName": "payments"}}, "spans": [
        {"processID": "p1", "operationName": "POST /charges", "startTime": 0, "duration": 1_800_000,
         "tags": [{"key": "span.kind", "value": "server"}]},
        {"processID": "p1", "operationName": "query SELECT payments", "startTime": 10, "duration": 1_700_000,
         "tags": [{"key": "db.system.name", "value": "postgresql"}, {"key": "span.kind", "value": "client"}]}]}
    backends = make_backends(session_factory, go_repo, prom, FakeLoki(), FakeJaeger(traces=[db_span] * 5))
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, backends.embedder)
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("payments", "latency_p95", fault + timedelta(seconds=25), 1.8),
            alert("orders", "latency_p95", fault + timedelta(seconds=26), 1.8)]), TARGET.topology)
    inv_id = run_investigation(actions[0]["incident_id"], backends)
    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        ranking = inv.result["ranking"]
        assert stale not in [c["sha"] for c in ranking["ranked"]]
        assert ranking["verdict"] == "no_code_change_likely"
        assert any(stale[:8] in g and "replaced" in g for g in inv.result["gaps"])


def test_non_code_incident_not_attributed_and_slack_failure_recorded(session_factory, go_repo):
    now = datetime.now(timezone.utc)
    fault = now - timedelta(seconds=60)
    d1 = commit_edit(go_repo, "services/orders/payments_client.go", "return callPayments(amount)",
                     "return callPayments(amount) // TODO metrics", "annotate payments call")
    d2 = commit_edit(go_repo, "libs/platform/httpx/client.go", "defaultTimeoutMs = 2000", "defaultTimeoutMs = 2500",
                     "raise default client timeout")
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
        {"processID": "p1", "operationName": "query INSERT INTO orders", "startTime": 10, "duration": 1_300_000,
         "tags": [{"key": "db.system.name", "value": "postgresql"}, {"key": "span.kind", "value": "client"}]}]}
    slack = FakeSlack(fail=True)
    backends = make_backends(session_factory, go_repo, prom, FakeLoki(), FakeJaeger(traces=[db_span] * 5), slack)
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, backends.embedder)
        actions = process_payload(s, AMPayload(status="firing", alerts=[
            alert("orders", "latency_p95", fault + timedelta(seconds=25), 1.4),
            alert("gateway", "latency_p95", fault + timedelta(seconds=26), 1.5)]), TARGET.topology)
    inv_id = run_investigation(actions[0]["incident_id"], backends)
    with session_factory() as s:
        inv = s.get(Investigation, inv_id)
        assert inv.status == "completed", inv.error
        assert inv.result["ranking"]["verdict"] == "no_code_change_likely"
        assert inv.result["hypotheses"][0]["category"] == "database"
        assert any("stack" in g for g in inv.result["gaps"])
        brief = s.scalars(select(Report).where(Report.kind == "brief")).one()
        assert brief.delivery["mode"] == "slack_failed" and "channel_not_found" in brief.delivery["error"]
