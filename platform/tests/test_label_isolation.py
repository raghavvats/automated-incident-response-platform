"""The benchmark must not leak ground truth to the investigation agent."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from irp.agent.context import IncidentSnapshot
from scenarios.catalog import SCENARIOS

ROOT = Path(__file__).resolve().parents[2]
LEAKY = re.compile(r"culprit|distractor|ground.?truth|labels\.yaml|benchmark|var/runs|inject|\bfaults?\b", re.I)
LABEL_ACCESS = re.compile(r"culprit|distractor|ground.?truth|labels\.yaml|benchmark|var/runs|run manifest", re.I)


def test_platform_code_never_reads_labels_or_run_manifests():
    for path in (ROOT / "platform" / "irp").rglob("*"):
        if path.suffix in {".py", ".yaml", ".md"}:
            assert not LABEL_ACCESS.search(path.read_text()), f"label-related reference in {path}"


def test_platform_container_cannot_see_benchmark_or_manifests():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    volumes = compose["services"]["platform"].get("volumes", [])
    for v in volumes:
        host = v.split(":")[0]
        assert "benchmark" not in host and "runs" not in host, v
        assert host.rstrip("/") not in (".", "./var"), v


def test_scenario_commits_do_not_announce_themselves():
    seen = set()
    for spec in SCENARIOS.values():
        for step in spec["build"](30, 40):
            message = getattr(step, "message", None)
            if message is None or step.id in seen:
                continue
            seen.add(step.id)
            assert not LEAKY.search(message), (step.id, message)
            assert not re.search(r"\bbug|break|broken|regress|wrong", message, re.I), (step.id, message)
            for content in getattr(step, "files", {}).values():
                assert not LEAKY.search(content), step.id


def test_incident_snapshot_exposes_no_label_fields():
    fields = set(IncidentSnapshot.model_fields) if hasattr(IncidentSnapshot, "model_fields") else {
        f for f in IncidentSnapshot.__dataclass_fields__}
    assert not any(LEAKY.search(f) or "scenario" in f or "label" in f for f in fields)


def test_benchmark_scoring(tmp_path):
    from benchmark.scoring import aggregate, score_run

    label_code = {"code_cause": True, "expected_runbook": "payments-5xx", "expected_category": "code_change"}
    label_none = {"code_cause": False, "expected_runbook": "database-slowdown", "expected_category": "database"}
    inv_code = {"duration_s": 2.0, "result": {
        "ranking": {"verdict": "code_change_suspected", "ranked": [{"sha": "b"}, {"sha": "a"}]},
        "baseline_most_recent": ["a", "b"],
        "runbooks": [{"runbook_id": "payments-5xx"}],
        "hypotheses": [{"category": "code_change"}]}}
    inv_none = {"duration_s": 4.0, "result": {
        "ranking": {"verdict": "no_code_change_likely", "ranked": [{"sha": "c"}]},
        "baseline_most_recent": ["c"],
        "runbooks": [{"runbook_id": "dependency-timeouts"}, {"runbook_id": "database-slowdown"}],
        "hypotheses": [{"category": "database"}]}}
    r1 = score_run(label_code, "a", inv_code, {}, None)
    r2 = score_run(label_none, None, inv_none, {}, None)
    assert r1["engine_rank"] == 2 and r1["baseline_rank"] == 1
    s = aggregate([r1, r2])
    assert s["engine"]["top1"] == 0.0 and s["engine"]["top3"] == 1.0 and s["engine"]["mrr"] == 0.5
    assert s["baseline_most_recent_deployment"]["top1"] == 1.0
    assert s["engine"]["false_attribution_rate_non_code"] == 0.0
    assert s["baseline_most_recent_deployment"]["false_attribution_rate_non_code"] == 1.0
    assert s["runbooks"]["top1"] == 0.5 and s["runbooks"]["hit_at_k"] == 1.0
