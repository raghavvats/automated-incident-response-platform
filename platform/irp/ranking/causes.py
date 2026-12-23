"""Generalized root-cause candidate ranking for non-commit incidents.

Complements the Git commit ranker (`irp.ranking.engine`) when an incident has no recent code
deployment — e.g. runtime configuration / feature-flag changes, downstream dependency failures,
database slowdowns, or multi-cause incidents.

Scores are relative suspicion scores (0..1) built from transparent, deterministic features over
gathered telemetry, not calibrated probabilities.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from irp.ranking.types import FeatureScore
from irp.topology import Topology

CAUSE_WEIGHTS = {
    "topology_depth": 0.25,
    "onset_precedence": 0.20,
    "anomaly_magnitude": 0.20,
    "trace_root_span": 0.20,
    "log_signal": 0.15,
}
MIN_CAUSE_SCORE = 0.45


class CauseCandidate(BaseModel):
    service: str
    category: Literal[
        "service_fault",
        "runtime_config_or_flag",
        "downstream_dependency",
        "database",
        "resource_saturation",
        "code_change",
    ] = "service_fault"
    onset: datetime | None = None
    error_ratio: float | None = None
    p95_s: float | None = None
    trace_error_count: int = 0
    trace_ids: list[str] = Field(default_factory=list)
    log_error_count: int = 0
    log_queries: list[str] = Field(default_factory=list)
    promql_queries: list[str] = Field(default_factory=list)
    runtime_signal: str | None = None  # e.g. config/flag/timeout/db signal seen in logs or traces
    evidence_ids: list[str] = Field(default_factory=list)


class RankedCause(BaseModel):
    rank: int
    service: str
    category: str
    onset: datetime | None = None
    score: float
    coverage: float
    features: list[FeatureScore]
    missing_features: list[str]
    trace_ids: list[str] = Field(default_factory=list)
    log_queries: list[str] = Field(default_factory=list)
    promql_queries: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class CauseRankingResult(BaseModel):
    method: str = "generalized-cause-features-v1"
    verdict: Literal["root_cause_identified", "multiple_root_causes", "undetermined"]
    verdict_reason: str
    ranked: list[RankedCause]
    suspected_services: list[str] = Field(default_factory=list)
    weights: dict[str, float] = Field(default_factory=lambda: dict(CAUSE_WEIGHTS))
    note: str = "Scores are relative suspicion scores for ordering root-cause candidates, not probabilities."


def rank_causes(
    candidates: list[CauseCandidate],
    topology: Topology,
    weights: dict[str, float] | None = None,
    min_score: float = MIN_CAUSE_SCORE,
) -> CauseRankingResult:
    w = weights or CAUSE_WEIGHTS
    if not candidates:
        return CauseRankingResult(
            verdict="undetermined",
            verdict_reason="No anomalous service or telemetry cause candidates were observed.",
            ranked=[],
        )

    depths = {c.service: topology.depth(c.service) for c in candidates}
    max_depth = max(depths.values()) if depths else 0
    onsets = [c.onset for c in candidates if c.onset is not None]
    earliest = min(onsets) if onsets else None
    latest = max(onsets) if onsets else None
    span_s = (latest - earliest).total_seconds() if earliest and latest else 0.0

    scored: list[RankedCause] = []
    for c in candidates:
        feats: list[FeatureScore] = []

        # 1. Topology depth: deeper anomalous services are less likely to be mere upstream victims.
        if topology.edges:
            d = depths[c.service]
            val = (d / max_depth) if max_depth > 0 else 0.5
            feats.append(FeatureScore(
                name="topology_depth",
                value=round(val, 4),
                weight=w["topology_depth"],
                explanation=f"call-graph depth {d}/{max_depth}",
                evidence=c.evidence_ids[:2],
            ))
        else:
            feats.append(FeatureScore(name="topology_depth", value=None, weight=w["topology_depth"],
                                      explanation="no topology edges"))

        # 2. Onset precedence: earliest anomaly onset across candidates.
        if c.onset is not None and earliest is not None:
            delay_s = (c.onset - earliest).total_seconds()
            val = 1.0 if span_s <= 0 else max(0.0, 1.0 - delay_s / max(span_s, 60.0))
            feats.append(FeatureScore(
                name="onset_precedence",
                value=round(val, 4),
                weight=w["onset_precedence"],
                explanation=f"onset +{delay_s:.0f}s after earliest anomaly",
                evidence=c.evidence_ids[:2],
            ))
        else:
            feats.append(FeatureScore(name="onset_precedence", value=None, weight=w["onset_precedence"],
                                      explanation="onset timestamp unavailable"))

        # 3. Anomaly magnitude: error ratio or elevated p95 latency.
        if c.error_ratio is not None or c.p95_s is not None:
            err_score = min(1.0, (c.error_ratio or 0.0) / 0.25)
            lat_score = min(1.0, (c.p95_s or 0.0) / 2.0)
            val = max(err_score, lat_score)
            feats.append(FeatureScore(
                name="anomaly_magnitude",
                value=round(val, 4),
                weight=w["anomaly_magnitude"],
                explanation=f"error_ratio={c.error_ratio or 0:.3g}, p95={c.p95_s or 0:.3g}s",
                evidence=c.evidence_ids[:2],
            ))
        else:
            feats.append(FeatureScore(name="anomaly_magnitude", value=None, weight=w["anomaly_magnitude"],
                                      explanation="no metric magnitude"))

        # 4. Distributed trace failing-span signal.
        if c.trace_error_count > 0 or c.trace_ids:
            val = min(1.0, 0.5 + 0.1 * max(c.trace_error_count, len(c.trace_ids)))
            feats.append(FeatureScore(
                name="trace_root_span",
                value=round(val, 4),
                weight=w["trace_root_span"],
                explanation=f"{c.trace_error_count} failing spans ({len(c.trace_ids)} trace IDs)",
                evidence=c.evidence_ids[:2],
            ))
        else:
            feats.append(FeatureScore(name="trace_root_span", value=None, weight=w["trace_root_span"],
                                      explanation="no failing trace spans recorded"))

        # 5. Log signal (errors, exceptions, runtime config/flag markers).
        if c.log_error_count > 0 or c.runtime_signal:
            val = min(1.0, 0.5 + 0.05 * c.log_error_count + (0.3 if c.runtime_signal else 0.0))
            why = c.runtime_signal or f"{c.log_error_count} error log entries"
            feats.append(FeatureScore(
                name="log_signal",
                value=round(val, 4),
                weight=w["log_signal"],
                explanation=why,
                evidence=c.evidence_ids[:2],
            ))
        else:
            feats.append(FeatureScore(name="log_signal", value=None, weight=w["log_signal"],
                                      explanation="no error log signal recorded"))

        present = [f for f in feats if f.value is not None]
        missing = [f.name for f in feats if f.value is None]
        total_w = sum(f.weight for f in feats) or 1.0
        present_w = sum(f.weight for f in present)
        coverage = present_w / total_w
        if present_w > 0:
            weighted_mean = sum(f.value * f.weight for f in present) / present_w
            for f in present:
                f.contribution = round(f.value * f.weight / present_w, 4)
            # Same missing-feature shrinkage philosophy as commit ranking.
            score = weighted_mean * (1.0 - 0.3 * (1.0 - coverage))
        else:
            score = 0.0

        scored.append(RankedCause(
            rank=0,
            service=c.service,
            category=c.category,
            onset=c.onset,
            score=round(score, 4),
            coverage=round(coverage, 4),
            features=feats,
            missing_features=missing,
            trace_ids=c.trace_ids[:5],
            log_queries=c.log_queries[:3],
            promql_queries=c.promql_queries[:3],
            evidence_ids=list(dict.fromkeys(c.evidence_ids)),
        ))

    scored.sort(key=lambda r: (-r.score, r.service))
    for idx, item in enumerate(scored, 1):
        item.rank = idx

    suspected = [r for r in scored if r.score >= min_score]
    if not suspected:
        verdict: Literal["root_cause_identified", "multiple_root_causes", "undetermined"] = "undetermined"
        reason = f"Top candidate '{scored[0].service}' scored {scored[0].score:.2f} (< {min_score:.2f})."
    elif len(suspected) == 1 or (suspected[0].score - suspected[1].score >= 0.15):
        verdict = "root_cause_identified"
        reason = f"'{suspected[0].service}' ({suspected[0].category}) leads with score {suspected[0].score:.2f}."
        suspected = [suspected[0]]
    else:
        verdict = "multiple_root_causes"
        names = ", ".join(f"{r.service} ({r.score:.2f})" for r in suspected[:3])
        reason = f"Multiple candidates above threshold: {names}."

    return CauseRankingResult(
        verdict=verdict,
        verdict_reason=reason,
        ranked=scored,
        suspected_services=[r.service for r in suspected],
    )
