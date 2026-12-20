from datetime import datetime, timedelta, timezone

import pytest

from irp.ranking.baseline import most_recent_deployment
from irp.ranking.engine import (
    behavioral_feature,
    diff_feature,
    load_config,
    rank_commits,
    service_feature,
    stack_trace_feature,
    temporal_feature,
)
from irp.ranking.types import (
    BehaviorObservation,
    CandidateCommit,
    ExceptionSignature,
    FileChangeIn,
    IncidentContext,
    StackFrame,
)
from irp.topology import Topology

CFG = load_config(overrides={"source": {"service_dir": "services", "shared_prefixes": ["libs/"]}})
ONSET = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)
EDGES = [("gateway", "orders"), ("orders", "payments"), ("orders", "inventory")]
TOPO = Topology(edges=EDGES)

EXC = ExceptionSignature(
    service="payments", exc_type="AttributeError",
    message="'NoneType' object has no attribute 'strip'",
    frames=[StackFrame(file="services/payments/app.py", line=40, function="create_charge"),
            StackFrame(file="services/payments/app.py", line=31, function="compute_charge"),
            StackFrame(file="services/payments/app.py", line=26, function="apply_discount")],
    count=50,
)


def ctx(**kw):
    base = dict(service="payments", onset=ONSET, exceptions=[EXC], topology_edges=EDGES,
                endpoints=["/charges"], affected_services=["payments", "orders", "gateway"])
    base.update(kw)
    return IncidentContext(**base)


def obs(service, e0, e1, n=480, p0=0.05, p1=0.05):
    return BehaviorObservation(service=service, window_before_s=60, window_after_s=20, requests_before=n,
                               requests_after=n / 3, errors_before=e0, errors_after=e1,
                               p95_before_s=p0, p95_after_s=p1)


def commit(sha, seconds_before, files, changes=None, services=None, behavior=None, title="change"):
    return CandidateCommit(
        sha=sha * 8, title=title, author="dev", authored_at=ONSET - timedelta(seconds=seconds_before + 30),
        deployed_at=ONSET - timedelta(seconds=seconds_before),
        deployed_services=services or [], files=files, changes=changes or [], behavior=behavior or [],
    )


CULPRIT = commit(
    "c", 3, ["services/payments/app.py"], services=["payments"],
    changes=[FileChangeIn(path="services/payments/app.py", added_lines=[25, 26, 27, 31],
                          added_text=["def apply_discount(amount, code):",
                                      "    rate = DISCOUNTS.get(code.strip().upper(), 0.0)"],
                          functions=["apply_discount", "compute_charge"])],
    behavior=[obs("payments", 0, 100)], title="apply discount codes",
)
SAME_SERVICE_DISTRACTOR = commit(
    "d", 35, ["services/payments/app.py"], services=["payments"],
    changes=[FileChangeIn(path="services/payments/app.py", added_lines=[60, 61, 62],
                          added_text=['@app.get("/limits")', "def limits():"], functions=["limits"])],
    behavior=[obs("payments", 0, 0)], title="limits endpoint",
)
OTHER_SERVICE_DISTRACTOR = commit(
    "e", 65, ["services/gateway/app.py"], services=["gateway"],
    changes=[FileChangeIn(path="services/gateway/app.py", added_lines=[50],
                          added_text=['headers={"cache-control": "public, max-age=30"}'], functions=["products"])],
    behavior=[obs("gateway", 0, 0), obs("payments", 0, 0)], title="cache headers",
)


def test_temporal_decays_and_zero_after_onset():
    near = temporal_feature(commit("a", 5, []), ctx(), CFG).value
    far = temporal_feature(commit("a", 600, []), ctx(), CFG).value
    after = temporal_feature(commit("a", -120, []), ctx(), CFG).value
    assert near > far > 0
    assert after == 0.0


def test_temporal_missing_without_deployment():
    c = commit("a", 5, [])
    c.deployed_at = None
    assert temporal_feature(c, ctx(), CFG).value is None


def test_stack_trace_line_beats_file_level():
    assert stack_trace_feature(CULPRIT, ctx(), CFG).value == pytest.approx(1.0)
    file_level = stack_trace_feature(SAME_SERVICE_DISTRACTOR, ctx(), CFG).value
    assert 0 < file_level <= CFG["stack_trace"]["file"]
    assert stack_trace_feature(OTHER_SERVICE_DISTRACTOR, ctx(), CFG).value == 0.0


def test_stack_trace_uses_blame_when_available():
    # Frame line 61 coincides numerically with the distractor's added lines, but blame says
    # the culprit last modified it: only the culprit gets line-level credit.
    exc = EXC.model_copy(deep=True)
    exc.frames[-1].line = 61
    exc.frames[-1].blamed_sha = CULPRIT.sha
    c = ctx(exceptions=[exc])
    assert stack_trace_feature(CULPRIT, c, CFG).value == pytest.approx(1.0)
    distractor = stack_trace_feature(SAME_SERVICE_DISTRACTOR, c, CFG)
    assert distractor.value <= CFG["stack_trace"]["file"]


def test_stack_trace_missing_when_no_exceptions():
    f = stack_trace_feature(CULPRIT, ctx(exceptions=[]), CFG)
    assert f.value is None and "no stack traces" in f.explanation


def test_service_relevance_uses_topology_distance():
    assert service_feature(CULPRIT, ctx(), CFG, TOPO).value == 1.0
    assert service_feature(OTHER_SERVICE_DISTRACTOR, ctx(), CFG, TOPO).value == CFG["service"]["hop_scores"][2]
    shared = commit("s", 10, ["libs/platform/telemetry/tracing.go"])
    assert service_feature(shared, ctx(), CFG, TOPO).value == CFG["service"]["shared_score"]


def test_double_quoted_and_camel_case_message_signals():
    sig = ExceptionSignature(service="payments", exc_type="*fmt.wrapError",
                             message='lookup "SAVE10": discountCode not found', frames=[], count=3)
    c = commit("q", 5, ["services/payments/charge.go"], services=["payments"], changes=[FileChangeIn(
        path="services/payments/charge.go", added_lines=[3],
        added_text=['\tif discountCode == "SAVE10" {'])])
    f = diff_feature(c, ctx(exceptions=[sig]), CFG)
    assert "literal:SAVE10" in f.explanation and "identifier:discountCode" in f.explanation


def test_diff_relevance_matches_exception_literals():
    f = diff_feature(CULPRIT, ctx(), CFG)
    assert f.value >= CFG["diff"]["literal"]
    assert "strip" in f.explanation
    assert diff_feature(OTHER_SERVICE_DISTRACTOR, ctx(), CFG).value < 0.2


def test_diff_relevance_latency_keywords():
    slow = commit("l", 5, ["services/orders/app.py"], changes=[FileChangeIn(
        path="services/orders/app.py", added_lines=[1], added_text=["        await asyncio.sleep(0.4)"])])
    assert diff_feature(slow, ctx(failure_mode="latency", exceptions=[]), CFG).value > 0


def test_behavioral_detects_error_jump_and_latency():
    assert behavioral_feature(CULPRIT, ctx(), CFG).value == 1.0
    assert behavioral_feature(SAME_SERVICE_DISTRACTOR, ctx(), CFG).value == 0.0
    slow = commit("l", 5, [], services=["payments"], behavior=[obs("payments", 0, 0, p0=0.1, p1=0.4)])
    assert behavioral_feature(slow, ctx(), CFG).value == 1.0


def test_behavioral_missing_with_insufficient_traffic():
    sparse = commit("x", 5, [], services=["payments"], behavior=[obs("payments", 0, 1, n=3)])
    assert behavioral_feature(sparse, ctx(), CFG).value is None


def test_ranking_puts_culprit_first_with_breakdown():
    res = rank_commits([OTHER_SERVICE_DISTRACTOR, SAME_SERVICE_DISTRACTOR, CULPRIT], ctx(), CFG, TOPO)
    assert res.ranked[0].sha == CULPRIT.sha
    assert res.verdict == "code_change_suspected"
    top = res.ranked[0]
    assert {f.name for f in top.features} == {"temporal", "stack_trace", "service", "diff", "behavioral"}
    assert sum(f.contribution for f in top.features) == pytest.approx(top.score, abs=1e-3)
    assert "not probabilities" in res.note


def test_missing_features_are_reported_and_shrink_score():
    full = rank_commits([CULPRIT], ctx(), CFG, TOPO).ranked[0]
    partial = rank_commits([CULPRIT], ctx(exceptions=[]), CFG, TOPO).ranked[0]
    assert "stack_trace" in partial.missing_features
    assert partial.coverage < full.coverage


def test_no_candidates_verdict():
    res = rank_commits([], ctx(), CFG, TOPO)
    assert res.verdict == "no_candidates" and res.ranked == []


def test_non_code_incident_is_not_attributed():
    # A benign deploy shortly before a database slowdown: no behavioral change after deploy,
    # no exceptions, no diff overlap -> should not be blamed.
    benign = commit("b", 40, ["services/orders/app.py"], services=["orders"],
                    changes=[FileChangeIn(path="services/orders/app.py", added_lines=[90],
                                          added_text=['    log.info("order %s paid", order_id)'])],
                    behavior=[obs("orders", 0, 0, p0=0.05, p1=0.05)])
    res = rank_commits([benign], ctx(service="orders", failure_mode="latency", exceptions=[]), CFG, TOPO)
    assert res.verdict == "no_code_change_likely"


def test_baseline_picks_most_recent_before_onset():
    late = commit("z", -200, ["services/inventory/app.py"])
    order = most_recent_deployment([OTHER_SERVICE_DISTRACTOR, CULPRIT, late, SAME_SERVICE_DISTRACTOR], ONSET)
    assert order[0] == CULPRIT.sha
    assert order[-1] == late.sha
