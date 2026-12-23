"""ORCA adapter: instruction parsing, clock discipline, no-incident and incident paths.

Telemetry, the chat model and Slack are test fakes, so these tests need no network access.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from irp.agent.context import Backends
from irp.agent.llm import LLMReply
from irp.config import Settings
from irp.models import Incident
from irp.orca import driver
from irp.orca.report import missing_sections, render_report
from irp.orca.task import parse_instruction, parse_time
from irp.ranking.engine import load_config
from irp.target import TargetProfile

from tests.fakes import FakeChat, FakeEmbedder, FakeJaeger, FakeProm

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "targets" / "orca-astronomy-shop.yaml"
RUNBOOKS = ROOT / "runbooks"

INSTRUCTION = """# Root Cause Analysis

You are an expert site reliability engineer. The current time is {current}.

## Task Description

The following issue was reported at {reported}:

{issue}

NOTE:
* The time that an issue was reported is not necessarily the same as the time the incident actually began.
* There may be multiple root causes or no root cause at all.

## Source Code

The source code for the system is available at `/app/opentelemetry-demo`.
"""

ISSUE = "Customers report that checkout fails with an error after they press Place order."
REPORT_MD = """## Summary
Between 13:00 and 13:02 UTC checkout returned errors for most requests [E1], due to failing payment calls.

## Timeline
13:00 UTC - payment - error ratio rose from 0.2% to 60% [E1]

## 5 Whys
Problem statement: checkout error ratio reached 60% at 13:00 UTC.
Why 1: payment calls fail [E1]
Root cause: payment dependency failure.
Unexplored branches: none.

## Remediation
| Action | Targets | Type |
|---|---|---|
| Restore payment dependency | Why 1 | Root cause fix |
"""


class RenderAwareChat(FakeChat):
    """FakeChat for the investigation loop; returns a fixed report for the renderer."""

    def chat(self, messages, tools=None, json_mode=False) -> LLMReply:
        if messages and messages[0]["content"].startswith("You write an incident root-cause-analysis report"):
            self.usage.add(self.model, 200, 100)
            return LLMReply(content=REPORT_MD, tokens=300)
        return super().chat(messages, tools, json_mode)


class RecordingProm(FakeProm):
    """Records the latest telemetry time each query reads, so a clock leak is detectable."""

    def __init__(self):
        super().__init__()
        self.read_times: list[datetime | None] = []

    def scalar(self, expr, at=None):
        self.read_times.append(at)
        return super().scalar(expr, at)

    def query_range(self, expr, start, end, step=5):
        self.read_times.append(end)
        return super().query_range(expr, start, end, step)


def make_backends(session_factory, prom, chat_cls=RenderAwareChat) -> Backends:
    target = TargetProfile.load(PROFILE)
    settings = Settings()
    settings.runbooks_path = RUNBOOKS
    settings.slack_channel = ""
    return Backends(settings=settings, target=target, prom=prom, loki=None, jaeger=FakeJaeger(), git=None,
                    ranking_cfg=load_config(overrides=target.ranking_overrides()), embedder=FakeEmbedder(),
                    chat_factory=chat_cls, slack=driver.DisabledSlack(), session_factory=session_factory)


# --- instruction parsing -------------------------------------------------------------------

def test_parses_iso_times_and_issue_text():
    spec = parse_instruction(INSTRUCTION.format(current="2026-04-02T13:05:00Z",
                                                reported="2026-04-02T13:01:30Z", issue=ISSUE))
    assert spec.current_time == datetime(2026, 4, 2, 13, 5, tzinfo=timezone.utc)
    assert spec.reported_time == datetime(2026, 4, 2, 13, 1, 30, tzinfo=timezone.utc)
    assert spec.issue == ISSUE


def test_parses_styled_times_and_stops_issue_at_note():
    spec = parse_instruction(INSTRUCTION.format(current="April 2, 2026 at 1:05 PM UTC",
                                                reported="April 2, 2026 1:01 PM UTC", issue=ISSUE))
    assert spec.current_time.hour == 13 and spec.current_time.minute == 5
    assert spec.reported_time.minute == 1
    assert "NOTE" not in spec.issue and spec.issue == ISSUE


def test_unrecognised_timestamp_fails_loudly():
    with pytest.raises(ValueError, match="unrecognised timestamp"):
        parse_time("the afternoon of the second")


def test_missing_current_time_is_rejected():
    with pytest.raises(ValueError, match="current time"):
        parse_instruction("The following issue was reported at 2026-04-02T13:00:00Z:\n\nbroken\n")


def test_orca_profile_loads_and_names_the_user_facing_edge():
    target = TargetProfile.load(PROFILE)
    assert target.edge_service == "frontend-proxy"
    assert "payment" in target.services and "kafka" not in target.services


# --- clock discipline --------------------------------------------------------------------------

def test_detection_never_reads_telemetry_after_the_clock(session_factory):
    clock = datetime(2026, 4, 2, 13, 5, tzinfo=timezone.utc)
    prom = RecordingProm()
    prom.set("payment", fault_at=clock - timedelta(seconds=120), fault_err=0.6)
    anomalies = driver.detect_anomalies(prom, TargetProfile.load(PROFILE).services, clock)
    assert [a.service for a in anomalies] == ["payment"]
    assert prom.read_times and all(t is not None and t <= clock for t in prom.read_times)


def test_a_fault_that_starts_after_the_clock_is_not_visible(session_factory):
    clock = datetime(2026, 4, 2, 13, 5, tzinfo=timezone.utc)
    prom = RecordingProm()
    prom.set("payment", fault_at=clock + timedelta(minutes=10), fault_err=0.6)
    assert driver.detect_anomalies(prom, TargetProfile.load(PROFILE).services, clock) == []


# --- the two outcomes ------------------------------------------------------------------------------

def test_quiet_window_writes_an_empty_report_without_calling_the_model(session_factory, tmp_path):
    clock = datetime(2026, 4, 2, 13, 5, tzinfo=timezone.utc)
    prom = RecordingProm()
    prom.set("checkout")
    backends = make_backends(session_factory, prom, chat_cls=lambda: pytest.fail("model must not be called"))
    spec = parse_instruction(INSTRUCTION.format(current=clock.isoformat(), reported=clock.isoformat(), issue=ISSUE))
    report = tmp_path / "report.md"
    summary = driver.run_task(spec, backends, report, tmp_path / "artifacts")
    assert report.read_text() == ""
    assert summary["status"] == "no_incident"
    assert (tmp_path / "artifacts" / "irp-run.json").exists()


def test_incident_is_investigated_and_reported(session_factory, tmp_path):
    clock = datetime(2026, 4, 2, 13, 5, tzinfo=timezone.utc)
    fault = clock - timedelta(seconds=120)
    prom = RecordingProm()
    for svc in ("frontend-proxy", "frontend", "checkout", "payment"):
        prom.set(svc, fault_at=fault, fault_err=0.6)
    backends = make_backends(session_factory, prom)
    spec = parse_instruction(INSTRUCTION.format(current=clock.isoformat(), reported=clock.isoformat(), issue=ISSUE))
    report = tmp_path / "report.md"

    summary = driver.run_task(spec, backends, report, tmp_path / "artifacts")

    assert summary["status"] == "incident"
    assert missing_sections(report.read_text()) == []
    # The deepest anomalous service is primary, using the real ORCA topology.
    with session_factory() as s:
        incident = s.get(Incident, summary["incident_id"])
        assert incident.service == "payment"
        assert incident.started_at.replace(tzinfo=timezone.utc) <= clock
    # Every telemetry read was bounded by the clock, including the investigation's own queries.
    # A read with no explicit time would fall back to wall-clock time, so it counts as a leak.
    assert prom.read_times and all(t is not None and t <= clock for t in prom.read_times)


def test_missing_api_key_fails_before_any_work(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        driver.load_settings()


def test_render_reports_missing_sections():
    assert missing_sections("## Summary\nx\n## Timeline\ny\n") == ["5 Whys", "Remediation"]


def test_render_report_uses_the_model_output(tmp_path):
    class Stub:
        usage = None

        def chat(self, messages, tools=None, json_mode=False):
            return LLMReply(content=REPORT_MD, tokens=1)

    markdown, missing = render_report(Stub(), {"task": {}})
    assert missing == [] and markdown.startswith("## Summary")


# --- generalized telemetry, cause ranking, fail-loud crash handling ------------------------

def test_discover_metric_schema_picks_otel_spanmetrics():
    from irp.analysis import discover_metric_schema

    class OtelProm:
        def metric_names(self):
            return ["up", "traces_spanmetrics_calls_total", "traces_spanmetrics_duration_milliseconds_bucket"]

    assert discover_metric_schema(OtelProm()).name == "otel_spanmetrics"


def test_opensearch_logql_to_lucene_and_normalization():
    from irp.telemetry.grafana import OpenSearchLogClient, _normalize_opensearch_doc

    q = OpenSearchLogClient.logql_to_lucene('{service="payment", level="error"} |= "flag"')
    assert 'service.name:"payment"' in q and "severity_text:ERROR" in q and '"flag"' in q

    doc = _normalize_opensearch_doc({
        "@timestamp": "2026-04-02T13:00:00Z",
        "resource": {"service.name": "payment"},
        "severity_text": "ERROR",
        "body": "feature flag paymentFailure enabled",
    })
    assert doc["service"] == "payment" and doc["level"] == "error" and doc["_ts_ns"] > 0


def test_generalized_cause_ranking_prefers_deeper_earlier_service():
    from irp.ranking.causes import CauseCandidate, rank_causes
    from irp.topology import Topology

    t0 = datetime(2026, 4, 2, 13, 0, tzinfo=timezone.utc)
    topo = Topology(edges=[("frontend", "checkout"), ("checkout", "payment")])
    res = rank_causes([
        CauseCandidate(service="frontend", onset=t0 + timedelta(seconds=60), error_ratio=0.4),
        CauseCandidate(service="payment", category="runtime_config_or_flag", onset=t0,
                       error_ratio=0.8, log_error_count=12, runtime_signal="flag enabled",
                       trace_error_count=5, trace_ids=["abc123"]),
    ], topo)
    assert res.verdict == "root_cause_identified"
    assert res.ranked[0].service == "payment"
    assert res.suspected_services == ["payment"]


def test_fail_loud_report_removes_empty_precreated_file(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("")
    driver._fail_loud_report(report, "TelemetryUnavailable: boom")
    assert not report.exists()
