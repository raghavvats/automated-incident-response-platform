"""Deterministic, explainable fault-inducing commit ranking.

Each candidate commit gets five normalized features in [0, 1] (or None when the evidence
needed to compute the feature is unavailable). The final score is a weighted mean over the
features that are present, shrunk by how much of the total weight was actually observed.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import yaml

from irp.ranking.types import (
    CandidateCommit,
    ExceptionSignature,
    FeatureScore,
    IncidentContext,
    RankedCommit,
    RankingResult,
)
from irp.topology import Topology

DEFAULT_CONFIG = Path(__file__).parent / "ranking.yaml"
FEATURES = ["temporal", "stack_trace", "service", "diff", "behavioral"]

LATENCY_KEYWORDS = {"sleep", "retry", "retries", "attempt", "attempts", "backoff", "timeout", "wait", "poll"}
LITERAL_STOPLIST = {
    "nonetype", "str", "int", "float", "dict", "list", "object", "error", "detail", "none", "true", "false",
}
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
QUOTED_RE = re.compile(r"""'([^'\n]{2,60})'|"([^"\n]{2,60})\"""")
# snake_case and camelCase identifiers; plain words are too common to be signals
IDENT_RE = re.compile(r"\b(?:[a-z]+(?:_[a-z0-9]+)+|[a-z]+(?:[A-Z][a-z0-9]+)+)\b")


def load_config(path: Path | None = None, overrides: dict | None = None) -> dict:
    cfg = yaml.safe_load(Path(path or DEFAULT_CONFIG).read_text())
    cfg.update(overrides or {})
    cfg.setdefault("source", {"service_dir": "services", "shared_prefixes": []})
    cfg.setdefault("wrapper_exceptions", [])
    return cfg


def service_of_path(path: str, service_dir: str = "services") -> str | None:
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == service_dir:
        return parts[1]
    return None


def is_project_frame(path: str) -> bool:
    """Frames mapped to repository-relative paths; library and runtime frames stay absolute."""
    return bool(path) and not path.startswith("/") and "site-packages" not in path


def _clip(x: float) -> float:
    return max(0.0, min(1.0, x))


# --- features ---------------------------------------------------------------------------


def temporal_feature(c: CandidateCommit, ctx: IncidentContext, cfg: dict) -> FeatureScore:
    w = cfg["weights"]["temporal"]
    if c.deployed_at is None:
        return FeatureScore(name="temporal", value=None, weight=w, explanation="no deployment timestamp")
    delta = (ctx.onset - c.deployed_at).total_seconds()
    tcfg = cfg["temporal"]
    if delta < -tcfg["onset_grace_s"]:
        return FeatureScore(
            name="temporal", value=0.0, weight=w,
            explanation=f"deployed {-delta:.0f}s after anomaly onset",
        )
    value = math.exp(-max(delta, 0.0) / tcfg["tau_s"])
    when = f"{delta:.0f}s before onset" if delta >= 0 else f"{-delta:.0f}s after onset (within grace)"
    return FeatureScore(name="temporal", value=value, weight=w, explanation=f"deployed {when}")


def _project_frames(sig: ExceptionSignature) -> list:
    return [f for f in sig.frames if is_project_frame(f.file)]


def stack_trace_feature(c: CandidateCommit, ctx: IncidentContext, cfg: dict) -> FeatureScore:
    w = cfg["weights"]["stack_trace"]
    scfg = cfg["stack_trace"]
    sdir = cfg["source"]["service_dir"]
    sigs = [s for s in ctx.exceptions if _project_frames(s)]
    if not sigs:
        return FeatureScore(name="stack_trace", value=None, weight=w, explanation="no stack traces observed")
    total_weight = sum(s.count for s in sigs)
    acc = 0.0
    best_note = "no overlap with implicated files"
    best_val = 0.0
    evidence: list[str] = []
    for sig in sigs:
        frames = list(reversed(_project_frames(sig)))  # innermost first
        sig_best, sig_note = 0.0, ""
        for k, frame in enumerate(frames):
            fw = max(scfg["min_frame_weight"], 1.0 - scfg["frame_decay"] * k)
            for ch in c.changes:
                level, note = 0.0, ""
                if ch.path == frame.file:
                    if frame.blamed_sha is not None:
                        # line numbers come from the running revision; blame maps them to commits
                        near = frame.blamed_sha == c.sha
                        line_note = f"last modified {frame.file}:{frame.line} (git blame)"
                    else:
                        near = any(abs(ln - frame.line) <= scfg["line_tolerance"] for ln in ch.added_lines)
                        line_note = f"changed line near {frame.file}:{frame.line}"
                    if near:
                        level, note = scfg["line"], line_note
                    elif frame.function in ch.functions:
                        level, note = scfg["function"], f"changed function {frame.function}() in {frame.file}"
                    else:
                        level, note = scfg["file"], f"changed implicated file {frame.file}"
                elif service_of_path(ch.path, sdir) and service_of_path(ch.path, sdir) == service_of_path(frame.file, sdir):
                    level, note = scfg["service_dir"], f"changed {ch.path} in same service as {frame.file}"
                if level * fw > sig_best:
                    sig_best, sig_note = level * fw, note
        acc += sig_best * sig.count
        if sig_best > best_val:
            best_val, best_note = sig_best, f"{sig_note} ({sig.exc_type})"
        if sig.evidence_id and sig_best > 0:
            evidence.append(sig.evidence_id)
    return FeatureScore(
        name="stack_trace", value=acc / total_weight, weight=w, explanation=best_note, evidence=evidence
    )


def service_feature(c: CandidateCommit, ctx: IncidentContext, cfg: dict, topo: Topology) -> FeatureScore:
    w = cfg["weights"]["service"]
    scfg = cfg["service"]
    src = cfg["source"]
    shared_prefixes = tuple(src["shared_prefixes"])
    shared_files = [p for p in c.files if shared_prefixes and p.startswith(shared_prefixes)]
    own_files = [p for p in c.files if p not in shared_files]
    shared = bool(shared_files)
    services = {s for s in (service_of_path(p, src["service_dir"]) for p in own_files) if s}
    services |= set(c.deployed_services)
    best, note = 0.0, "commit does not touch any service on the incident path"
    for svc in services:
        d = topo.distance(svc, ctx.service)
        if d is not None and d < len(scfg["hop_scores"]) and scfg["hop_scores"][d] > best:
            best = scfg["hop_scores"][d]
            note = (
                f"modifies the failing service {svc}" if d == 0
                else f"modifies {svc}, {d} hop(s) from {ctx.service}"
            )
    if shared and scfg["shared_score"] > best:
        best, note = scfg["shared_score"], "modifies shared library code used by all services"
    return FeatureScore(name="service", value=best, weight=w, explanation=note)


def incident_signals(ctx: IncidentContext, cfg: dict) -> list[tuple[str, str, float]]:
    """(kind, needle, weight) signals describing the observed failure."""
    dcfg = cfg["diff"]
    signals: dict[tuple[str, str], float] = {}
    generic_types = {"Exception", *cfg["wrapper_exceptions"]}
    for sig in ctx.exceptions:
        for single, double in QUOTED_RE.findall(sig.message):
            lit = single or double
            if lit.lower() not in LITERAL_STOPLIST:
                signals[("literal", lit)] = dcfg["literal"]
        for ident in IDENT_RE.findall(sig.message):
            signals.setdefault(("identifier", ident), dcfg["identifier"])
        if sig.exc_type and sig.exc_type not in generic_types:
            signals[("exception_type", sig.exc_type)] = dcfg["exception_type"]
    for ep in ctx.endpoints:
        for seg in ep.strip("/").split("/"):
            if seg and seg not in ("api",) and not seg.startswith("{"):
                signals.setdefault(("endpoint", seg), dcfg["endpoint"])
    if ctx.failure_mode == "latency":
        for kw in sorted(LATENCY_KEYWORDS):
            signals[("failure_mode", kw)] = dcfg["failure_mode"]
    return [(k, n, w) for (k, n), w in signals.items()]


def diff_feature(c: CandidateCommit, ctx: IncidentContext, cfg: dict) -> FeatureScore:
    w = cfg["weights"]["diff"]
    signals = incident_signals(ctx, cfg)
    if not signals:
        return FeatureScore(name="diff", value=None, weight=w, explanation="no failure signals to match")
    if not c.changes:
        return FeatureScore(name="diff", value=None, weight=w, explanation="diff unavailable")
    changed_text = "\n".join(line for ch in c.changes for line in ch.added_text + ch.removed_text)
    lowered = changed_text.lower()
    tokens = {t.lower() for t in TOKEN_RE.findall(changed_text)}
    matched: list[str] = []
    miss_prob = 1.0
    for kind, needle, weight in signals:
        hit = needle.lower() in lowered if kind == "literal" else needle.lower() in tokens
        if hit:
            matched.append(f"{kind}:{needle}")
            miss_prob *= 1.0 - weight
    value = 1.0 - miss_prob
    note = "changed lines mention " + ", ".join(matched) if matched else "changed lines share no failure signals"
    return FeatureScore(name="diff", value=value, weight=w, explanation=note)


def _z_two_proportion(e0: float, n0: float, e1: float, n1: float) -> float:
    p0, p1 = e0 / n0, e1 / n1
    pooled = (e0 + e1) / (n0 + n1)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n0 + 1 / n1))
    if se == 0:
        return 0.0 if p1 <= p0 else 10.0
    return (p1 - p0) / se


def behavioral_feature(c: CandidateCommit, ctx: IncidentContext, cfg: dict) -> FeatureScore:
    w = cfg["weights"]["behavioral"]
    bcfg = cfg["behavioral"]
    relevant = {ctx.service, *c.deployed_services}
    best, note, evidence, usable = 0.0, "", [], 0
    for obs in c.behavior:
        if obs.service not in relevant:
            continue
        if obs.requests_before < bcfg["min_requests"] or obs.requests_after < bcfg["min_requests"]:
            continue
        usable += 1
        z = _z_two_proportion(obs.errors_before, obs.requests_before, obs.errors_after, obs.requests_after)
        err_score = _clip((z - bcfg["z_min"]) / (bcfg["z_full"] - bcfg["z_min"]))
        lat_score = 0.0
        if obs.p95_before_s and obs.p95_after_s:
            inc = obs.p95_after_s - obs.p95_before_s
            if inc >= bcfg["latency_min_increase_s"]:
                ratio = obs.p95_after_s / obs.p95_before_s
                lat_score = _clip((ratio - 1) / (bcfg["latency_ratio_full"] - 1))
        score = max(err_score, lat_score)
        if obs.evidence_id:
            evidence.append(obs.evidence_id)
        if score >= best:
            best = score
            p0 = obs.errors_before / obs.requests_before
            p1 = obs.errors_after / obs.requests_after
            note = f"{obs.service}: error ratio {p0:.1%} -> {p1:.1%} (z={z:.1f})"
            if obs.p95_before_s and obs.p95_after_s:
                note += f", p95 {obs.p95_before_s * 1000:.0f}ms -> {obs.p95_after_s * 1000:.0f}ms"
    if usable == 0:
        return FeatureScore(
            name="behavioral", value=None, weight=w, explanation="insufficient metric data around deployment"
        )
    return FeatureScore(name="behavioral", value=best, weight=w, explanation=note, evidence=evidence)


# --- aggregation ------------------------------------------------------------------------


def score_commit(
    c: CandidateCommit, ctx: IncidentContext, cfg: dict, topo: Topology
) -> tuple[float, float, list[FeatureScore]]:
    feats = [
        temporal_feature(c, ctx, cfg),
        stack_trace_feature(c, ctx, cfg),
        service_feature(c, ctx, cfg, topo),
        diff_feature(c, ctx, cfg),
        behavioral_feature(c, ctx, cfg),
    ]
    total_w = sum(cfg["weights"][f] for f in FEATURES)
    present = [f for f in feats if f.value is not None]
    present_w = sum(f.weight for f in present)
    coverage = present_w / total_w if total_w else 0.0
    if present_w == 0:
        return 0.0, 0.0, feats
    shrink = 1.0 - cfg["missing_penalty"] * (1.0 - coverage)
    for f in present:
        f.contribution = round(f.weight * f.value / present_w * shrink, 4)
    score = sum(f.weight * f.value for f in present) / present_w * shrink
    return score, coverage, feats


def rank_commits(
    candidates: list[CandidateCommit],
    ctx: IncidentContext,
    cfg: dict | None = None,
    topology: Topology | None = None,
) -> RankingResult:
    cfg = cfg or load_config()
    topo = topology or Topology(edges=list(ctx.topology_edges))
    scored = []
    for c in candidates:
        score, coverage, feats = score_commit(c, ctx, cfg, topo)
        services = sorted({s for s in (service_of_path(p, cfg["source"]["service_dir"]) for p in c.files) if s}
                          | set(c.deployed_services))
        scored.append((score, c.deployed_at.timestamp() if c.deployed_at else 0.0, c, coverage, feats, services))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    ranked = [
        RankedCommit(
            rank=i + 1,
            sha=c.sha,
            short_sha=c.sha[:8],
            title=c.title,
            author=c.author,
            deployed_at=c.deployed_at,
            services=services,
            score=round(score, 4),
            coverage=round(coverage, 3),
            features=feats,
            missing_features=[f.name for f in feats if f.value is None],
        )
        for i, (score, _, c, coverage, feats, services) in enumerate(scored)
    ]
    verdict, reason = _verdict(ranked, cfg)
    return RankingResult(
        onset=ctx.onset,
        incident_service=ctx.service,
        verdict=verdict,
        verdict_reason=reason,
        ranked=ranked,
        weights=dict(cfg["weights"]),
    )


def _verdict(ranked: list[RankedCommit], cfg: dict) -> tuple[str, str]:
    vcfg = cfg["verdict"]
    if not ranked:
        return "no_candidates", "no deployments in the lookback window before onset"
    top = ranked[0]
    feats = {f.name: f.value for f in top.features}
    behavioral = feats.get("behavioral") or 0.0
    stack = feats.get("stack_trace") or 0.0
    corroboration = max(behavioral, stack if stack >= cfg["stack_trace"]["function"] * 0.75 else 0.0)
    if top.score < vcfg["min_score"]:
        return (
            "no_code_change_likely",
            f"top candidate {top.short_sha} scores {top.score:.2f} < {vcfg['min_score']} threshold",
        )
    if corroboration < vcfg["min_corroboration"]:
        return (
            "no_code_change_likely",
            f"top candidate {top.short_sha} lacks behavioral or stack-trace corroboration",
        )
    return (
        "code_change_suspected",
        f"top candidate {top.short_sha} scores {top.score:.2f} with corroborating "
        + ("behavioral change" if behavioral >= vcfg["min_corroboration"] else "stack-trace overlap"),
    )
